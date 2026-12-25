package service

import (
	"context"
	"math"
	"strings"
	"sync"
	"time"

	"github.com/tidwall/gjson"
)

type adaptivePoolKey struct{}

// An ordinary selection already owns its slot. A tentative alternative may
// borrow that exact upstream admission, never an account slot or a different
// policy. The holder is scoped to one synchronous pick, not later queue retries.
type adaptiveSlotKey struct{}
type adaptiveSlot struct {
	held, admitted ConcurrencyTarget
	borrowed       bool
}

func selectionSlot(ctx context.Context) *adaptiveSlot {
	if ctx == nil {
		return nil
	}
	slot, _ := ctx.Value(adaptiveSlotKey{}).(*adaptiveSlot)
	return slot
}

func pickWithSlot(ctx context.Context, pick adaptivePick, denied map[int64]struct{}, held ConcurrencyTarget) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error, adaptiveSlot) {
	slot := &adaptiveSlot{held: held}
	result, decision, err := pick(context.WithValue(ctx, adaptiveSlotKey{}, slot), denied)
	finished := *slot
	*slot = adaptiveSlot{} // SelectionCtx may outlive the pick.
	return result, decision, err, finished
}

type adaptiveLockedKey struct{}

func adaptiveLocked(ctx context.Context) bool {
	v, _ := ctx.Value(adaptiveLockedKey{}).(bool)
	return v
}
func lockAdaptiveSelection(ctx context.Context) context.Context {
	return context.WithValue(ctx, adaptiveLockedKey{}, true)
}

type adaptivePool struct {
	load     func() []Account
	accounts []Account
	sticky   int64
	low      bool
}

func adaptiveModel(a *Account, model string) string {
	if a.Platform == PlatformOpenAI {
		return canonicalOpenAIAccountSchedulingModel(a, model)
	}
	return a.GetMappedModel(model)
}

func (rates openAIAdvancedSchedulerRuntimeSettings) adaptiveRate(a *Account) (float64, bool) {
	if a == nil || a.UpstreamStalePausedAt != nil || a.UpstreamStalePauseKeyID != nil {
		return 0, false
	}
	if a.IsUpstreamBound() || a.IsSub2APIUpstream() {
		return upstreamSourceSchedulingRate(a)
	}
	now := time.Now()
	if isUpstreamBillingProbeAccount(a) {
		if _, present := a.Extra[UpstreamBillingProbeExtraKey]; present {
			return openAIFreshUpstreamBillingRate(a, now)
		}
	}
	if a.IsOpenAIOAuthLike() {
		// The legacy missing-key default is not proof of a competitive
		// price. An explicit clear restores the known account multiplier.
		if !rates.oauthRateExplicit {
			return 0, false
		}
		if rate := rates.oauthSchedulingRateMultiplier; rate != nil {
			return *rate, true
		}
	}
	if a.IsOpenAIApiKey() || a.IsOpenAIOAuthLike() {
		rate, known, fallback := resolveOpenAISchedulingRate(a, now, nil)
		return rate, known && !fallback
	}
	if a.RateMultiplier == nil {
		return 0, false
	}
	rate := *a.RateMultiplier
	return rate, rate >= 0 && !math.IsNaN(rate) && !math.IsInf(rate, 0)
}

func adaptiveBlocked(s AdaptiveState, cfg AdaptiveSchedulingSettings) bool {
	return cfg.Enabled && (cfg.RouteHealth && (s.RouteState == "open" || s.RouteState == "half_open" && s.Probe) ||
		cfg.AccountBreaker && (s.AccountState == "open" || s.AccountState == "half_open" && s.Probe) ||
		cfg.RecentOverload && s.RecentOverload)
}

// Preserve the ordinary result (including its slot) until a candidate from
// the same protection tier has passed the original scheduler and DB recheck.
// Exclusions only ever narrow the original caller's set.
func adaptiveAlternatives(r *adaptiveRequest, rates openAIAdvancedSchedulerRuntimeSettings, groupID *int64, model string, base *Account, pool []Account, states map[int64]AdaptiveState, excluded map[int64]struct{}, low, subscription bool) (map[int64]struct{}, map[int64]AdaptiveID) {
	rate, known := rates.adaptiveRate(base)
	if !known {
		return nil, nil
	}
	orig, ok := states[base.ID]
	if !ok {
		return nil, nil
	}
	preferred := isAccountPreferredForGroup(base, groupID)
	blocked := adaptiveBlocked(orig, r.policy(base))
	low = low && !preferred
	if !blocked && !low {
		return nil, nil
	}
	allowed := make(map[int64]AdaptiveID)
	best := rate
	for i := range pool {
		a := &pool[i]
		if _, skip := excluded[a.ID]; skip || a.ID == base.ID || a.Platform != base.Platform || !a.IsSchedulable() || isAccountPreferredForGroup(a, groupID) != preferred {
			continue
		}
		if subscription && base.IsOpenAIChatGPTSubscription() != a.IsOpenAIChatGPTSubscription() {
			continue
		}
		price, ok := rates.adaptiveRate(a)
		if !ok || price > best || (!blocked && price == rate) {
			continue
		}
		state, ok := states[a.ID]
		if !ok || adaptiveBlocked(state, r.policy(a)) || adaptiveNeedsProbe(state, r.policy(a)) {
			continue
		}
		if low && price < best {
			clear(allowed)
			best = price
		}
		allowed[a.ID] = adaptiveIdentity(a, adaptiveModel(a, model))
	}
	if len(allowed) == 0 {
		return nil, nil
	}
	deny := make(map[int64]struct{}, len(pool)+len(excluded))
	for id := range excluded {
		deny[id] = struct{}{}
	}
	deny[base.ID] = struct{}{}
	for i := range pool {
		if _, ok := allowed[pool[i].ID]; !ok {
			deny[pool[i].ID] = struct{}{}
		}
	}
	return deny, allowed
}

type adaptivePick func(context.Context, map[int64]struct{}) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error)

func adaptiveSelect(ctx context.Context, r *adaptiveRequest, groupID *int64, model string, excluded map[int64]struct{}, subscription bool, pick adaptivePick, extra func() []Account, commit func(*AccountSelectionResult) error) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
	if r == nil || !r.cfg.Enabled || adaptiveLocked(ctx) || cacheGuardKeepSession(ctx) || protectionOrdinaryFallback(ctx) || openAIFixedRetryAccountID(ctx) > 0 {
		return pick(ctx, excluded)
	}
	pool := &adaptivePool{low: LowRateFirstEnabled(ctx, groupID, r.settings)}
	if !pool.low && !r.cfg.AccountBreaker && !r.cfg.RouteHealth && !r.cfg.RecentOverload {
		return pick(ctx, excluded)
	}
	baseline, decision, err, original := pickWithSlot(context.WithValue(ctx, adaptivePoolKey{}, pool), pick, excluded, ConcurrencyTarget{})
	if err != nil || baseline == nil || baseline.Account == nil || baseline.protection != nil || baseline.IsSchedulingProtectionMigration() {
		return baseline, decision, err
	}
	a := baseline.Account
	var held ConcurrencyTarget
	if baseline.Acquired && baseline.ReleaseFunc != nil && original.admitted.Kind == ConcurrencyTargetUpstream && original.admitted.ID > 0 && sameAdmissionTarget(ctx, original.admitted, a.SchedulingConcurrencyTarget()) {
		held = original.admitted
	}
	sticky := pool.sticky > 0 || baseline.stickySessionHit || decision.StickySessionHit || decision.StickyPreviousHit
	if !sticky && !cacheGuardTentativeSelection(ctx) {
		baseline.adaptiveBind = true
	}
	fallback := func() (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
		if commit != nil && !cacheGuardTentativeSelection(ctx) && commit(baseline) != nil {
			// No slot or binding has been committed. Run the ordinary selector
			// with its native max_sessions retry path.
			return pick(ctx, excluded)
		}
		return baseline, decision, nil
	}
	if r.health == nil || (a.ID > 0 && a.ID == openAIStickySessionOwner(ctx, excluded)) {
		return fallback()
	}
	// The sticky fast path can finish without listing the pool. Only materialize
	// it on actual degradation, never on an ordinary cache hit.
	readCtx, cancel := context.WithTimeout(ctx, 80*time.Millisecond)
	defer cancel()
	if extra == nil {
		extra = pool.load
	}
	if len(pool.accounts) == 0 {
		id := adaptiveIdentity(a, adaptiveModel(a, model)).withPolicy(r.policy(a))
		state := r.health.Read(readCtx, []AdaptiveID{id})[a.ID]
		if adaptiveNeedsProbe(state, r.policy(a)) && !state.Probe && r.reserve(ctx, a, id) {
			return fallback()
		}
		if (!adaptiveBlocked(state, r.policy(a)) && !adaptiveNeedsProbe(state, r.policy(a))) || extra == nil {
			return fallback()
		}
		pool.accounts = extra()
	}
	ids := make([]AdaptiveID, 0, len(pool.accounts)+1)
	for i := range pool.accounts {
		candidate := &pool.accounts[i]
		if candidate.ID != a.ID {
			ids = append(ids, adaptiveIdentity(candidate, adaptiveModel(candidate, model)).withPolicy(r.policy(candidate)))
		}
	}
	ids = append(ids, adaptiveIdentity(a, adaptiveModel(a, model)).withPolicy(r.policy(a)))
	states := r.health.Read(readCtx, ids)
	state := states[a.ID]
	if adaptiveNeedsProbe(state, r.policy(a)) && !state.Probe {
		if r.reserve(ctx, a, ids[len(ids)-1]) {
			return fallback()
		}
		// Lost the claim to another instance. Prefer another healthy, comparable
		// target. If that is impossible, keep the original hard-fault fallback.
		state.Probe = true
		states[a.ID] = state
	}
	var rates openAIAdvancedSchedulerRuntimeSettings
	if a.Platform == PlatformOpenAI && r.settings != nil {
		// One settings snapshot for the whole comparison, including the
		// refreshed candidate. API-key-only pools need no settings read.
		needsRate := a.IsOpenAIOAuthLike()
		for i := 0; !needsRate && i < len(pool.accounts); i++ {
			needsRate = pool.accounts[i].IsOpenAIOAuthLike()
		}
		if needsRate {
			gateway := OpenAIGatewayService{rateLimitService: &RateLimitService{settingService: r.settings}}
			rates = gateway.openAIAdvancedSchedulerRuntimeSettings(ctx)
		}
	}
	remaining := excluded
	for {
		deny, allowed := adaptiveAlternatives(r, rates, groupID, model, a, pool.accounts, states, remaining, pool.low && !sticky, subscription)
		if len(allowed) == 0 || !protectionPolicyEvaluationCurrent(ctx) {
			return fallback()
		}
		alt, altDecision, altErr, slot := pickWithSlot(withCacheGuardTentativeSelection(ctx), pick, deny, held)
		if alt != nil && altErr == nil && alt.Acquired && alt.Account != nil && protectionPolicyEvaluationCurrent(ctx) {
			fresh := alt.Account
			id, ok := allowed[fresh.ID]
			cost, valid := rates.adaptiveRate(fresh)
			rate, comparable := rates.adaptiveRate(a)
			// Hydration and the final DB check may have changed capacity or
			// policy after the preliminary ranking.
			admitted := slot.admitted.ID == 0 || sameAdmissionTarget(ctx, slot.admitted, fresh.SchedulingConcurrencyTarget())
			if admitted && ok && comparable && id == adaptiveIdentity(fresh, adaptiveModel(fresh, model)) && valid && cost <= rate && (!subscription || a.IsOpenAIChatGPTSubscription() == fresh.IsOpenAIChatGPTSubscription()) && isAccountPreferredForGroup(a, groupID) == isAccountPreferredForGroup(fresh, groupID) &&
				(commit == nil || cacheGuardTentativeSelection(ctx) || commit(alt) == nil) {
				if slot.borrowed {
					// Only transfer ownership after all hard checks and session
					// registration. Failed picks have no claim on the real slot.
					releaseAlt, releaseHeld := alt.ReleaseFunc, baseline.ReleaseFunc
					alt.ReleaseFunc = sync.OnceFunc(func() {
						if releaseAlt != nil {
							releaseAlt()
						}
						releaseHeld()
					})
				} else if baseline.ReleaseFunc != nil {
					baseline.ReleaseFunc()
				}
				alt.adaptiveTemporary = sticky
				alt.adaptiveBind = !sticky && !cacheGuardTentativeSelection(ctx)
				return alt, altDecision, nil
			}
		}
		if alt != nil && alt.ReleaseFunc != nil {
			alt.ReleaseFunc()
		}
		if !pool.low || sticky || ctx.Err() != nil || readCtx.Err() != nil {
			return fallback()
		}
		if len(remaining) == 0 {
			remaining = make(map[int64]struct{})
		} else {
			remaining = cloneExcludedAccountIDs(remaining)
		}
		for id := range allowed {
			remaining[id] = struct{}{}
		}
	}
}

func adaptiveNeedsProbe(s AdaptiveState, cfg AdaptiveSchedulingSettings) bool {
	return cfg.Enabled && (cfg.RouteHealth && s.RouteState == "half_open" || cfg.AccountBreaker && s.AccountState == "half_open")
}

func adaptiveCapture(ctx context.Context, accounts []Account) {
	if pool, _ := ctx.Value(adaptivePoolKey{}).(*adaptivePool); pool != nil {
		pool.accounts = accounts
	}
}
func adaptiveSticky(ctx context.Context, id int64) {
	if pool, _ := ctx.Value(adaptivePoolKey{}).(*adaptivePool); pool != nil && id > 0 {
		pool.sticky = id
	}
}
func adaptiveDeferBinding(ctx context.Context) bool {
	pool, _ := ctx.Value(adaptivePoolKey{}).(*adaptivePool)
	return pool != nil && pool.sticky == 0
}

func (s *OpenAIGatewayService) AdaptiveWSTurnAccount(ctx context.Context, groupID *int64, a *Account, model string) *Account {
	if s == nil || a == nil {
		return nil
	}
	if adaptiveFrom(ctx) == nil {
		return a
	}
	fresh := s.recheckSelectedOpenAIAccountFromDB(withCacheGuardTentativeSelection(ctx), a, groupID, a.Platform, model, false, "")
	if fresh == nil || fresh.ID != a.ID || accountUpstreamKeyID(fresh) != accountUpstreamKeyID(a) || !fresh.IsSchedulable() || adaptiveModel(fresh, model) != adaptiveModel(a, model) {
		return nil
	}
	return fresh
}

func (r *AccountSelectionResult) AdaptiveTemporary() bool {
	return r != nil && r.adaptiveTemporary
}

func AdaptiveTextPayload(path string, body []byte) bool {
	if !UpstreamCacheGuardTextRequest(path, body) {
		return false
	}
	for _, modalities := range []string{"modalities", "response.modalities", "output_modalities"} {
		for _, modality := range gjson.GetBytes(body, modalities).Array() {
			if !strings.EqualFold(modality.String(), "text") {
				return false
			}
		}
	}
	return true
}

func AdaptiveGeminiTextRequest(body []byte, models ...string) bool {
	for _, model := range models {
		model = strings.ToLower(model)
		if strings.Contains(model, "audio") || strings.Contains(model, "video") || strings.Contains(model, "tts") || strings.HasPrefix(model, "veo-") {
			return false
		}
	}
	for _, path := range []string{"generationConfig.responseModalities", "generation_config.response_modalities"} {
		for _, modality := range gjson.GetBytes(body, path).Array() {
			if !strings.EqualFold(modality.String(), "text") {
				return false
			}
		}
	}
	return !isGeminiImageGenerationIntent(body, models...) && UpstreamCacheGuardTextRequest("", body)
}
