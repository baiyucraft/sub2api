package service

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"log/slog"
	"math"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"
)

// AdaptiveID is resolved by the scheduler. An empty Route disables sharing.
// Key identifies the credential, not an account that happens to use it.
type AdaptiveID struct {
	AccountID int64
	Platform  string
	Route     string
	Key       string
	// A zero mask retains all domains for callers inspecting raw health.
	disabled int
}

func (id AdaptiveID) withPolicy(cfg AdaptiveSchedulingSettings) AdaptiveID {
	id.disabled = 0
	if !cfg.Enabled || !cfg.AccountBreaker {
		id.disabled |= 1
	}
	if !cfg.Enabled || !cfg.RouteHealth {
		id.disabled |= 2
	}
	if !cfg.Enabled || !cfg.RecentOverload {
		id.disabled |= 4
	}
	return id
}

type AdaptiveState struct {
	RouteState, AccountState, Reason          string
	Failures, Samples, RetryAfterSeconds      int
	Probe, RecentOverload                     bool
	PreviousConcurrency, EffectiveConcurrency int
}

type AdaptiveHealth struct {
	client redis.UniversalClient
	prefix string
}

func NewAdaptiveHealth(client redis.UniversalClient) *AdaptiveHealth {
	return &AdaptiveHealth{client: client, prefix: "adaptive:health:v1:"}
}

//go:embed adaptive_health.lua
var adaptiveHealthLua string

var adaptiveHealthScript = redis.NewScript(adaptiveHealthLua)

func adaptiveDigest(value string) string {
	if value == "" {
		return ""
	}
	sum := sha256.Sum256([]byte(value))
	return hex.EncodeToString(sum[:16])
}

// A platform is one Redis Cluster slot. Every key touched by a script is
// supplied in KEYS, including the shared participation and warning keys.
func (h *AdaptiveHealth) platformPrefix(platform string) string {
	return h.prefix + "{" + adaptiveDigest(platform) + "}:"
}

func adaptiveDomainKeys(prefix string, id AdaptiveID) []string {
	account := prefix + "a:" + strconv.FormatInt(id.AccountID, 10)
	route := account // A repeated account key tells Lua there is no route.
	if id.Route != "" {
		route = prefix + "r:" + adaptiveDigest(id.Route)
	}
	return []string{account, account + ":w", route, route + ":w"}
}

// Read is advisory. A missing result (including an unavailable Redis) leaves
// the normal scheduler in control. Claim always rechecks eligibility atomically.
func (h *AdaptiveHealth) Read(ctx context.Context, ids []AdaptiveID) map[int64]AdaptiveState {
	result := make(map[int64]AdaptiveState, len(ids))
	if h == nil || h.client == nil || len(ids) == 0 || ctx.Err() != nil {
		return result
	}
	groups := make(map[string][]AdaptiveID)
	for _, id := range ids {
		if id.AccountID > 0 && id.Platform != "" {
			groups[id.Platform] = append(groups[id.Platform], id)
		}
	}
	// Batch candidates, not round trips per account. Bound work per script
	// even for large admin pages. Shared routes are read once per batch.
	const batchSize = 128
	for platform, group := range groups {
		prefix := h.platformPrefix(platform)
		for len(group) > 0 {
			batch := group[:min(len(group), batchSize)]
			group = group[len(batch):]
			keys := make([]string, 0, 4*len(batch))
			args := []any{"read"}
			for _, id := range batch {
				keys = append(keys, adaptiveDomainKeys(prefix, id)...)
				args = append(args, id.disabled)
			}
			rows, err := adaptiveHealthScript.Run(ctx, h.client, keys, args...).Slice()
			if err != nil || len(rows) != len(batch) {
				return result
			}
			for i, row := range rows {
				if state := decodeAdaptiveState(row); state != nil {
					result[batch[i].AccountID] = *state
				}
			}
		}
	}
	return result
}

func decodeAdaptiveState(row any) *AdaptiveState {
	values, ok := row.([]any)
	if !ok || len(values) != 8 {
		return nil
	}
	route, rOK := values[0].(string)
	account, aOK := values[1].(string)
	reason, ok := values[2].(string)
	if !rOK || !aOK || !ok {
		return nil
	}
	var counts [5]int
	for i, v := range values[3:] {
		n, ok := v.(int64)
		if !ok {
			return nil
		}
		counts[i] = int(n)
	}
	return &AdaptiveState{
		RouteState: route, AccountState: account, Reason: reason,
		Failures: counts[0], Samples: counts[1], RetryAfterSeconds: counts[2],
		Probe: counts[3] != 0, RecentOverload: counts[4] != 0,
	}
}

// Claim reserves every half-open domain for the same real request, or none.
// The opaque token must accompany its completion (including cancellation).
func (h *AdaptiveHealth) Claim(ctx context.Context, id AdaptiveID) string {
	if h == nil || h.client == nil || id.AccountID <= 0 || id.Platform == "" || ctx.Err() != nil {
		return ""
	}
	keys := adaptiveDomainKeys(h.platformPrefix(id.Platform), id)
	token := rand.Text()
	ok, err := adaptiveHealthScript.Run(ctx, h.client, keys, "claim", token, adaptiveDigest(id.Key), id.disabled).Int()
	if err != nil || ok != 1 {
		return ""
	}
	return token
}

// Renew extends the current 30-second probe lease for long-running requests.
// A lost, cancelled or expired lease cannot be reacquired by renewal.
func (h *AdaptiveHealth) Renew(ctx context.Context, id AdaptiveID, token string) bool {
	if h == nil || h.client == nil || token == "" || id.AccountID <= 0 || id.Platform == "" || ctx.Err() != nil {
		return false
	}
	keys := adaptiveDomainKeys(h.platformPrefix(id.Platform), id)
	ok, err := adaptiveHealthScript.Run(ctx, h.client, keys, "renew", token, adaptiveDigest(id.Key)).Int()
	return err == nil && ok == 1
}

func adaptiveSeconds(enabled bool, seconds, fallback, limit int) int {
	if !enabled {
		return 0
	}
	if seconds <= 0 {
		return fallback
	}
	return min(seconds, limit)
}

// Observe returns the post-transition snapshot for audit events. Stale
// completions, cancellations and unchanged state return nil.
func (h *AdaptiveHealth) Observe(ctx context.Context, id AdaptiveID, token, outcome string, settings AdaptiveSchedulingSettings) *AdaptiveState {
	if h == nil || h.client == nil || id.AccountID <= 0 || id.Platform == "" {
		return nil
	}
	switch outcome {
	case "success", "failure", "overload", "shared_overload", "cancel":
	default:
		return nil
	}
	route := adaptiveSeconds(settings.Enabled && settings.RouteHealth && id.Route != "", settings.RouteCooldownSeconds, 15, 300)
	account := adaptiveSeconds(settings.Enabled && settings.AccountBreaker, settings.AccountCooldownSeconds, 60, 900)
	overload := adaptiveSeconds(settings.Enabled && settings.RecentOverload, settings.OverloadSeconds, 60, math.MaxInt)
	if route == 0 && account == 0 && overload == 0 {
		outcome = "cancel"
	}
	if outcome == "cancel" {
		if token == "" {
			return nil
		}
		// The caller usually reports a cancellation on an already done context.
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(context.WithoutCancel(ctx), time.Second)
		defer cancel()
	}
	prefix := h.platformPrefix(id.Platform)
	keys := append(adaptiveDomainKeys(prefix, id), prefix+"active", prefix+"abnormal", prefix+"warn")
	row, err := adaptiveHealthScript.Run(ctx, h.client, keys,
		"observe", token, adaptiveDigest(id.Key), outcome, route, account, overload).Result()
	if err != nil {
		return nil
	}
	state := decodeAdaptiveState(row)
	if state != nil && state.Reason == "platform_all_unhealthy" {
		slog.WarnContext(ctx, "adaptive scheduling suppressed account breakers: all participating accounts abnormal",
			"platform", id.Platform, "account_id", id.AccountID)
	}
	return state
}
