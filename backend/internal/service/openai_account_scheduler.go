package service

import (
	"container/heap"
	"context"
	"errors"
	"fmt"
	"hash/fnv"
	"log/slog"
	"math"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/forkscheduling/legacy"
	"github.com/Wei-Shaw/sub2api/internal/pkg/apicompat"
	"github.com/Wei-Shaw/sub2api/internal/pkg/ctxkey"
	"golang.org/x/sync/singleflight"
)

const (
	openAIAccountScheduleLayerPreviousResponse = "previous_response_id"
	openAIAccountScheduleLayerGuardianParent   = "guardian_parent"
	openAIAccountScheduleLayerSessionSticky    = "session_hash"
	openAIAccountScheduleLayerLoadBalance      = "load_balance"
	openAIAdvancedSchedulerSettingKey          = "openai_advanced_scheduler_enabled"
)

const (
	openAIAdvancedSchedulerSettingCacheTTL  = 5 * time.Second
	openAIAdvancedSchedulerSettingDBTimeout = 2 * time.Second
	// ponytail: cap probes added when cost ordering expands configured Top-K;
	// use bulk acquisition if a measured workload needs a higher ceiling.
	openAIAccountSelectionProbeLimit = 64
)

const (
	openAIQuotaHeadroomNeutralFactor           = 0.5
	openAIQuotaHeadroomSecondaryLowRemain      = 0.10
	openAIQuotaHeadroomSnapshotStaleAfter      = 8 * time.Hour
	openAIUpstreamCostNeutralFactor            = 0.5
	defaultOpenAIOAuthSchedulingRateMultiplier = 1.0
)

type cachedOpenAIAdvancedSchedulerSetting struct {
	oauthRateExplicit              bool
	lowUpstreamRatePriorityEnabled bool
	oauthSchedulingRateMultiplier  *float64
	enabled                        bool
	stickyWeightedEnabled          bool
	subscriptionPriorityEnabled    bool
	lbTopKOverride                 int
	weightOverrides                map[string]float64
	expiresAt                      int64
}

type openAIAdvancedSchedulerRuntimeSettings struct {
	oauthRateExplicit              bool
	lowUpstreamRatePriorityEnabled bool
	oauthSchedulingRateMultiplier  *float64
	enabled                        bool
	stickyWeightedEnabled          bool
	subscriptionPriorityEnabled    bool
	lbTopKOverride                 int
	weightOverrides                map[string]float64
}

var openAIAdvancedSchedulerSettingCache atomic.Value // *cachedOpenAIAdvancedSchedulerSetting
var openAIAdvancedSchedulerSettingSF singleflight.Group

type OpenAIAccountScheduleRequest struct {
	GroupID                 *int64
	Platform                string
	SessionHash             string
	StickyAccountID         int64
	GuardianParentAccountID int64
	StickyPreviousAccountID int64
	StickyWeighted          bool
	SubscriptionPriority    bool
	PreserveStickyBinding   bool
	// DisableStickyEscape keeps task-owner lookups on their account even when
	// generic sticky health or concurrency heuristics would prefer another.
	DisableStickyEscape        bool
	RequirePrivacySet          bool
	PreviousResponseID         string
	PreviousResponseCanMove    bool
	UseUpstreamTokenCost       bool
	RequestedModel             string
	RequiredTransport          OpenAIUpstreamTransport
	RequiredCapability         OpenAIEndpointCapability
	RequiredImageCapability    OpenAIImagesCapability
	ImageSizeTier              string
	ImageCostRoutingMode       string
	ImageCostTolerancePercent  float64
	ImageCostStaleAfterSeconds int
	// RequireCompact is only for legacy /responses/compact capability filtering
	// and compact_model_mapping; native remote compaction v2 leaves it false.
	RequireCompact              bool
	ExcludedIDs                 map[int64]struct{}
	ExcludedConcurrencyTargets  map[string]struct{}
	PreviousResponseExcludedIDs map[int64]struct{}
	SeparatePreviousExclusions  bool
}

type OpenAIAccountScheduleDecision struct {
	Layer                   string
	StickyPreviousHit       bool
	StickySessionHit        bool
	PreferredPoolHit        bool
	PreferredCandidateCount int
	PreferredFallbackReason string
	CandidateCount          int
	TopK                    int
	LatencyMs               int64
	LoadSkew                float64
	SelectedAccountID       int64
	SelectedAccountType     string
	ImageCostRouteMode      string
	ImageCostSizeTier       string
	ImageCostKnown          bool
	ImageCostStatus         string
	ImageCostRank           int
	ImageCostValue          float64
}

type OpenAIAccountSchedulerMetricsSnapshot struct {
	SelectTotal              int64
	StickyPreviousHitTotal   int64
	StickySessionHitTotal    int64
	LoadBalanceSelectTotal   int64
	AccountSwitchTotal       int64
	SchedulerLatencyMsTotal  int64
	SchedulerLatencyMsAvg    float64
	StickyHitRatio           float64
	AccountSwitchRate        float64
	LoadSkewAvg              float64
	RuntimeStatsAccountCount int
}

type OpenAIAccountScheduler interface {
	Select(ctx context.Context, req OpenAIAccountScheduleRequest) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error)
	ReportResult(accountID int64, success bool, firstTokenMs *int)
	ReportSwitch()
	SnapshotMetrics() OpenAIAccountSchedulerMetricsSnapshot
}

type openAIAccountSchedulerMetrics struct {
	selectTotal            atomic.Int64
	stickyPreviousHitTotal atomic.Int64
	stickySessionHitTotal  atomic.Int64
	stickyHitTotal         atomic.Int64
	loadBalanceSelectTotal atomic.Int64
	accountSwitchTotal     atomic.Int64
	latencyMsTotal         atomic.Int64
	loadSkewMilliTotal     atomic.Int64
}

type openAIAccountLoadPlan struct {
	allCandidates             []openAIAccountCandidateScore
	candidates                []openAIAccountCandidateScore
	staleSnapshotCompactRetry []openAIAccountCandidateScore
	selectionOrder            []openAIAccountCandidateScore
	candidateCount            int
	preferredCandidateCount   int
	preferredFallbackReason   string
	topK                      int
	loadSkew                  float64
	includeOverflowFallback   bool
}

type openAIAccountLoadSelectionAttempt struct {
	result                  *AccountSelectionResult
	selectionOrder          []openAIAccountCandidateScore
	candidateCount          int
	preferredCandidateCount int
	preferredFallbackReason string
	topK                    int
	loadSkew                float64
	compactBlocked          bool
	noCompactCandidates     bool
	err                     error
}

func (m *openAIAccountSchedulerMetrics) recordSelect(decision OpenAIAccountScheduleDecision) {
	if m == nil {
		return
	}
	m.selectTotal.Add(1)
	m.latencyMsTotal.Add(decision.LatencyMs)
	m.loadSkewMilliTotal.Add(int64(math.Round(decision.LoadSkew * 1000)))
	if decision.StickyPreviousHit {
		m.stickyPreviousHitTotal.Add(1)
	}
	if decision.StickySessionHit {
		m.stickySessionHitTotal.Add(1)
	}
	if decision.StickyPreviousHit || decision.StickySessionHit {
		m.stickyHitTotal.Add(1)
	}
	if decision.Layer == openAIAccountScheduleLayerLoadBalance {
		m.loadBalanceSelectTotal.Add(1)
	}
}

func (m *openAIAccountSchedulerMetrics) recordSwitch() {
	if m == nil {
		return
	}
	m.accountSwitchTotal.Add(1)
}

type openAIAccountRuntimeStats struct {
	accounts     sync.Map
	accountCount atomic.Int64
}

type openAIAccountRuntimeStat struct {
	errorRateEWMABits atomic.Uint64
	ttftEWMABits      atomic.Uint64
}

func newOpenAIAccountRuntimeStats() *openAIAccountRuntimeStats {
	return &openAIAccountRuntimeStats{}
}

func (s *openAIAccountRuntimeStats) loadOrCreate(accountID int64) *openAIAccountRuntimeStat {
	if value, ok := s.accounts.Load(accountID); ok {
		stat, _ := value.(*openAIAccountRuntimeStat)
		if stat != nil {
			return stat
		}
	}

	stat := &openAIAccountRuntimeStat{}
	stat.ttftEWMABits.Store(math.Float64bits(math.NaN()))
	actual, loaded := s.accounts.LoadOrStore(accountID, stat)
	if !loaded {
		s.accountCount.Add(1)
		return stat
	}
	existing, _ := actual.(*openAIAccountRuntimeStat)
	if existing != nil {
		return existing
	}
	return stat
}

func updateEWMAAtomic(target *atomic.Uint64, sample float64, alpha float64) {
	for {
		oldBits := target.Load()
		oldValue := math.Float64frombits(oldBits)
		newValue := alpha*sample + (1-alpha)*oldValue
		if target.CompareAndSwap(oldBits, math.Float64bits(newValue)) {
			return
		}
	}
}

func (s *openAIAccountRuntimeStats) report(accountID int64, success bool, firstTokenMs *int) {
	if s == nil || accountID <= 0 {
		return
	}
	const alpha = 0.2
	stat := s.loadOrCreate(accountID)

	errorSample := 1.0
	if success {
		errorSample = 0.0
	}
	updateEWMAAtomic(&stat.errorRateEWMABits, errorSample, alpha)

	if firstTokenMs != nil && *firstTokenMs > 0 {
		ttft := float64(*firstTokenMs)
		ttftBits := math.Float64bits(ttft)
		for {
			oldBits := stat.ttftEWMABits.Load()
			oldValue := math.Float64frombits(oldBits)
			if math.IsNaN(oldValue) {
				if stat.ttftEWMABits.CompareAndSwap(oldBits, ttftBits) {
					break
				}
				continue
			}
			newValue := alpha*ttft + (1-alpha)*oldValue
			if stat.ttftEWMABits.CompareAndSwap(oldBits, math.Float64bits(newValue)) {
				break
			}
		}
	}
}

func (s *openAIAccountRuntimeStats) snapshot(accountID int64) (errorRate float64, ttft float64, hasTTFT bool) {
	if s == nil || accountID <= 0 {
		return 0, 0, false
	}
	value, ok := s.accounts.Load(accountID)
	if !ok {
		return 0, 0, false
	}
	stat, _ := value.(*openAIAccountRuntimeStat)
	if stat == nil {
		return 0, 0, false
	}
	errorRate = clamp01(math.Float64frombits(stat.errorRateEWMABits.Load()))
	ttftValue := math.Float64frombits(stat.ttftEWMABits.Load())
	if math.IsNaN(ttftValue) {
		return errorRate, 0, false
	}
	return errorRate, ttftValue, true
}

func (s *openAIAccountRuntimeStats) size() int {
	if s == nil {
		return 0
	}
	return int(s.accountCount.Load())
}

type defaultOpenAIAccountScheduler struct {
	service                *OpenAIGatewayService
	metrics                openAIAccountSchedulerMetrics
	stats                  *openAIAccountRuntimeStats
	grokFreeQuotaGateCache sync.Map // key: int64(accountID), value: grokFreeQuotaGateCacheEntry
}

type openAISelectionProbeBudget struct {
	acquires  int
	rechecks  int
	attempted map[int64]struct{}
	limited   bool
}

func newOpenAISelectionProbeBudget() *openAISelectionProbeBudget {
	return &openAISelectionProbeBudget{attempted: make(map[int64]struct{})}
}

func (b *openAISelectionProbeBudget) enableLimit() {
	if b != nil {
		b.limited = true
	}
}

func (b *openAISelectionProbeBudget) recordAcquire(accountID int64) bool {
	if b == nil {
		return false
	}
	if !b.limited {
		return true
	}
	if b.acquires >= openAIAccountSelectionProbeLimit {
		return false
	}
	if b.attempted == nil {
		b.attempted = make(map[int64]struct{})
	}
	b.acquires++
	b.attempted[accountID] = struct{}{}
	return true
}

func (b *openAISelectionProbeBudget) recordRecheck() bool {
	if b == nil {
		return false
	}
	if !b.limited {
		return true
	}
	if b.rechecks >= openAIAccountSelectionProbeLimit {
		return false
	}
	b.rechecks++
	return true
}

func (b *openAISelectionProbeBudget) acquireExhausted() bool {
	return b != nil && b.limited && b.acquires >= openAIAccountSelectionProbeLimit
}

func (b *openAISelectionProbeBudget) wasAttempted(accountID int64) bool {
	if b == nil {
		return false
	}
	_, ok := b.attempted[accountID]
	return ok
}

type openAIStickyEscapeConfig struct {
	enabled   bool
	ttftMs    float64
	errorRate float64
}

func newDefaultOpenAIAccountScheduler(service *OpenAIGatewayService, stats *openAIAccountRuntimeStats) OpenAIAccountScheduler {
	if stats == nil {
		stats = newOpenAIAccountRuntimeStats()
	}
	return &defaultOpenAIAccountScheduler{
		service: service,
		stats:   stats,
	}
}

// attemptPreviousResponseLayer 尝试 previous_response_id 归属层：高级调度器
// Select 与 legacy+active composite pool 两条路径共用同一套 pin 选择与
// 兼容/transport/group/model/profit 复检。attempted=true 表示本层已执行（无论
// 是否命中）；selection 非 nil 即命中（含 owner WaitPlan），decision 已置
// StickyPreviousHit 与层名。
func (s *defaultOpenAIAccountScheduler) attemptPreviousResponseLayer(
	ctx context.Context,
	req OpenAIAccountScheduleRequest,
	decision *OpenAIAccountScheduleDecision,
) (*AccountSelectionResult, bool, error) {
	previousResponseID := strings.TrimSpace(req.PreviousResponseID)
	if previousResponseID == "" || NormalizeOpenAICompatiblePlatform(req.Platform) != PlatformOpenAI ||
		(req.StickyWeighted && req.PreviousResponseCanMove) {
		return nil, false, nil
	}
	excludedIDs := req.ExcludedIDs
	if req.SeparatePreviousExclusions {
		excludedIDs = req.PreviousResponseExcludedIDs
	}
	selection, err := s.service.selectAccountByPreviousResponseIDForCapability(
		ctx,
		req.GroupID,
		previousResponseID,
		req.RequestedModel,
		excludedIDs,
		req.RequiredCapability,
		req.RequireCompact,
	)
	if err != nil {
		return nil, true, err
	}
	if selection != nil && selection.Account != nil {
		compatible, _ := s.isAccountRequestCompatibleReason(withOpenAIImageSizeStickyAccount(ctx, selection.Account.ID), selection.Account, req)
		hasGroupMetadata := len(selection.Account.GroupIDs) > 0 || len(selection.Account.AccountGroups) > 0
		groupCompatible := !hasGroupMetadata || selection.Account.matchesSchedulingGroup(req.GroupID)
		if hasGroupMetadata && s.service != nil {
			groupCompatible = s.service.openAIAccountMatchesSchedulingGroup(selection.Account, req.GroupID)
		}
		if openAICapacityTargetKeyExcluded(req.ExcludedConcurrencyTargets, selection.Account) || !groupCompatible ||
			!compatible || !s.isAccountTransportCompatible(selection.Account, req.RequiredTransport) {
			if selection.ReleaseFunc != nil {
				selection.ReleaseFunc()
			}
			selection = nil
		}
	}
	if selection != nil && selection.Account != nil {
		decision.Layer = openAIAccountScheduleLayerPreviousResponse
		decision.StickyPreviousHit = true
		decision.SelectedAccountID = selection.Account.ID
		decision.SelectedAccountType = selection.Account.Type
		if req.SessionHash != "" {
			_ = s.service.bindOpenAIStickySessionDuringSelection(ctx, req.GroupID, req.SessionHash, selection.Account.ID)
		}
		return selection, true, nil
	}
	return nil, true, nil
}

func (s *defaultOpenAIAccountScheduler) Select(
	ctx context.Context,
	req OpenAIAccountScheduleRequest,
) (selection *AccountSelectionResult, decision OpenAIAccountScheduleDecision, err error) {
	if s != nil && s.service != nil {
		ctx = s.service.withOpenAISchedulingAdmission(ctx, req.RequestedModel, req.RequireCompact)
	}
	if s != nil && s.service != nil && s.service.openAIGroupRequiresPrivacySet(ctx, req.GroupID) {
		req.RequirePrivacySet = true
	}
	decision = OpenAIAccountScheduleDecision{}
	imageCostRouting := req.RequiredImageCapability != "" && req.ImageCostRoutingMode != "" && req.ImageCostRoutingMode != "off"
	if imageCostRouting {
		decision.ImageCostRouteMode = req.ImageCostRoutingMode
		decision.ImageCostSizeTier = req.ImageSizeTier
		// Sticky preference is applied inside the selected price layer. It must
		// not bypass image-cost ordering through the early session-sticky path.
		req.StickyWeighted = true
		// Price classes are the outer routing tier for image requests. Account
		// subscription type remains part of the existing within-tier score only.
		req.SubscriptionPriority = false
	}
	ctx = withOpenAIImageSizeStickyAccount(withOpenAIImageSizeStickyAccount(ctx, req.StickyAccountID), req.StickyPreviousAccountID)
	start := time.Now()
	// 命名返回值保证 defer 写入的耗时同时返回给调用方。
	defer func() {
		decision.LatencyMs = time.Since(start).Milliseconds()
		s.metrics.recordSelect(decision)
	}()

	previousSelection, attempted, err := s.attemptPreviousResponseLayer(ctx, req, &decision)
	if err != nil {
		return nil, decision, err
	}
	if attempted && previousSelection != nil {
		return previousSelection, decision, nil
	}

	if req.GuardianParentAccountID > 0 {
		parentReq := req
		parentReq.StickyAccountID = req.GuardianParentAccountID
		parentReq.PreserveStickyBinding = true
		selection, _, err := s.selectBySessionHash(ctx, parentReq)
		if err != nil {
			return nil, decision, err
		}
		if selection != nil && selection.Account != nil {
			decision.Layer = openAIAccountScheduleLayerGuardianParent
			decision.StickySessionHit = true
			decision.SelectedAccountID = selection.Account.ID
			decision.SelectedAccountType = selection.Account.Type
			return selection, decision, nil
		}
	}

	preserveReturnedSticky := req.PreserveStickyBinding && req.StickyAccountID > 0
	if !req.StickyWeighted && !imageCostRouting {
		selection, escapedSticky, err := s.selectBySessionHash(ctx, req)
		if err != nil {
			return nil, decision, err
		}
		if selection != nil && selection.Account != nil {
			decision.Layer = openAIAccountScheduleLayerSessionSticky
			decision.StickySessionHit = true
			decision.SelectedAccountID = selection.Account.ID
			decision.SelectedAccountType = selection.Account.Type
			return selection, decision, nil
		}
		if escapedSticky {
			req.PreserveStickyBinding = true
			preserveReturnedSticky = true
		}
	}

	selection, candidateCount, topK, loadSkew, preferredCandidateCount, preferredFallbackReason, err := s.selectByLoadBalance(ctx, req)
	decision.Layer = openAIAccountScheduleLayerLoadBalance
	decision.CandidateCount = candidateCount
	decision.TopK = topK
	decision.LoadSkew = loadSkew
	decision.PreferredCandidateCount = preferredCandidateCount
	decision.PreferredFallbackReason = preferredFallbackReason
	if err != nil {
		return nil, decision, err
	}
	if selection != nil && selection.Account != nil {
		selection = markPreserveStickyBinding(selection, preserveReturnedSticky)
		decision.SelectedAccountID = selection.Account.ID
		decision.SelectedAccountType = selection.Account.Type
		decision.PreferredPoolHit = isAccountPreferredForGroup(selection.Account, req.GroupID)
		if decision.PreferredPoolHit {
			decision.PreferredFallbackReason = ""
		}
		if req.StickyWeighted {
			if req.StickyPreviousAccountID > 0 && selection.Account.ID == req.StickyPreviousAccountID {
				decision.StickyPreviousHit = true
			}
			if req.StickyAccountID > 0 && selection.Account.ID == req.StickyAccountID {
				decision.StickySessionHit = true
			}
		}
		decision.ImageCostKnown = selection.imageCostKnown
		decision.ImageCostStatus = selection.imageCostStatus
		decision.ImageCostRank = selection.imageCostRank
		decision.ImageCostValue = selection.imageCostValue
	}
	return selection, decision, nil
}

func (s *defaultOpenAIAccountScheduler) selectBySessionHash(
	ctx context.Context,
	req OpenAIAccountScheduleRequest,
) (*AccountSelectionResult, bool, error) {
	if s != nil && s.service != nil {
		ctx = s.service.withOpenAISchedulingAdmission(ctx, req.RequestedModel, req.RequireCompact)
	}
	sessionHash := strings.TrimSpace(req.SessionHash)
	if sessionHash == "" || s == nil || s.service == nil || (s.service.cache == nil && req.StickyAccountID <= 0) {
		return nil, false, nil
	}

	accountID := req.StickyAccountID
	clearBinding := func() {
		if !req.PreserveStickyBinding {
			_ = s.service.deleteStickySessionAccountID(ctx, req.GroupID, sessionHash)
		}
	}
	if accountID <= 0 {
		var err error
		accountID, err = s.service.getStickySessionAccountID(ctx, req.GroupID, sessionHash)
		if err != nil || accountID <= 0 {
			return nil, false, nil
		}
	}
	if accountID <= 0 {
		return nil, false, nil
	}
	if req.ExcludedIDs != nil {
		if _, excluded := req.ExcludedIDs[accountID]; excluded {
			return nil, false, nil
		}
	}
	ctx = withOpenAIImageSizeStickyAccount(ctx, accountID)

	account, err := s.service.getSchedulableAccount(ctx, accountID)
	if err != nil || account == nil {
		clearBinding()
		return nil, false, nil
	}
	if openAICapacityTargetKeyExcluded(req.ExcludedConcurrencyTargets, account) {
		return nil, false, nil
	}
	// composite pool denied 平台：sticky 账号只是暂时排除——必须在
	// shouldClearStickySession / recheck 等会 clearBinding 的分支之前跳过，
	// 保留绑定回落其它候选。
	if compositePoolPlatformDenied(ctx, account.Platform) {
		return nil, false, nil
	}
	if shouldClearStickySession(account, req.RequestedModel) || !openAISchedulingPlatformMatchesAccount(ctx, account, req.Platform) || !account.IsOpenAICompatible() || !account.IsSchedulable() {
		clearBinding()
		return nil, false, nil
	}
	if compatible, reason := s.isAccountRequestCompatibleReason(ctx, account, req); !compatible {
		if reason == "model_not_supported" && s.shouldPreserveSticky(ctx, account, req) {
			return nil, true, nil
		}
		return nil, false, nil
	}
	if !s.service.isAccountSchedulableForRPM(ctx, account) {
		return nil, false, nil
	}
	if !s.isAccountTransportCompatible(account, req.RequiredTransport) {
		clearBinding()
		return nil, false, nil
	}
	origAccount := account
	account = s.service.recheckSelectedOpenAIAccountFromDB(ctx, origAccount, req.GroupID, req.Platform, req.RequestedModel, req.RequireCompact, req.RequiredCapability)
	if account == nil {
		if s.shouldPreserveSticky(ctx, origAccount, req) {
			return nil, true, nil
		}
		clearBinding()
		return nil, false, nil
	}
	if !s.service.openAIAccountMatchesSchedulingGroup(account, req.GroupID) || !s.isAccountRequestCompatible(ctx, account, req) || !s.isAccountTransportCompatible(account, req.RequiredTransport) {
		clearBinding()
		return nil, false, nil
	}
	if openAICapacityTargetKeyExcluded(req.ExcludedConcurrencyTargets, account) {
		return nil, false, nil
	}
	// Free-tier soft gate: sticky session must not pin an over-quota free OAuth account.
	// Admin QueryQuota / import probes do not use this path.
	if account != nil && len(s.filterGrokFreeQuotaAccounts(ctx, []Account{*account})) == 0 {
		clearBinding()
		return nil, false, nil
	}
	// Team+model cool: sticky must not pin a sibling under the same team 429 window.
	now := time.Now()
	upstreamModel := canonicalOpenAIAccountSchedulingModel(account, req.RequestedModel)
	if account != nil && isGrokTeamModelRateLimited(account, upstreamModel, now) {
		clearBinding()
		return nil, false, nil
	}
	if account != nil && isGrokModelQuotaBlocked(account.ID, upstreamModel, now) {
		clearBinding()
		return nil, false, nil
	}
	escapeCfg := s.service.openAIStickyEscapeConfig()
	if reason, errorRate, ttft, shouldEscape := s.shouldEscapeStickyAccount(accountID, escapeCfg); shouldEscape && !req.DisableStickyEscape {
		slog.Info("sticky_escape_triggered",
			"account_id", accountID,
			"reason", reason,
			"error_rate", errorRate,
			"ttft", ttft,
		)
		return nil, true, nil
	}
	result, acquireErr := s.service.tryAcquireAccountSlot(ctx, account)
	if acquireErr != nil && req.DisableStickyEscape {
		return nil, false, acquireErr
	}
	if acquireErr == nil && result != nil && result.Acquired {
		if !req.PreserveStickyBinding {
			_ = s.service.refreshStickySessionTTL(ctx, req.GroupID, sessionHash, s.service.openAIWSSessionStickyTTL())
		}
		return attachSelectionProfitGate(ctx, &AccountSelectionResult{
			Account:     account,
			Acquired:    true,
			ReleaseFunc: result.ReleaseFunc,
		}), false, nil
	}

	cfg := s.service.schedulingConfig()
	// WaitPlan.MaxConcurrency 使用 Concurrency（非 EffectiveLoadFactor），因为 WaitPlan 控制的是 Redis 实际并发槽位等待。
	if s.service.concurrencyService != nil {
		if escapeCfg.enabled && !req.DisableStickyEscape && acquireErr == nil && result != nil && !result.Acquired {
			errorRate, ttft, _ := s.stats.snapshot(accountID)
			slog.Info("sticky_escape_triggered",
				"account_id", accountID,
				"reason", "concurrency_full",
				"error_rate", errorRate,
				"ttft", ttft,
			)
			return nil, true, nil
		}
		return attachSelectionProfitGate(ctx, &AccountSelectionResult{
			Account: account,
			WaitPlan: &AccountWaitPlan{
				AccountID:      accountID,
				MaxConcurrency: account.Concurrency,
				Timeout:        cfg.StickySessionWaitTimeout,
				MaxWaiting:     cfg.StickySessionMaxWaiting,
			},
		}), false, nil
	}
	return nil, false, nil
}

func openAIAccountSchedulingPriority(account *Account) int {
	if account == nil {
		return 0
	}
	return account.Priority
}

func (s *defaultOpenAIAccountScheduler) shouldEscapeStickyAccount(accountID int64, cfg openAIStickyEscapeConfig) (reason string, errorRate float64, ttft float64, shouldEscape bool) {
	if !cfg.enabled || s == nil || s.stats == nil || accountID <= 0 {
		return "", 0, 0, false
	}
	errorRate, ttft, hasTTFT := s.stats.snapshot(accountID)
	if hasTTFT && ttft > cfg.ttftMs {
		return "ttft", errorRate, ttft, true
	}
	if errorRate > cfg.errorRate {
		return "error_rate", errorRate, ttft, true
	}
	return "", errorRate, ttft, false
}

type openAIAccountCandidateScore struct {
	account         *Account
	loadInfo        *AccountLoadInfo
	loadKnown       bool
	preferred       bool
	score           float64
	priority        int
	errorRate       float64
	ttft            float64
	hasTTFT         bool
	imageCostKnown  bool
	imageCostStatus string
	imageCostRank   int
	imageCostValue  float64
}

type openAIAccountCandidateHeap []openAIAccountCandidateScore

func (h openAIAccountCandidateHeap) Len() int {
	return len(h)
}

func (h openAIAccountCandidateHeap) Less(i, j int) bool {
	// 最小堆根节点保存“最差”候选，便于 O(log k) 维护 topK。
	return isOpenAIAccountCandidateBetter(h[j], h[i])
}

func (h openAIAccountCandidateHeap) Swap(i, j int) {
	h[i], h[j] = h[j], h[i]
}

func (h *openAIAccountCandidateHeap) Push(x any) {
	candidate, ok := x.(openAIAccountCandidateScore)
	if !ok {
		panic("openAIAccountCandidateHeap: invalid element type")
	}
	*h = append(*h, candidate)
}

func (h *openAIAccountCandidateHeap) Pop() any {
	old := *h
	n := len(old)
	last := old[n-1]
	*h = old[:n-1]
	return last
}

func isOpenAIAccountCandidateBetter(left openAIAccountCandidateScore, right openAIAccountCandidateScore) bool {
	if left.score != right.score {
		return left.score > right.score
	}
	if tier := compareAccountSchedulingTier(left.account, right.account); tier != 0 {
		return tier < 0
	}
	if left.loadInfo.LoadRate != right.loadInfo.LoadRate {
		return left.loadInfo.LoadRate < right.loadInfo.LoadRate
	}
	if left.loadInfo.WaitingCount != right.loadInfo.WaitingCount {
		return left.loadInfo.WaitingCount < right.loadInfo.WaitingCount
	}
	return left.account.ID < right.account.ID
}

func selectTopKOpenAICandidates(candidates []openAIAccountCandidateScore, topK int) []openAIAccountCandidateScore {
	if len(candidates) == 0 {
		return nil
	}
	if topK <= 0 {
		topK = 1
	}
	if topK >= len(candidates) {
		ranked := append([]openAIAccountCandidateScore(nil), candidates...)
		sort.Slice(ranked, func(i, j int) bool {
			return isOpenAIAccountCandidateBetter(ranked[i], ranked[j])
		})
		return ranked
	}

	best := make(openAIAccountCandidateHeap, 0, topK)
	for _, candidate := range candidates {
		if len(best) < topK {
			heap.Push(&best, candidate)
			continue
		}
		if isOpenAIAccountCandidateBetter(candidate, best[0]) {
			best[0] = candidate
			heap.Fix(&best, 0)
		}
	}

	ranked := make([]openAIAccountCandidateScore, len(best))
	copy(ranked, best)
	sort.Slice(ranked, func(i, j int) bool {
		return isOpenAIAccountCandidateBetter(ranked[i], ranked[j])
	})
	return ranked
}

type openAISelectionRNG struct {
	state uint64
}

func newOpenAISelectionRNG(seed uint64) openAISelectionRNG {
	if seed == 0 {
		seed = 0x9e3779b97f4a7c15
	}
	return openAISelectionRNG{state: seed}
}

func (r *openAISelectionRNG) nextUint64() uint64 {
	// xorshift64*
	x := r.state
	x ^= x >> 12
	x ^= x << 25
	x ^= x >> 27
	r.state = x
	return x * 2685821657736338717
}

func (r *openAISelectionRNG) nextFloat64() float64 {
	// [0,1)
	return float64(r.nextUint64()>>11) / (1 << 53)
}

func deriveOpenAISelectionSeed(req OpenAIAccountScheduleRequest) uint64 {
	hasher := fnv.New64a()
	writeValue := func(value string) {
		trimmed := strings.TrimSpace(value)
		if trimmed == "" {
			return
		}
		_, _ = hasher.Write([]byte(trimmed))
		_, _ = hasher.Write([]byte{0})
	}

	writeValue(req.SessionHash)
	writeValue(req.PreviousResponseID)
	writeValue(req.RequestedModel)
	if req.GroupID != nil {
		_, _ = hasher.Write([]byte(strconv.FormatInt(*req.GroupID, 10)))
	}

	seed := hasher.Sum64()
	// 对“无会话锚点”的纯负载均衡请求引入时间熵，避免固定命中同一账号。
	if strings.TrimSpace(req.SessionHash) == "" && strings.TrimSpace(req.PreviousResponseID) == "" {
		seed ^= uint64(time.Now().UnixNano())
	}
	if seed == 0 {
		seed = uint64(time.Now().UnixNano()) ^ 0x9e3779b97f4a7c15
	}
	return seed
}

func buildOpenAIWeightedSelectionOrder(
	candidates []openAIAccountCandidateScore,
	req OpenAIAccountScheduleRequest,
) []openAIAccountCandidateScore {
	if len(candidates) <= 1 {
		return append([]openAIAccountCandidateScore(nil), candidates...)
	}

	pool := append([]openAIAccountCandidateScore(nil), candidates...)
	weights := make([]float64, len(pool))
	minScore := pool[0].score
	for i := 1; i < len(pool); i++ {
		if pool[i].score < minScore {
			minScore = pool[i].score
		}
	}
	for i := range pool {
		// 将 top-K 分值平移到正区间，避免“单一最高分账号”长期垄断。
		weight := (pool[i].score - minScore) + 1.0
		if math.IsNaN(weight) || math.IsInf(weight, 0) || weight <= 0 {
			weight = 1.0
		}
		weights[i] = weight
	}

	order := make([]openAIAccountCandidateScore, 0, len(pool))
	rng := newOpenAISelectionRNG(deriveOpenAISelectionSeed(req))
	for len(pool) > 0 {
		total := 0.0
		for _, w := range weights {
			total += w
		}

		selectedIdx := 0
		if total > 0 {
			r := rng.nextFloat64() * total
			acc := 0.0
			for i, w := range weights {
				acc += w
				if r <= acc {
					selectedIdx = i
					break
				}
			}
		} else {
			selectedIdx = int(rng.nextUint64() % uint64(len(pool)))
		}

		order = append(order, pool[selectedIdx])
		pool = append(pool[:selectedIdx], pool[selectedIdx+1:]...)
		weights = append(weights[:selectedIdx], weights[selectedIdx+1:]...)
	}
	return order
}

func (s *defaultOpenAIAccountScheduler) buildOpenAIAccountLoadPlan(
	ctx context.Context,
	req OpenAIAccountScheduleRequest,
	filtered []*Account,
	loadMap map[int64]*AccountLoadInfo,
) openAIAccountLoadPlan {
	allCandidates := make([]openAIAccountCandidateScore, 0, len(filtered))
	for _, account := range filtered {
		loadInfo, loadKnown := loadMap[account.ID]
		if !loadKnown || loadInfo == nil {
			loadInfo = &AccountLoadInfo{AccountID: account.ID}
			loadKnown = false
		}
		errorRate, ttft, hasTTFT := 0.0, 0.0, false
		if s.stats != nil {
			errorRate, ttft, hasTTFT = s.stats.snapshot(account.ID)
		}
		allCandidates = append(allCandidates, openAIAccountCandidateScore{
			account:   account,
			loadInfo:  loadInfo,
			loadKnown: loadKnown,
			preferred: isAccountPreferredForGroup(account, req.GroupID),
			errorRate: errorRate,
			ttft:      ttft,
			hasTTFT:   hasTTFT,
		})
	}

	candidates := allCandidates
	staleSnapshotCompactRetry := make([]openAIAccountCandidateScore, 0, len(allCandidates))
	if req.RequireCompact {
		candidates = make([]openAIAccountCandidateScore, 0, len(allCandidates))
		for _, candidate := range allCandidates {
			if openAICompactSupportTier(candidate.account) == 0 {
				staleSnapshotCompactRetry = append(staleSnapshotCompactRetry, candidate)
				continue
			}
			candidates = append(candidates, candidate)
		}
	}

	plan := openAIAccountLoadPlan{
		allCandidates:             allCandidates,
		candidates:                candidates,
		staleSnapshotCompactRetry: staleSnapshotCompactRetry,
		candidateCount:            len(candidates),
	}
	if len(candidates) == 0 {
		plan.selectionOrder = s.buildOpenAISelectionOrder(req, plan)
		return plan
	}

	minPriority, maxPriority := openAIAccountSchedulingPriority(candidates[0].account), openAIAccountSchedulingPriority(candidates[0].account)
	maxWaiting := 1
	loadRateSum := 0.0
	loadRateSumSquares := 0.0
	minTTFT, maxTTFT := 0.0, 0.0
	hasTTFTSample := false
	for i := range candidates {
		candidate := &candidates[i]
		candidate.priority = openAIAccountSchedulingPriority(candidate.account)
		if candidate.priority < minPriority {
			minPriority = candidate.priority
		}
		if candidate.priority > maxPriority {
			maxPriority = candidate.priority
		}
		if candidate.loadInfo.WaitingCount > maxWaiting {
			maxWaiting = candidate.loadInfo.WaitingCount
		}
		if candidate.hasTTFT && candidate.ttft > 0 {
			if !hasTTFTSample {
				minTTFT, maxTTFT = candidate.ttft, candidate.ttft
				hasTTFTSample = true
			} else {
				if candidate.ttft < minTTFT {
					minTTFT = candidate.ttft
				}
				if candidate.ttft > maxTTFT {
					maxTTFT = candidate.ttft
				}
			}
		}
		loadRate := float64(candidate.loadInfo.LoadRate)
		loadRateSum += loadRate
		loadRateSumSquares += loadRate * loadRate
	}
	plan.loadSkew = calcLoadSkewByMoments(loadRateSum, loadRateSumSquares, len(candidates))

	weights := s.service.openAIWSSchedulerWeightsForRequest(ctx)
	now := time.Now()
	upstreamCostFactors := map[int64]float64(nil)
	if req.UseUpstreamTokenCost && weights.UpstreamCost > 0 {
		accounts := make([]*Account, 0, len(candidates))
		for _, candidate := range candidates {
			accounts = append(accounts, candidate.account)
		}
		upstreamCostFactors = openAIUpstreamCostFactors(accounts, now, s.service.openAIOAuthSchedulingRateMultiplier(ctx))
		for _, factor := range upstreamCostFactors {
			if factor != openAIUpstreamCostNeutralFactor {
				plan.includeOverflowFallback = true
				break
			}
		}
	}

	// Reset 因子（use-it-or-lose-it）：优先读取 Codex 5h 重置时间，回退到会话窗口。
	// 剩余时间越短 → 因子越接近 1（越早重置越优先用尽）。无活跃窗口的账号因子为 0。
	// 仅在 weights.Reset > 0 时计算，默认关闭不影响原有行为。
	minResetRemaining, maxResetRemaining := 0.0, 0.0
	hasResetSample := false
	if weights.Reset > 0 {
		for _, candidate := range candidates {
			end, ok := openAISchedulingResetWindowEnd(candidate.account, now)
			if !ok {
				continue
			}
			remaining := end.Sub(now).Seconds()
			if !hasResetSample {
				minResetRemaining, maxResetRemaining = remaining, remaining
				hasResetSample = true
				continue
			}
			if remaining < minResetRemaining {
				minResetRemaining = remaining
			}
			if remaining > maxResetRemaining {
				maxResetRemaining = remaining
			}
		}
	}

	for i := range candidates {
		item := &candidates[i]
		priorityFactor := 1.0
		if maxPriority > minPriority {
			priorityFactor = 1 - float64(item.priority-minPriority)/float64(maxPriority-minPriority)
		}
		loadFactor := 1 - clamp01(float64(item.loadInfo.LoadRate)/100.0)
		queueFactor := 1 - clamp01(float64(item.loadInfo.WaitingCount)/float64(maxWaiting))
		errorFactor := 1 - clamp01(item.errorRate)
		ttftFactor := 0.5
		if item.hasTTFT && hasTTFTSample && maxTTFT > minTTFT {
			ttftFactor = 1 - clamp01((item.ttft-minTTFT)/(maxTTFT-minTTFT))
		}
		resetFactor := 0.0
		if weights.Reset > 0 && hasResetSample {
			if end, ok := openAISchedulingResetWindowEnd(item.account, now); ok {
				if maxResetRemaining > minResetRemaining {
					resetFactor = 1 - clamp01((end.Sub(now).Seconds()-minResetRemaining)/(maxResetRemaining-minResetRemaining))
				} else {
					// 所有有窗口的账号剩余时间相同：一律给满分，让其优于无窗口账号。
					resetFactor = 1
				}
			}
		}
		quotaHeadroomFactor := 0.0
		if weights.QuotaHeadroom > 0 {
			quotaHeadroomFactor = openAIQuotaHeadroomFactor(item.account, now)
		}
		upstreamCostFactor := openAIUpstreamCostNeutralFactor
		if factor, ok := upstreamCostFactors[item.account.ID]; ok {
			upstreamCostFactor = factor
		}

		item.score = weights.Priority*priorityFactor +
			weights.Load*loadFactor +
			weights.Queue*queueFactor +
			weights.ErrorRate*errorFactor +
			weights.TTFT*ttftFactor +
			weights.Reset*resetFactor +
			weights.QuotaHeadroom*quotaHeadroomFactor
		if !item.preferred {
			item.score += weights.UpstreamCost * (upstreamCostFactor - openAIUpstreamCostNeutralFactor)
		}
		if req.StickyWeighted {
			if req.PreviousResponseCanMove && req.StickyPreviousAccountID > 0 && item.account.ID == req.StickyPreviousAccountID {
				item.score += weights.Previous
			}
			if req.StickyAccountID > 0 && item.account.ID == req.StickyAccountID {
				item.score += weights.SessionSticky
			}
		}
	}
	plan.candidates = candidates

	plan.topK = s.service.openAIWSLBTopKForRequest(ctx)
	if plan.topK > len(candidates) {
		plan.topK = len(candidates)
	}
	if plan.topK <= 0 {
		plan.topK = 1
	}

	plan.selectionOrder = s.buildOpenAISelectionOrder(req, plan)
	return plan
}

func (s *defaultOpenAIAccountScheduler) buildOpenAISelectionOrder(
	req OpenAIAccountScheduleRequest,
	plan openAIAccountLoadPlan,
) []openAIAccountCandidateScore {
	for i := range plan.candidates {
		plan.candidates[i].preferred = isAccountPreferredForGroup(plan.candidates[i].account, req.GroupID)
	}
	for i := range plan.allCandidates {
		plan.allCandidates[i].preferred = isAccountPreferredForGroup(plan.allCandidates[i].account, req.GroupID)
	}
	buildSelectionOrder := func(pool []openAIAccountCandidateScore) []openAIAccountCandidateScore {
		if len(pool) == 0 || plan.topK <= 0 {
			return nil
		}
		groupTopK := plan.topK
		if len(pool) > 0 && pool[0].preferred {
			groupTopK = len(pool)
		}
		if groupTopK > len(pool) {
			groupTopK = len(pool)
		}
		ranked := selectTopKOpenAICandidates(pool, groupTopK)
		if pool[0].preferred {
			// Preferred pools are rate-neutral: keep priority, load, queue and
			// stable ID as the tie-breakers, never upstream rate/cost.
			sort.SliceStable(ranked, func(i, j int) bool {
				left, right := ranked[i], ranked[j]
				if left.score != right.score {
					return left.score > right.score
				}
				if left.priority != right.priority {
					return left.priority < right.priority
				}
				if left.loadInfo.LoadRate != right.loadInfo.LoadRate {
					return left.loadInfo.LoadRate < right.loadInfo.LoadRate
				}
				if left.loadInfo.WaitingCount != right.loadInfo.WaitingCount {
					return left.loadInfo.WaitingCount < right.loadInfo.WaitingCount
				}
				return left.account.ID < right.account.ID
			})
			if req.StickyWeighted {
				for _, stickyID := range []int64{req.StickyPreviousAccountID, req.StickyAccountID} {
					if stickyID <= 0 {
						continue
					}
					for i, candidate := range ranked {
						if candidate.account != nil && candidate.account.ID == stickyID {
							primary := append([]openAIAccountCandidateScore{candidate}, ranked[:i]...)
							primary = append(primary, ranked[i+1:]...)
							return primary
						}
					}
				}
			}
			return ranked
		}
		var primary []openAIAccountCandidateScore
		if req.StickyWeighted {
			for _, stickyID := range []int64{req.StickyPreviousAccountID, req.StickyAccountID} {
				if stickyID <= 0 {
					continue
				}
				for i, candidate := range ranked {
					if candidate.account != nil && candidate.account.ID == stickyID {
						primary = append([]openAIAccountCandidateScore{candidate}, ranked[:i]...)
						primary = append(primary, ranked[i+1:]...)
						break
					}
				}
				if len(primary) > 0 {
					break
				}
			}
		}
		if len(primary) == 0 {
			primary = buildOpenAIWeightedSelectionOrder(ranked, req)
		}
		if !plan.includeOverflowFallback || groupTopK >= len(pool) {
			return primary
		}

		selected := make(map[int64]struct{}, len(primary))
		for _, candidate := range primary {
			selected[candidate.account.ID] = struct{}{}
		}
		overflow := make([]openAIAccountCandidateScore, 0, len(pool)-len(primary))
		for _, candidate := range pool {
			if _, ok := selected[candidate.account.ID]; !ok {
				overflow = append(overflow, candidate)
			}
		}
		sort.Slice(overflow, func(i, j int) bool {
			return isOpenAIAccountCandidateBetter(overflow[i], overflow[j])
		})
		return append(primary, overflow...)
	}
	buildPriorityAwareSelectionOrder := func(pool []openAIAccountCandidateScore) []openAIAccountCandidateScore {
		if len(pool) == 0 {
			return nil
		}
		orderedPool := append([]openAIAccountCandidateScore(nil), pool...)
		sort.SliceStable(orderedPool, func(i, j int) bool {
			left, right := orderedPool[i], orderedPool[j]
			lp, rp := openAIAccountSchedulingPriority(left.account), openAIAccountSchedulingPriority(right.account)
			if lp != rp {
				return lp < rp
			}
			if left.preferred || right.preferred {
				return compareAccountSchedulingPriorityOnly(left.account, right.account) < 0
			}
			return compareAccountSchedulingTier(left.account, right.account) < 0
		})
		selectionOrder := make([]openAIAccountCandidateScore, 0, len(orderedPool))
		for start := 0; start < len(orderedPool); {
			end := start + 1
			for end < len(orderedPool) &&
				openAIAccountSchedulingPriority(orderedPool[end].account) == openAIAccountSchedulingPriority(orderedPool[start].account) &&
				((orderedPool[start].preferred && orderedPool[end].preferred && compareAccountSchedulingPriorityOnly(orderedPool[start].account, orderedPool[end].account) == 0) ||
					(!orderedPool[start].preferred && !orderedPool[end].preferred && compareAccountSchedulingTier(orderedPool[start].account, orderedPool[end].account) == 0)) {
				end++
			}
			selectionOrder = append(selectionOrder, buildSelectionOrder(orderedPool[start:end])...)
			start = end
		}
		return selectionOrder
	}

	if req.RequireCompact {
		supportedPreferred := make([]openAIAccountCandidateScore, 0, len(plan.candidates))
		supportedOrdinary := make([]openAIAccountCandidateScore, 0, len(plan.candidates))
		unknownPreferred := make([]openAIAccountCandidateScore, 0, len(plan.candidates))
		unknownOrdinary := make([]openAIAccountCandidateScore, 0, len(plan.candidates))
		for _, candidate := range plan.candidates {
			switch openAICompactSupportTier(candidate.account) {
			case 2:
				if candidate.preferred {
					supportedPreferred = append(supportedPreferred, candidate)
				} else {
					supportedOrdinary = append(supportedOrdinary, candidate)
				}
			case 1:
				if candidate.preferred {
					unknownPreferred = append(unknownPreferred, candidate)
				} else {
					unknownOrdinary = append(unknownOrdinary, candidate)
				}
			}
		}
		selectionOrder := make([]openAIAccountCandidateScore, 0, len(plan.allCandidates))
		// Compact capability remains the outer compatibility tier, while the
		// preferred pool remains ahead of ordinary accounts within each tier.
		selectionOrder = append(selectionOrder, buildPriorityAwareSelectionOrder(supportedPreferred)...)
		selectionOrder = append(selectionOrder, buildPriorityAwareSelectionOrder(supportedOrdinary)...)
		selectionOrder = append(selectionOrder, buildPriorityAwareSelectionOrder(unknownPreferred)...)
		selectionOrder = append(selectionOrder, buildPriorityAwareSelectionOrder(unknownOrdinary)...)
		if len(plan.staleSnapshotCompactRetry) > 0 && s.service.schedulerSnapshot != nil {
			selectionOrder = append(selectionOrder, sortOpenAICompactRetryCandidates(plan.staleSnapshotCompactRetry)...)
		}
		return selectionOrder
	}

	if req.RequiredImageCapability != "" && req.ImageCostRoutingMode != "" && req.ImageCostRoutingMode != "off" {
		preferred, ordinary := partitionPreferredCandidateScores(plan.candidates, req.GroupID)
		return append(buildImageCostSelectionOrder(req, preferred, buildPriorityAwareSelectionOrder), buildImageCostSelectionOrder(req, ordinary, buildPriorityAwareSelectionOrder)...)
	}
	preferred, ordinary := partitionPreferredCandidateScores(plan.candidates, req.GroupID)
	return append(buildPriorityAwareSelectionOrder(preferred), buildPriorityAwareSelectionOrder(ordinary)...)
}

func partitionPreferredCandidateScores(candidates []openAIAccountCandidateScore, groupID *int64) ([]openAIAccountCandidateScore, []openAIAccountCandidateScore) {
	views := make([]legacy.Candidate, len(candidates))
	mapped := make([]openAIAccountCandidateScore, len(candidates))
	for i, candidate := range candidates {
		candidate.preferred = candidate.preferred || isAccountPreferredForGroup(candidate.account, groupID)
		mapped[i] = candidate
		views[i] = legacyCandidateView(candidate.account, candidate.preferred, accountLoadRate(candidate.loadInfo))
	}
	preferredIndexes, ordinaryIndexes := (legacy.PreferredPolicy{}).PartitionPreferredIndices(views)
	preferred := make([]openAIAccountCandidateScore, 0, len(preferredIndexes))
	ordinary := make([]openAIAccountCandidateScore, 0, len(ordinaryIndexes))
	for _, index := range preferredIndexes {
		preferred = append(preferred, mapped[index])
	}
	for _, index := range ordinaryIndexes {
		ordinary = append(ordinary, mapped[index])
	}
	return preferred, ordinary
}

func buildImageCostSelectionOrder(req OpenAIAccountScheduleRequest, pool []openAIAccountCandidateScore, fallback func([]openAIAccountCandidateScore) []openAIAccountCandidateScore) []openAIAccountCandidateScore {
	if len(pool) == 0 {
		return nil
	}
	type imageCostBucket struct {
		known      bool
		statusRank int
		stale      bool
		value      float64
		candidates []openAIAccountCandidateScore
	}
	type imageCostClass struct {
		stale      bool
		statusRank int
	}
	classes := []imageCostClass{{false, 0}, {false, 1}, {true, 0}, {true, 1}}
	byClass := make(map[imageCostClass][]openAIAccountCandidateScore, len(classes))
	unknown := make([]openAIAccountCandidateScore, 0)
	for _, candidate := range pool {
		known, value, stale, statusRank, status := imageCostCandidateMetadata(req, candidate.account)
		candidate.imageCostKnown = known
		candidate.imageCostStatus = status
		candidate.imageCostValue = value
		if !known || statusRank > 1 {
			candidate.imageCostStatus = "unknown"
			unknown = append(unknown, candidate)
			continue
		}
		class := imageCostClass{stale: stale, statusRank: statusRank}
		byClass[class] = append(byClass[class], candidate)
	}

	buckets := make([]imageCostBucket, 0, len(pool))
	tolerance := req.ImageCostTolerancePercent
	if req.ImageCostRoutingMode == "strict_lowest" {
		tolerance = 0
	}
	for _, class := range classes {
		candidates := byClass[class]
		sort.SliceStable(candidates, func(i, j int) bool {
			if candidates[i].imageCostValue != candidates[j].imageCostValue {
				return candidates[i].imageCostValue < candidates[j].imageCostValue
			}
			return candidates[i].account.ID < candidates[j].account.ID
		})
		for _, candidate := range candidates {
			if len(buckets) == 0 || buckets[len(buckets)-1].stale != class.stale || buckets[len(buckets)-1].statusRank != class.statusRank {
				buckets = append(buckets, imageCostBucket{known: true, statusRank: class.statusRank, stale: class.stale, value: candidate.imageCostValue})
			}
			current := &buckets[len(buckets)-1]
			anchor := current.value
			within := (anchor == 0 && candidate.imageCostValue == 0) || (anchor > 0 && math.Abs(candidate.imageCostValue-anchor) <= anchor*tolerance/100+1e-12)
			if !within {
				buckets = append(buckets, imageCostBucket{known: true, statusRank: class.statusRank, stale: class.stale, value: candidate.imageCostValue})
				current = &buckets[len(buckets)-1]
			}
			current.candidates = append(current.candidates, candidate)
		}
	}
	if len(unknown) > 0 {
		buckets = append(buckets, imageCostBucket{candidates: unknown})
	}
	for rank := range buckets {
		for i := range buckets[rank].candidates {
			buckets[rank].candidates[i].imageCostRank = rank + 1
		}
	}
	out := make([]openAIAccountCandidateScore, 0, len(pool))
	for _, b := range buckets {
		out = append(out, fallback(b.candidates)...)
	}
	return out
}

func imageCostCandidateMetadata(req OpenAIAccountScheduleRequest, account *Account) (known bool, value float64, stale bool, statusRank int, status string) {
	stale = true
	statusRank = 2
	status = "unknown"
	if account == nil || account.UpstreamImagePricing == nil {
		return false, 0, stale, statusRank, status
	}
	p := account.UpstreamImagePricing
	stale = p.Stale
	switch p.Status {
	case UpstreamKeyImagePricingStatusAvailable:
		statusRank = 0
	case UpstreamKeyImagePricingStatusPartial:
		statusRank = 1
	default:
		return false, 0, stale, statusRank, status
	}
	switch req.ImageSizeTier {
	case "8K":
		// Older upstreams do not expose this optional tier. Its cost is unknown.
		if p.FinalCost8K != nil {
			value, known = *p.FinalCost8K, true
		}
	case "1K":
		if p.FinalCost1K != nil {
			value, known = *p.FinalCost1K, true
		}
	case "4K":
		if p.FinalCost4K != nil {
			value, known = *p.FinalCost4K, true
		}
	default:
		if p.FinalCost2K != nil {
			value, known = *p.FinalCost2K, true
		}
	}
	if !known || value < 0 || math.IsNaN(value) || math.IsInf(value, 0) {
		return false, 0, stale, statusRank, status
	}
	if req.ImageCostStaleAfterSeconds > 0 && p.ObservedAt != nil && time.Since(*p.ObservedAt) > time.Duration(req.ImageCostStaleAfterSeconds)*time.Second {
		stale = true
	}
	if stale {
		status = "stale"
		if statusRank == 1 {
			status = "partial_stale"
		}
	} else if statusRank == 1 {
		status = "partial"
	} else {
		status = "available"
	}
	return true, value, stale, statusRank, status
}

func sortOpenAICompactRetryCandidates(pool []openAIAccountCandidateScore) []openAIAccountCandidateScore {
	if len(pool) == 0 {
		return nil
	}
	ordered := append([]openAIAccountCandidateScore(nil), pool...)
	sort.SliceStable(ordered, func(i, j int) bool {
		a, b := ordered[i], ordered[j]
		if tier := compareAccountSchedulingTier(a.account, b.account); tier != 0 {
			return tier < 0
		}
		if a.loadInfo.LoadRate != b.loadInfo.LoadRate {
			return a.loadInfo.LoadRate < b.loadInfo.LoadRate
		}
		if a.loadInfo.WaitingCount != b.loadInfo.WaitingCount {
			return a.loadInfo.WaitingCount < b.loadInfo.WaitingCount
		}
		switch {
		case a.account.LastUsedAt == nil && b.account.LastUsedAt != nil:
			return true
		case a.account.LastUsedAt != nil && b.account.LastUsedAt == nil:
			return false
		case a.account.LastUsedAt == nil && b.account.LastUsedAt == nil:
			return false
		default:
			return a.account.LastUsedAt.Before(*b.account.LastUsedAt)
		}
	})
	return ordered
}

func (s *defaultOpenAIAccountScheduler) tryAcquireOpenAISelectionOrder(
	ctx context.Context,
	req OpenAIAccountScheduleRequest,
	selectionOrder []openAIAccountCandidateScore,
) (*AccountSelectionResult, bool, error) {
	budget := newOpenAISelectionProbeBudget()
	budget.enableLimit()
	return s.tryAcquireOpenAISelectionOrderWithBudget(ctx, req, selectionOrder, budget)
}

func (s *defaultOpenAIAccountScheduler) tryAcquireOpenAISelectionOrderWithBudget(
	ctx context.Context,
	req OpenAIAccountScheduleRequest,
	selectionOrder []openAIAccountCandidateScore,
	budget *openAISelectionProbeBudget,
) (*AccountSelectionResult, bool, error) {
	compactBlocked := false
	fullTargets := make(map[string]struct{})
	release := func(result *AcquireResult) {
		if result != nil && result.ReleaseFunc != nil {
			result.ReleaseFunc()
		}
	}
	for i := 0; i < len(selectionOrder); i++ {
		candidate := selectionOrder[i]
		if candidate.account == nil {
			continue
		}
		target := candidate.account.SchedulingConcurrencyTarget()
		if _, excluded := req.ExcludedConcurrencyTargets[target.Key()]; excluded {
			continue
		}
		if _, full := fullTargets[target.Key()]; full {
			continue
		}
		if candidate.loadKnown && target.Limit > 0 &&
			candidate.loadInfo.CurrentConcurrency >= target.Limit {
			fullTargets[target.Key()] = struct{}{}
			continue
		}

		result, attempted, acquireErr := s.tryAcquireOpenAIAccountSlot(ctx, candidate.account, budget)
		if !attempted {
			break
		}
		if acquireErr != nil {
			return nil, compactBlocked, acquireErr
		}
		if result == nil || !result.Acquired {
			fullTargets[target.Key()] = struct{}{}
			continue
		}

		fresh := s.service.resolveFreshSchedulableOpenAIAccount(ctx, candidate.account, req.Platform, req.RequestedModel, false, req.RequiredCapability)
		if fresh == nil || !s.isAccountTransportCompatible(fresh, req.RequiredTransport) || !s.isAccountRequestCompatible(ctx, fresh, req) {
			release(result)
			continue
		}
		if !s.consumeOpenAISelectionDBRecheck(budget) {
			release(result)
			break
		}
		fresh = s.service.recheckSelectedOpenAIAccountFromDB(ctx, fresh, req.GroupID, req.Platform, req.RequestedModel, false, req.RequiredCapability)
		if fresh == nil || !s.isAccountTransportCompatible(fresh, req.RequiredTransport) || !s.isAccountRequestCompatible(ctx, fresh, req) {
			release(result)
			continue
		}
		if req.RequireCompact && openAICompactSupportTier(fresh) == 0 {
			compactBlocked = true
			release(result)
			continue
		}

		freshTarget := fresh.SchedulingConcurrencyTarget()
		if _, excluded := req.ExcludedConcurrencyTargets[freshTarget.Key()]; excluded {
			release(result)
			continue
		}
		if !sameAdmissionTarget(ctx, target, freshTarget) {
			release(result)
			result, attempted, acquireErr = s.tryAcquireOpenAIAccountSlot(ctx, fresh, budget)
			if !attempted {
				continue
			}
			if acquireErr != nil {
				return nil, compactBlocked, acquireErr
			}
			if result == nil || !result.Acquired {
				continue
			}
		}
		preserveSticky := s.shouldPreserveWeightedSticky(ctx, req, fresh.ID)
		if req.SessionHash != "" && !req.PreserveStickyBinding && !preserveSticky {
			_ = s.service.bindOpenAIStickySessionDuringSelection(ctx, req.GroupID, req.SessionHash, fresh.ID)
		}
		return markPreserveStickyBinding(attachSelectionProfitGate(ctx, &AccountSelectionResult{
			Account:         fresh,
			Acquired:        true,
			ReleaseFunc:     result.ReleaseFunc,
			imageCostKnown:  candidate.imageCostKnown,
			imageCostStatus: candidate.imageCostStatus,
			imageCostRank:   candidate.imageCostRank,
			imageCostValue:  candidate.imageCostValue,
		}), preserveSticky), compactBlocked, nil
	}
	return nil, compactBlocked, nil
}

func (s *defaultOpenAIAccountScheduler) tryAcquireOpenAIAccountSlot(
	ctx context.Context,
	account *Account,
	budget *openAISelectionProbeBudget,
) (*AcquireResult, bool, error) {
	if account == nil {
		return nil, false, nil
	}
	target := account.SchedulingConcurrencyTarget()
	if s.service.concurrencyService != nil && target.Limit > 0 && !budget.recordAcquire(account.ID) {
		return nil, false, nil
	}
	result, err := s.service.tryAcquireAccountSlot(ctx, account)
	return result, true, err
}

func (s *defaultOpenAIAccountScheduler) consumeOpenAISelectionDBRecheck(budget *openAISelectionProbeBudget) bool {
	if s.service.schedulerSnapshot == nil || s.service.accountRepo == nil {
		return true
	}
	return budget.recordRecheck()
}

func (s *defaultOpenAIAccountScheduler) shouldPreserveSticky(
	ctx context.Context,
	account *Account,
	req OpenAIAccountScheduleRequest,
) bool {
	return s.service.shouldPreserveStickyOnUnsupportedModel(
		ctx,
		account,
		req.GroupID,
		req.Platform,
		req.RequestedModel,
		req.RequireCompact,
		req.RequiredCapability,
		req.RequiredImageCapability,
		req.RequiredTransport,
	)
}

func (s *defaultOpenAIAccountScheduler) shouldPreserveWeightedSticky(
	ctx context.Context,
	req OpenAIAccountScheduleRequest,
	selectedAccountID int64,
) bool {
	if req.StickyAccountID <= 0 {
		return false
	}
	if req.PreserveStickyBinding {
		return true
	}
	if !req.StickyWeighted || selectedAccountID == req.StickyAccountID || strings.TrimSpace(req.SessionHash) == "" {
		return false
	}
	if _, excluded := req.ExcludedIDs[req.StickyAccountID]; excluded {
		return false
	}
	stickyAcc, err := s.service.getSchedulableAccount(ctx, req.StickyAccountID)
	if err != nil || stickyAcc == nil || compositePoolPlatformDenied(ctx, stickyAcc.Platform) {
		return false
	}
	return s.shouldPreserveSticky(ctx, stickyAcc, req)
}

func (s *defaultOpenAIAccountScheduler) tryFallbackToWeightedSticky(
	ctx context.Context,
	req *OpenAIAccountScheduleRequest,
) (*AccountSelectionResult, error) {
	if !req.StickyWeighted || (req.RequiredImageCapability != "" && req.ImageCostRoutingMode != "" && req.ImageCostRoutingMode != "off") {
		// Image routing already applies stickiness inside each price layer. A
		// second direct sticky fallback here could jump to a more expensive tier.
		return nil, nil
	}
	accounts := make([]Account, 0, 2)
	for _, accountID := range []int64{req.StickyPreviousAccountID, req.StickyAccountID} {
		if accountID <= 0 {
			continue
		}
		if req.ExcludedIDs != nil {
			if _, excluded := req.ExcludedIDs[accountID]; excluded {
				continue
			}
		}
		account, err := s.service.getSchedulableAccount(ctx, accountID)
		if err != nil || account == nil {
			continue
		}
		if compositePoolPlatformDenied(ctx, account.Platform) {
			continue
		}
		accounts = append(accounts, *account)
	}
	ctx = s.service.prefetchOpenAISchedulingAdmission(ctx, accounts, req.RequestedModel, req.RequireCompact)
	for i := range accounts {
		account := &accounts[i]
		accountID := account.ID
		if !openAISchedulingPlatformMatchesAccount(ctx, account, req.Platform) || !account.IsOpenAICompatible() ||
			!account.IsSchedulable() || s.service.isOpenAIAccountRequestRuntimeBlockedWithContext(ctx, account, req.RequestedModel, req.RequireCompact) {
			continue
		}
		if req.GroupID != nil && s.service.schedulerSnapshot != nil {
			if group, groupErr := s.service.schedulerSnapshot.GetGroupByID(ctx, *req.GroupID); groupErr == nil &&
				group != nil && group.RequirePrivacySet && !account.IsPrivacySet() {
				continue
			}
		}
		if !s.isAccountRequestCompatible(ctx, account, *req) || !s.isAccountTransportCompatible(account, req.RequiredTransport) {
			continue
		}
		if !s.service.isAccountSchedulableForRPM(ctx, account) {
			continue
		}
		origAccount := account
		account = s.service.recheckSelectedOpenAIAccountFromDB(ctx, origAccount, req.GroupID, req.Platform, req.RequestedModel, req.RequireCompact, req.RequiredCapability)
		if account == nil {
			if accountID == req.StickyAccountID && strings.TrimSpace(req.SessionHash) != "" && !req.PreserveStickyBinding {
				if s.shouldPreserveSticky(ctx, origAccount, *req) {
					req.PreserveStickyBinding = true
				} else {
					_ = s.service.deleteStickySessionAccountID(ctx, req.GroupID, req.SessionHash)
				}
			}
			continue
		}
		if !s.service.openAIAccountMatchesSchedulingGroup(account, req.GroupID) {
			if accountID == req.StickyAccountID && strings.TrimSpace(req.SessionHash) != "" && !req.PreserveStickyBinding {
				_ = s.service.deleteStickySessionAccountID(ctx, req.GroupID, req.SessionHash)
			}
			continue
		}
		if !s.isAccountRequestCompatible(ctx, account, *req) || !s.isAccountTransportCompatible(account, req.RequiredTransport) {
			continue
		}
		if req.RequireCompact && openAICompactSupportTier(account) == 0 {
			continue
		}
		// Keep weighted sticky fallback subject to the same free-tier gate as the
		// normal and sticky selection paths. Otherwise an over-quota free account
		// could be reintroduced after the primary candidate pass.
		if len(s.filterGrokFreeQuotaAccounts(ctx, []Account{*account})) == 0 {
			continue
		}
		upstreamModel := canonicalOpenAIAccountSchedulingModel(account, req.RequestedModel)
		now := time.Now()
		if isGrokTeamModelRateLimited(account, upstreamModel, now) ||
			isGrokModelQuotaBlocked(account.ID, upstreamModel, now) {
			continue
		}
		result, acquireErr := s.service.tryAcquireAccountSlot(ctx, account)
		if acquireErr != nil {
			return nil, acquireErr
		}
		preserveSticky := s.shouldPreserveWeightedSticky(ctx, *req, account.ID)
		if result != nil && result.Acquired {
			if req.SessionHash != "" && !req.PreserveStickyBinding && !preserveSticky {
				_ = s.service.bindOpenAIStickySessionDuringSelection(ctx, req.GroupID, req.SessionHash, account.ID)
			}
			return markPreserveStickyBinding(attachSelectionProfitGate(ctx, &AccountSelectionResult{
				Account:     account,
				Acquired:    true,
				ReleaseFunc: result.ReleaseFunc,
			}), preserveSticky), nil
		}
		if s.service.concurrencyService != nil {
			cfg := s.service.schedulingConfig()
			return markPreserveStickyBinding(attachSelectionProfitGate(ctx, &AccountSelectionResult{
				Account: account,
				WaitPlan: &AccountWaitPlan{
					AccountID:      account.ID,
					MaxConcurrency: account.Concurrency,
					Timeout:        cfg.StickySessionWaitTimeout,
					MaxWaiting:     cfg.StickySessionMaxWaiting,
				},
			}), preserveSticky), nil
		}
	}
	return nil, nil
}

// openAISelectionFilterStats counts why candidates were dropped by the
// selectByLoadBalance initial filter. Historically these exclusions were
// silent (debug logs at best), so a "no available accounts" failure with
// excluded_account_count=0 was undiagnosable from the error alone (#4599).
// The reasons map is lazily allocated: on the happy path (nothing filtered
// out, or an account is eventually selected) no extra allocation happens.
type openAISelectionFilterStats struct {
	pool    int
	reasons map[string]int
	// modelRateLimitReasons breaks the aggregated model_rate_limited count down
	// by the persisted model-cooldown reason. It is diagnostics-only.
	modelRateLimitReasons map[string]int
}

func (s *openAISelectionFilterStats) exclude(reason string) {
	if s.reasons == nil {
		s.reasons = make(map[string]int, 4)
	}
	s.reasons[reason]++
}

// excludeModelRateLimited attributes an account excluded as model_rate_limited
// to the reason persisted with its (account, model) cooldown. nil accounts and
// unknown/legacy reasons fall back to "other" so keys stay bounded.
func (s *openAISelectionFilterStats) excludeModelRateLimited(ctx context.Context, account *Account, requestedModel string) {
	reason := modelRateLimitDiagnosticOtherReason
	if account != nil {
		if diagnostic, ok := account.activeModelRateLimitDiagnostic(ctx, requestedModel); ok {
			reason = diagnostic.Reason
		}
	}
	if s.modelRateLimitReasons == nil {
		s.modelRateLimitReasons = make(map[string]int, 4)
	}
	s.modelRateLimitReasons[reason]++
}

// summary renders deterministic exclusion statistics for scheduling error
// messages, e.g. "pool=3, filtered: model_not_supported=2 quota_auto_pause_7d=1".
// Reasons are sorted lexicographically so the output is stable for tests and
// log aggregation. extra, when non-empty, is appended as a trailing marker.
func (s openAISelectionFilterStats) summary(extra string) string {
	var b strings.Builder
	_, _ = b.WriteString("pool=")
	_, _ = b.WriteString(strconv.Itoa(s.pool))
	if len(s.reasons) > 0 {
		reasons := make([]string, 0, len(s.reasons))
		for reason := range s.reasons {
			reasons = append(reasons, reason)
		}
		sort.Strings(reasons)
		_, _ = b.WriteString(", filtered:")
		for _, reason := range reasons {
			_, _ = b.WriteString(" ")
			_, _ = b.WriteString(reason)
			_, _ = b.WriteString("=")
			_, _ = b.WriteString(strconv.Itoa(s.reasons[reason]))
		}
	}
	// Keep the aggregate model_rate_limited=<n> token intact for the handler
	// regex; the breakdown only adds attributed detail.
	if reasons := formatSelectionFailureReasonCounts(s.modelRateLimitReasons); reasons != "" {
		_, _ = b.WriteString(", model_rate_limited_reasons=")
		_, _ = b.WriteString(reasons)
	}
	if extra != "" {
		_, _ = b.WriteString(", ")
		_, _ = b.WriteString(extra)
	}
	return b.String()
}

func (s *defaultOpenAIAccountScheduler) selectByLoadBalance(
	ctx context.Context,
	req OpenAIAccountScheduleRequest,
) (*AccountSelectionResult, int, int, float64, int, string, error) {
	budget := newOpenAISelectionProbeBudget()
	emptyPreferredFallback := "not_configured"
	accounts, err := s.service.listSchedulableAccounts(ctx, req.GroupID, req.Platform)
	if err == nil {
		adaptiveCapture(ctx, accounts)
	}
	if err != nil {
		return nil, 0, 0, 0, 0, emptyPreferredFallback, err
	}
	if len(accounts) == 0 {
		return nil, 0, 0, 0, 0, emptyPreferredFallback, noAvailableOpenAISelectionError(req.RequestedModel, false, openAISelectionFilterStats{}.summary(""))
	}
	ctx = s.service.withAccountRPMPrefetch(ctx, accounts)
	// Local free-tier soft gate on the Grok scheduling path only (not admin probe).
	accounts = s.filterGrokFreeQuotaAccounts(ctx, accounts)
	if len(accounts) == 0 {
		return nil, 0, 0, 0, 0, emptyPreferredFallback, noAvailableOpenAISelectionError(req.RequestedModel, false, openAISelectionFilterStats{}.summary("grok_free_quota_soft_gate"))
	}
	// Team+model rate-limit cool: siblings of a 429'd team skip the hot model.
	if req.Platform == PlatformGrok {
		now := time.Now()
		filtered := filterGrokTeamModelRateLimitedAccounts(accounts, req.RequestedModel, now)
		if len(filtered) == 0 && len(accounts) > 0 {
			return nil, 0, 0, 0, 0, emptyPreferredFallback, noAvailableOpenAISelectionError(req.RequestedModel, false, openAISelectionFilterStats{}.summary("grok_team_model_rate_limit"))
		}
		if filtered != nil {
			accounts = filtered
		}
		// Per-account model free-usage soft-block (other models stay eligible).
		modelFiltered := filterGrokModelQuotaBlockedAccounts(accounts, req.RequestedModel, now)
		if len(modelFiltered) == 0 && len(accounts) > 0 {
			return nil, 0, 0, 0, 0, emptyPreferredFallback, noAvailableOpenAISelectionError(req.RequestedModel, false, openAISelectionFilterStats{}.summary("grok_model_quota_block"))
		}
		accounts = modelFiltered
	}

	ctx = s.service.prefetchOpenAISchedulingAdmission(ctx, accounts, req.RequestedModel, req.RequireCompact)
	filterStats := openAISelectionFilterStats{pool: len(accounts)}
	filtered := make([]*Account, 0, len(accounts))
	loadReq := make([]AccountWithConcurrency, 0, len(accounts))
	for i := range accounts {
		account := &accounts[i]
		if req.ExcludedIDs != nil {
			if _, excluded := req.ExcludedIDs[account.ID]; excluded {
				filterStats.exclude("excluded")
				continue
			}
		}
		if openAICapacityTargetKeyExcluded(req.ExcludedConcurrencyTargets, account) {
			filterStats.exclude("capacity_target_excluded")
			continue
		}
		if !account.IsSchedulable() {
			filterStats.exclude("not_schedulable")
			continue
		}
		if !openAISchedulingPlatformMatchesAccount(ctx, account, req.Platform) || !account.IsOpenAICompatible() {
			filterStats.exclude("platform_mismatch")
			continue
		}
		if s.service.isOpenAIAccountRequestRuntimeBlockedWithContext(ctx, account, req.RequestedModel, req.RequireCompact) {
			filterStats.exclude("runtime_blocked")
			continue
		}
		// require_privacy_set is a group-scoped eligibility gate. Do not mutate the
		// shared account: another group may intentionally allow accounts whose
		// upstream privacy setting has not been confirmed.
		// Select already resolved the group requirement into req.
		if req.RequirePrivacySet && !account.IsPrivacySet() {
			filterStats.exclude("privacy_not_set")
			continue
		}
		if compatible, reason := s.isAccountRequestCompatibleReason(ctx, account, req); !compatible {
			filterStats.exclude(reason)
			continue
		}
		if !s.isAccountTransportCompatible(account, req.RequiredTransport) {
			filterStats.exclude("transport_incompatible")
			continue
		}
		if !s.service.isAccountSchedulableForRPM(ctx, account) {
			filterStats.exclude("rpm_limit")
			continue
		}
		filtered = append(filtered, account)
		loadReq = append(loadReq, AccountSchedulingLoadDescriptor(account))
	}
	if len(filtered) == 0 {
		return nil, 0, 0, 0, 0, emptyPreferredFallback, noAvailableOpenAISelectionError(req.RequestedModel, false, filterStats.summary(""))
	}

	loadMap := map[int64]*AccountLoadInfo{}
	if s.service.concurrencyService != nil {
		if batchLoad, loadErr := s.service.concurrencyService.GetAccountsLoadBatch(ctx, loadReq); loadErr == nil {
			loadMap = batchLoad
		}
	}

	preferredAccounts, ordinaryAccounts := partitionPreferredAccountPointersForGroup(filtered, req.GroupID)
	preferredCandidateCount := len(preferredAccounts)
	preferredFallbackReason := emptyPreferredFallback
	// Weighted stickiness is a legitimate session constraint and must be
	// honored before the group-local preferred pool. Keep image-cost routing
	// out of this early path: image pricing is the outer compatibility tier and
	// applies stickiness inside the selected price layer.
	if preferredCandidateCount > 0 && req.StickyWeighted &&
		!(req.RequiredImageCapability != "" && req.ImageCostRoutingMode != "" && req.ImageCostRoutingMode != "off") {
		if sticky, stickyErr := s.tryFallbackToWeightedSticky(ctx, &req); stickyErr != nil {
			return nil, len(filtered), s.service.openAIWSLBTopKForRequest(ctx), 0, preferredCandidateCount, "sticky_error", stickyErr
		} else if sticky != nil {
			return sticky, len(filtered), s.service.openAIWSLBTopKForRequest(ctx), 0, preferredCandidateCount, "", nil
		}
	}
	var preferredAttempt openAIAccountLoadSelectionAttempt
	if preferredCandidateCount > 0 {
		preferredFallbackReason = "preferred_unavailable"
		preferredAttempt = s.trySelectByLoadBalancePool(ctx, req, preferredAccounts, loadMap, budget)
		if preferredAttempt.err != nil && (!preferredAttempt.noCompactCandidates || len(ordinaryAccounts) == 0) {
			return nil, preferredAttempt.candidateCount, preferredAttempt.topK, preferredAttempt.loadSkew, preferredCandidateCount, "preferred_error", preferredAttempt.err
		}
		if preferredAttempt.result != nil {
			return preferredAttempt.result, preferredAttempt.candidateCount, preferredAttempt.topK, preferredAttempt.loadSkew, preferredCandidateCount, "", nil
		}
	}

	finish := func(attempt openAIAccountLoadSelectionAttempt, fallbackReason string) (*AccountSelectionResult, int, int, float64, int, string, error) {
		result, candidateCount, topK, loadSkew, err := s.finishLoadBalanceSelectionFallback(ctx, req, attempt, budget, filterStats)
		if err != nil {
			return nil, candidateCount, topK, loadSkew, preferredCandidateCount, fallbackReason, err
		}
		if result != nil && result.Account != nil && isAccountPreferredForGroup(result.Account, req.GroupID) {
			return result, candidateCount, topK, loadSkew, preferredCandidateCount, "", nil
		}
		return result, candidateCount, topK, loadSkew, preferredCandidateCount, fallbackReason, nil
	}

	if req.SubscriptionPriority {
		subscriptionAccounts, regularAccounts := partitionOpenAIChatGPTSubscriptionAccounts(ordinaryAccounts)
		if len(subscriptionAccounts) > 0 {
			attempt := s.trySelectByLoadBalancePool(ctx, req, subscriptionAccounts, loadMap, budget)
			if attempt.err != nil && (!attempt.noCompactCandidates || len(regularAccounts) <= 0) {
				return nil, attempt.candidateCount, attempt.topK, attempt.loadSkew, preferredCandidateCount, preferredFallbackReason, attempt.err
			}
			if attempt.result != nil {
				return attempt.result, attempt.candidateCount, attempt.topK, attempt.loadSkew, preferredCandidateCount, preferredFallbackReason, nil
			}
			if len(regularAccounts) > 0 {
				regularAttempt := s.trySelectByLoadBalancePool(ctx, req, regularAccounts, loadMap, budget)
				if regularAttempt.err != nil && !regularAttempt.noCompactCandidates {
					return nil, regularAttempt.candidateCount, regularAttempt.topK, regularAttempt.loadSkew, preferredCandidateCount, preferredFallbackReason, regularAttempt.err
				}
				if regularAttempt.result != nil {
					return regularAttempt.result, regularAttempt.candidateCount, regularAttempt.topK, regularAttempt.loadSkew, preferredCandidateCount, preferredFallbackReason, nil
				}
				var result *AccountSelectionResult
				candidateCount, topK, loadSkew := regularAttempt.candidateCount, regularAttempt.topK, regularAttempt.loadSkew
				fallbackErr := regularAttempt.err
				if regularAttempt.err == nil {
					result, candidateCount, topK, loadSkew, fallbackErr = s.finishLoadBalanceSelectionFallback(ctx, req, combineOpenAISelectionAttempts(preferredAttempt, regularAttempt), budget, filterStats)
					if fallbackErr == nil && result != nil {
						if isAccountPreferredForGroup(result.Account, req.GroupID) {
							return result, candidateCount, topK, loadSkew, preferredCandidateCount, "", nil
						}
						return result, candidateCount, topK, loadSkew, preferredCandidateCount, preferredFallbackReason, nil
					}
				}
				// 常规池既无法获取也无法排队（含仅剩不支持 compact 的候选）时，
				// 回退到订阅池的等待计划：busy-but-waitable 的订阅账号不应因常规池存在
				// 而被丢弃，否则开启订阅优先反而让本可排队成功的请求硬失败。
				subResult, subCandidateCount, subTopK, subLoadSkew, subErr := s.finishLoadBalanceSelectionFallback(ctx, req, attempt, budget, filterStats)
				if subErr == nil && subResult != nil {
					return subResult, subCandidateCount, subTopK, subLoadSkew, preferredCandidateCount, preferredFallbackReason, nil
				}
				return result, candidateCount, topK, loadSkew, preferredCandidateCount, preferredFallbackReason, fallbackErr
			}
			return finish(combineOpenAISelectionAttempts(preferredAttempt, attempt), preferredFallbackReason)
		}
	}

	attempt := s.trySelectByLoadBalancePool(ctx, req, ordinaryAccounts, loadMap, budget)
	if attempt.err != nil {
		return nil, attempt.candidateCount, attempt.topK, attempt.loadSkew, preferredCandidateCount, preferredFallbackReason, attempt.err
	}
	if attempt.result != nil {
		return attempt.result, attempt.candidateCount, attempt.topK, attempt.loadSkew, preferredCandidateCount, preferredFallbackReason, nil
	}
	return finish(combineOpenAISelectionAttempts(preferredAttempt, attempt), preferredFallbackReason)
}

func combineOpenAISelectionAttempts(first, second openAIAccountLoadSelectionAttempt) openAIAccountLoadSelectionAttempt {
	if len(first.selectionOrder) == 0 {
		return second
	}
	if len(second.selectionOrder) == 0 {
		return first
	}
	combined := second
	combined.selectionOrder = make([]openAIAccountCandidateScore, 0, len(first.selectionOrder)+len(second.selectionOrder))
	combined.selectionOrder = append(combined.selectionOrder, first.selectionOrder...)
	combined.selectionOrder = append(combined.selectionOrder, second.selectionOrder...)
	combined.candidateCount = first.candidateCount + second.candidateCount
	if first.topK > combined.topK {
		combined.topK = first.topK
	}
	if first.loadSkew > combined.loadSkew {
		combined.loadSkew = first.loadSkew
	}
	combined.compactBlocked = first.compactBlocked || second.compactBlocked
	combined.noCompactCandidates = first.noCompactCandidates && second.noCompactCandidates
	return combined
}

func partitionOpenAIChatGPTSubscriptionAccounts(accounts []*Account) ([]*Account, []*Account) {
	subscriptionAccounts := make([]*Account, 0, len(accounts))
	regularAccounts := make([]*Account, 0, len(accounts))
	for _, account := range accounts {
		if account != nil && account.IsOpenAIChatGPTSubscription() {
			subscriptionAccounts = append(subscriptionAccounts, account)
			continue
		}
		regularAccounts = append(regularAccounts, account)
	}
	return subscriptionAccounts, regularAccounts
}

func (s *defaultOpenAIAccountScheduler) trySelectByLoadBalancePool(
	ctx context.Context,
	req OpenAIAccountScheduleRequest,
	filtered []*Account,
	loadMap map[int64]*AccountLoadInfo,
	budget *openAISelectionProbeBudget,
) openAIAccountLoadSelectionAttempt {
	plan := s.buildOpenAIAccountLoadPlan(ctx, req, filtered, loadMap)
	if openAICostOverflowExpanded(req, plan) {
		budget.enableLimit()
	}
	attempt := openAIAccountLoadSelectionAttempt{
		selectionOrder: plan.selectionOrder,
		candidateCount: plan.candidateCount,
		topK:           plan.topK,
		loadSkew:       plan.loadSkew,
	}
	if req.RequireCompact && len(plan.candidates) == 0 && len(plan.staleSnapshotCompactRetry) == 0 {
		attempt.noCompactCandidates = true
		attempt.err = ErrNoAvailableCompactAccounts
		return attempt
	}
	if req.RequireCompact && len(attempt.selectionOrder) == 0 && s.service.schedulerSnapshot == nil {
		attempt.noCompactCandidates = true
		attempt.err = ErrNoAvailableCompactAccounts
		return attempt
	}
	if len(attempt.selectionOrder) == 0 {
		attempt.compactBlocked = req.RequireCompact && len(plan.allCandidates) > 0
		return attempt
	}

	result, compactBlocked, acquireErr := s.tryAcquireOpenAISelectionOrderWithBudget(ctx, req, attempt.selectionOrder, budget)
	attempt.compactBlocked = compactBlocked
	if acquireErr != nil {
		attempt.err = acquireErr
		return attempt
	}
	if result != nil {
		attempt.result = result
		return attempt
	}

	if s.service.concurrencyService != nil && !budget.acquireExhausted() {
		loadReq := buildOpenAIAccountLoadRequest(filtered)
		if freshLoadMap, loadErr := s.service.concurrencyService.GetAccountsLoadBatchFresh(ctx, loadReq); loadErr == nil {
			freshPlan := s.buildOpenAIAccountLoadPlan(ctx, req, filtered, freshLoadMap)
			if openAICostOverflowExpanded(req, freshPlan) {
				budget.enableLimit()
			}
			if len(freshPlan.selectionOrder) > 0 {
				freshResult, freshCompactBlocked, freshAcquireErr := s.tryAcquireOpenAISelectionOrderWithBudget(ctx, req, freshPlan.selectionOrder, budget)
				if freshAcquireErr != nil {
					attempt.err = freshAcquireErr
					return attempt
				}
				if freshResult != nil {
					attempt.result = freshResult
					attempt.selectionOrder = freshPlan.selectionOrder
					attempt.candidateCount = freshPlan.candidateCount
					attempt.topK = freshPlan.topK
					attempt.loadSkew = freshPlan.loadSkew
					return attempt
				}
				attempt.compactBlocked = attempt.compactBlocked || freshCompactBlocked
				attempt.selectionOrder = freshPlan.selectionOrder
				attempt.candidateCount = freshPlan.candidateCount
				attempt.topK = freshPlan.topK
				attempt.loadSkew = freshPlan.loadSkew
			}
		}
	}

	return attempt
}

func openAICostOverflowExpanded(req OpenAIAccountScheduleRequest, plan openAIAccountLoadPlan) bool {
	if !plan.includeOverflowFallback || plan.topK <= 0 {
		return false
	}
	if !req.RequireCompact {
		return len(plan.candidates) > plan.topK
	}
	supported, unknown := 0, 0
	for _, candidate := range plan.candidates {
		switch openAICompactSupportTier(candidate.account) {
		case 2:
			supported++
		case 1:
			unknown++
		}
	}
	return supported > plan.topK || unknown > plan.topK
}

func buildOpenAIAccountLoadRequest(accounts []*Account) []AccountWithConcurrency {
	loadReq := make([]AccountWithConcurrency, 0, len(accounts))
	for _, account := range accounts {
		if account == nil {
			continue
		}
		loadReq = append(loadReq, AccountSchedulingLoadDescriptor(account))
	}
	return loadReq
}

func (s *defaultOpenAIAccountScheduler) finishLoadBalanceSelectionFallback(
	ctx context.Context,
	req OpenAIAccountScheduleRequest,
	attempt openAIAccountLoadSelectionAttempt,
	budget *openAISelectionProbeBudget,
	filterStats openAISelectionFilterStats,
) (*AccountSelectionResult, int, int, float64, error) {
	candidateCount := attempt.candidateCount
	topK := attempt.topK
	loadSkew := attempt.loadSkew

	if len(attempt.selectionOrder) == 0 {
		return nil, candidateCount, topK, loadSkew, noAvailableOpenAISelectionError(req.RequestedModel, attempt.compactBlocked, filterStats.summary("selection_order_empty"))
	}

	if stickyFallback, stickyErr := s.tryFallbackToWeightedSticky(ctx, &req); stickyErr != nil {
		return nil, candidateCount, topK, loadSkew, stickyErr
	} else if stickyFallback != nil {
		return stickyFallback, candidateCount, topK, loadSkew, nil
	}

	cfg := s.service.schedulingConfig()
	compactBlocked := attempt.compactBlocked
	// WaitPlan.MaxConcurrency 使用 Concurrency（非 EffectiveLoadFactor），因为 WaitPlan 控制的是 Redis 实际并发槽位等待。
	passes := 1
	if budget != nil && budget.limited {
		passes = 4
	}
	for pass := 0; pass < passes; pass++ {
		wantAttempted := pass == 1 || pass == 3
		wantKnownFull := pass >= 2
		for _, candidate := range attempt.selectionOrder {
			if candidate.account == nil {
				continue
			}
			if budget != nil && budget.limited {
				knownFull := candidate.loadKnown && candidate.account.Concurrency > 0 &&
					candidate.loadInfo.CurrentConcurrency >= candidate.account.Concurrency
				if budget.wasAttempted(candidate.account.ID) != wantAttempted || knownFull != wantKnownFull {
					continue
				}
			}
			fresh := s.service.resolveFreshSchedulableOpenAIAccount(ctx, candidate.account, req.Platform, req.RequestedModel, false, req.RequiredCapability)
			if fresh == nil || !s.isAccountTransportCompatible(fresh, req.RequiredTransport) || !s.isAccountRequestCompatible(ctx, fresh, req) {
				continue
			}
			if !s.consumeOpenAISelectionDBRecheck(budget) {
				return nil, candidateCount, topK, loadSkew, noAvailableOpenAISelectionError(req.RequestedModel, compactBlocked, filterStats.summary("selection_order_exhausted"))
			}
			fresh = s.service.recheckSelectedOpenAIAccountFromDB(ctx, fresh, req.GroupID, req.Platform, req.RequestedModel, false, req.RequiredCapability)
			if fresh == nil || !s.isAccountTransportCompatible(fresh, req.RequiredTransport) || !s.isAccountRequestCompatible(ctx, fresh, req) {
				continue
			}
			if req.RequireCompact && openAICompactSupportTier(fresh) == 0 {
				compactBlocked = true
				continue
			}
			preserveSticky := s.shouldPreserveWeightedSticky(ctx, req, fresh.ID)
			return markPreserveStickyBinding(attachSelectionProfitGate(ctx, &AccountSelectionResult{
				Account: fresh,
				WaitPlan: &AccountWaitPlan{
					AccountID:      fresh.ID,
					MaxConcurrency: fresh.Concurrency,
					Timeout:        cfg.FallbackWaitTimeout,
					MaxWaiting:     cfg.FallbackMaxWaiting,
				},
				imageCostKnown:  candidate.imageCostKnown,
				imageCostStatus: candidate.imageCostStatus,
				imageCostRank:   candidate.imageCostRank,
				imageCostValue:  candidate.imageCostValue,
			}), preserveSticky), candidateCount, topK, loadSkew, nil
		}
	}

	return nil, candidateCount, topK, loadSkew, noAvailableOpenAISelectionError(req.RequestedModel, compactBlocked, filterStats.summary("selection_order_exhausted"))
}

func (s *defaultOpenAIAccountScheduler) isAccountTransportCompatible(account *Account, requiredTransport OpenAIUpstreamTransport) bool {
	if requiredTransport == OpenAIUpstreamTransportAny || requiredTransport == OpenAIUpstreamTransportHTTPSSE {
		return true
	}
	if s == nil || s.service == nil {
		return false
	}
	return s.service.isOpenAIAccountTransportCompatible(account, requiredTransport)
}

func (s *defaultOpenAIAccountScheduler) lookupShadowParentAccount(ctx context.Context, id int64) *Account {
	if s == nil || s.service == nil {
		return nil
	}
	if s.service.schedulerSnapshot != nil {
		if account, err := s.service.schedulerSnapshot.GetAccount(ctx, id); err == nil && account != nil {
			return account
		}
	}
	if s.service.accountRepo == nil {
		return nil
	}
	account, _ := s.service.accountRepo.GetByID(ctx, id)
	return account
}

func (s *defaultOpenAIAccountScheduler) isAccountRequestCompatible(ctx context.Context, account *Account, req OpenAIAccountScheduleRequest) bool {
	compatible, _ := s.isAccountRequestCompatibleReason(ctx, account, req)
	return compatible
}

// isAccountRequestCompatibleReason reports whether the account can serve the
// request, and when it cannot, names the veto point. The reason feeds
// openAISelectionFilterStats so that "no available accounts" errors state why
// each candidate was dropped instead of failing silently (#4599).
func (s *defaultOpenAIAccountScheduler) isAccountRequestCompatibleReason(ctx context.Context, account *Account, req OpenAIAccountScheduleRequest) (bool, string) {
	if account == nil {
		return false, "account_nil"
	}
	if reason := AccountInputLengthFailureReason(ctx, account); reason != "" {
		return false, reason
	}
	if source, ok := CompositeRouteSourceFromContext(ctx); ok && source == CompositeRouteSourceAccount {
		if publicModel, modelOK := RequestedPublicModelFromContext(ctx); modelOK && !CompositeAccountMeetsClaimTier(ctx, account, publicModel) {
			return false, "account_model_not_owned"
		}
	}
	if req.RequirePrivacySet && !account.IsPrivacySet() {
		return false, "privacy_not_set"
	}
	// composite account_pool：候选池 immutable，粘性/previous_response_id/抢槽后
	// 复检都必须重新校验池成员资格，防止池外账号经复检路径混入（池塌缩）。
	if openAICompositePoolActive(ctx) && !openAICompositePoolAllowsAccount(ctx, account) {
		return false, "platform_mismatch"
	}
	if s != nil && s.service != nil && s.service.isOpenAIAccountRequestRuntimeBlockedWithContext(ctx, account, req.RequestedModel, req.RequireCompact) {
		return false, "runtime_blocked"
	}
	if s != nil && s.service != nil && s.service.isOpenAIProxyStreamQuarantined(ctx, account) {
		return false, "proxy_stream_quarantined"
	}
	// Quota auto-pause must be evaluated during the initial filter too. Without it the
	// TopK candidate pool can be filled with paused accounts and the later fresh/DB
	// rechecks won't reach healthy accounts that fell outside TopK — manifesting as
	// "no available accounts" even though healthy ones exist.
	if paused, decision := shouldAutoPauseOpenAIAccountByQuota(ctx, account); paused {
		if decision.reason != "" {
			return false, decision.reason
		}
		reason := "quota_auto_pause"
		if decision.window != "" {
			reason += "_" + decision.window
		}
		return false, reason
	}
	// 母账号健康联动：影子账号的凭据来自母账号，母账号不可调度时影子也不应被选中。
	// Parent-health gate: shadow borrows the parent's credentials; an unschedulable
	// parent must block the shadow across all scheduler paths.
	if !parentHealthyForShadow(account, func(id int64) *Account {
		return s.lookupShadowParentAccount(ctx, id)
	}) {
		return false, "shadow_parent_unhealthy"
	}
	if req.RequestedModel != "" && !openAISchedulingModelSupported(ctx, account, req.RequestedModel, req.RequireCompact) {
		return false, "model_not_supported"
	}
	if req.GroupID != nil && s != nil && s.service != nil &&
		s.service.needsUpstreamChannelRestrictionCheck(ctx, req.GroupID) &&
		s.service.isUpstreamModelRestrictedByChannel(ctx, *req.GroupID, account, req.RequestedModel, req.RequireCompact) {
		return false, "channel_upstream_restricted"
	}
	if !accountSupportsOpenAICapabilities(account, req.RequiredCapability, req.RequiredImageCapability) {
		return false, "capability_mismatch"
	}
	if reason := s.service.openAIImageCandidateFailure(ctx, account, req); reason != "" {
		return false, reason
	}
	var schedSvc *OpenAIGatewayService
	var schedChannelSvc *ChannelService
	if s != nil && s.service != nil {
		schedSvc = s.service
		schedChannelSvc = s.service.channelService
	}
	if req.RequiredCapability == OpenAIEndpointCapabilityCodexVideoRead {
		if reason := openAIVideoReadAccountBridgeVetoReason(ctx, schedSvc, req.GroupID, account); reason != "" {
			return false, reason
		}
		if isOpenAIVideoReadModelUnsupportedForAccount(ctx, schedChannelSvc, req.GroupID, account, req.RequestedModel) {
			return false, "video_read_spark_unsupported"
		}
	}
	if vetoed, reason := openAIImageSizeVetoReason(ctx, account); vetoed {
		return false, reason
	}
	// 分组利润控制：不合格账号在候选过滤与抢槽后终检阶段即被排除，
	// 排序/评分/粘性/熔断只在合格账号之间工作；named reason 进入 filter stats。
	if vetoed, reason := openAIProfitControlVetoReason(ctx, account); vetoed {
		return false, reason
	}
	return true, ""
}

func upstreamImagePricingExplicitlyUnsupported(pricing *UpstreamKeyImagePricing) bool {
	if pricing == nil || pricing.Supported {
		return false
	}
	switch pricing.Status {
	case UpstreamKeyImagePricingStatusDisabled,
		UpstreamKeyImagePricingStatusAvailable,
		UpstreamKeyImagePricingStatusPartial:
		return true
	default:
		// Missing/unavailable pricing is unknown capability and remains a final
		// fallback. It must not be treated as either free or explicitly disabled.
		return false
	}
}

func (s *defaultOpenAIAccountScheduler) ReportResult(accountID int64, success bool, firstTokenMs *int) {
	if s == nil || s.stats == nil {
		return
	}
	s.stats.report(accountID, success, firstTokenMs)
}

func (s *defaultOpenAIAccountScheduler) ReportSwitch() {
	if s == nil {
		return
	}
	s.metrics.recordSwitch()
}

func (s *defaultOpenAIAccountScheduler) SnapshotMetrics() OpenAIAccountSchedulerMetricsSnapshot {
	if s == nil {
		return OpenAIAccountSchedulerMetricsSnapshot{}
	}

	selectTotal := s.metrics.selectTotal.Load()
	prevHit := s.metrics.stickyPreviousHitTotal.Load()
	sessionHit := s.metrics.stickySessionHitTotal.Load()
	stickyHit := s.metrics.stickyHitTotal.Load()
	switchTotal := s.metrics.accountSwitchTotal.Load()
	latencyTotal := s.metrics.latencyMsTotal.Load()
	loadSkewTotal := s.metrics.loadSkewMilliTotal.Load()

	snapshot := OpenAIAccountSchedulerMetricsSnapshot{
		SelectTotal:              selectTotal,
		StickyPreviousHitTotal:   prevHit,
		StickySessionHitTotal:    sessionHit,
		LoadBalanceSelectTotal:   s.metrics.loadBalanceSelectTotal.Load(),
		AccountSwitchTotal:       switchTotal,
		SchedulerLatencyMsTotal:  latencyTotal,
		RuntimeStatsAccountCount: s.stats.size(),
	}
	if selectTotal > 0 {
		snapshot.SchedulerLatencyMsAvg = float64(latencyTotal) / float64(selectTotal)
		snapshot.StickyHitRatio = float64(stickyHit) / float64(selectTotal)
		snapshot.AccountSwitchRate = float64(switchTotal) / float64(selectTotal)
		snapshot.LoadSkewAvg = float64(loadSkewTotal) / 1000 / float64(selectTotal)
	}
	return snapshot
}

func (s *OpenAIGatewayService) openAIAdvancedSchedulerSettingRepo() SettingRepository {
	if s == nil || s.rateLimitService == nil || s.rateLimitService.settingService == nil {
		return nil
	}
	return s.rateLimitService.settingService.settingRepo
}

func (s *OpenAIGatewayService) openAIAdvancedSchedulerRuntimeSettings(ctx context.Context) openAIAdvancedSchedulerRuntimeSettings {
	if cached, ok := openAIAdvancedSchedulerSettingCache.Load().(*cachedOpenAIAdvancedSchedulerSetting); ok && cached != nil {
		if time.Now().UnixNano() < cached.expiresAt {
			return openAIAdvancedSchedulerRuntimeSettings{
				lowUpstreamRatePriorityEnabled: cached.lowUpstreamRatePriorityEnabled,
				oauthRateExplicit:              cached.oauthRateExplicit,
				oauthSchedulingRateMultiplier:  cached.oauthSchedulingRateMultiplier,
				enabled:                        cached.enabled,
				stickyWeightedEnabled:          cached.stickyWeightedEnabled,
				subscriptionPriorityEnabled:    cached.subscriptionPriorityEnabled,
				lbTopKOverride:                 cached.lbTopKOverride,
				weightOverrides:                cloneOpenAIAdvancedSchedulerWeightOverrides(cached.weightOverrides),
			}
		}
	}

	result, _, _ := openAIAdvancedSchedulerSettingSF.Do(openAIAdvancedSchedulerSettingKey, func() (any, error) {
		before := openAIAdvancedSchedulerSettingCache.Load()
		if cached, ok := before.(*cachedOpenAIAdvancedSchedulerSetting); ok && cached != nil {
			if time.Now().UnixNano() < cached.expiresAt {
				return openAIAdvancedSchedulerRuntimeSettings{
					lowUpstreamRatePriorityEnabled: cached.lowUpstreamRatePriorityEnabled,
					oauthRateExplicit:              cached.oauthRateExplicit,
					oauthSchedulingRateMultiplier:  cached.oauthSchedulingRateMultiplier,
					enabled:                        cached.enabled,
					stickyWeightedEnabled:          cached.stickyWeightedEnabled,
					subscriptionPriorityEnabled:    cached.subscriptionPriorityEnabled,
					lbTopKOverride:                 cached.lbTopKOverride,
					weightOverrides:                cloneOpenAIAdvancedSchedulerWeightOverrides(cached.weightOverrides),
				}, nil
			}
		}

		lowUpstreamRatePriorityEnabled := false
		oauthRateExplicit := false
		oauthSchedulingRateMultiplier := parseOpenAIOAuthSchedulingRateMultiplier(nil)
		enabled := false
		stickyWeightedEnabled := false
		subscriptionPriorityEnabled := false
		lbTopKOverride := 0
		weightOverrides := map[string]float64{}
		if repo := s.openAIAdvancedSchedulerSettingRepo(); repo != nil {
			dbCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), openAIAdvancedSchedulerSettingDBTimeout)
			defer cancel()

			if values, err := repo.GetMultiple(dbCtx, openAIAdvancedSchedulerRuntimeSettingKeys()); err == nil {
				lowUpstreamRatePriorityEnabled = strings.EqualFold(strings.TrimSpace(values[SettingKeyOpenAILowUpstreamRatePriorityEnabled]), "true")
				oauthSchedulingRateMultiplier = parseOpenAIOAuthSchedulingRateMultiplier(values)
				_, oauthRateExplicit = values[SettingKeyOpenAIOAuthSchedulingRateMultiplier]
				enabled = strings.EqualFold(strings.TrimSpace(values[openAIAdvancedSchedulerSettingKey]), "true")
				stickyWeightedEnabled = strings.EqualFold(strings.TrimSpace(values[SettingKeyOpenAIAdvancedSchedulerStickyWeightedEnabled]), "true")
				subscriptionPriorityEnabled = strings.EqualFold(strings.TrimSpace(values[SettingKeyOpenAIAdvancedSchedulerSubscriptionPriorityEnabled]), "true")
				lbTopKOverride = parsePositiveIntOverride(values[SettingKeyOpenAIAdvancedSchedulerLBTopK])
				weightOverrides = parseOpenAIAdvancedSchedulerWeightOverrides(values)
			} else {
				// 批量读取失败时逐键降级，覆盖全部键（含 TopK/权重），避免只加载布尔开关
				// 而静默丢弃管理员配置的覆盖值；降级状态会被缓存一个 TTL，必须留痕。
				slog.Warn("openai_advanced_scheduler_settings_batch_load_failed", "error", err)
				fallbackValues := make(map[string]string)
				for _, key := range openAIAdvancedSchedulerRuntimeSettingKeys() {
					if value, valueErr := repo.GetValue(dbCtx, key); valueErr == nil {
						fallbackValues[key] = value
					}
				}
				lowUpstreamRatePriorityEnabled = strings.EqualFold(strings.TrimSpace(fallbackValues[SettingKeyOpenAILowUpstreamRatePriorityEnabled]), "true")
				oauthSchedulingRateMultiplier = parseOpenAIOAuthSchedulingRateMultiplier(fallbackValues)
				_, oauthRateExplicit = fallbackValues[SettingKeyOpenAIOAuthSchedulingRateMultiplier]
				enabled = strings.EqualFold(strings.TrimSpace(fallbackValues[openAIAdvancedSchedulerSettingKey]), "true")
				stickyWeightedEnabled = strings.EqualFold(strings.TrimSpace(fallbackValues[SettingKeyOpenAIAdvancedSchedulerStickyWeightedEnabled]), "true")
				subscriptionPriorityEnabled = strings.EqualFold(strings.TrimSpace(fallbackValues[SettingKeyOpenAIAdvancedSchedulerSubscriptionPriorityEnabled]), "true")
				lbTopKOverride = parsePositiveIntOverride(fallbackValues[SettingKeyOpenAIAdvancedSchedulerLBTopK])
				weightOverrides = parseOpenAIAdvancedSchedulerWeightOverrides(fallbackValues)
			}
		}

		// A concurrent admin save takes precedence over an older in-flight read.
		openAIAdvancedSchedulerSettingCache.CompareAndSwap(before, &cachedOpenAIAdvancedSchedulerSetting{
			oauthRateExplicit:              oauthRateExplicit,
			lowUpstreamRatePriorityEnabled: lowUpstreamRatePriorityEnabled,
			oauthSchedulingRateMultiplier:  oauthSchedulingRateMultiplier,
			enabled:                        enabled,
			stickyWeightedEnabled:          stickyWeightedEnabled,
			subscriptionPriorityEnabled:    subscriptionPriorityEnabled,
			lbTopKOverride:                 lbTopKOverride,
			weightOverrides:                cloneOpenAIAdvancedSchedulerWeightOverrides(weightOverrides),
			expiresAt:                      time.Now().Add(openAIAdvancedSchedulerSettingCacheTTL).UnixNano(),
		})
		return openAIAdvancedSchedulerRuntimeSettings{
			oauthRateExplicit:              oauthRateExplicit,
			lowUpstreamRatePriorityEnabled: lowUpstreamRatePriorityEnabled,
			oauthSchedulingRateMultiplier:  oauthSchedulingRateMultiplier,
			enabled:                        enabled,
			stickyWeightedEnabled:          stickyWeightedEnabled,
			subscriptionPriorityEnabled:    subscriptionPriorityEnabled,
			lbTopKOverride:                 lbTopKOverride,
			weightOverrides:                weightOverrides,
		}, nil
	})

	settings, _ := result.(openAIAdvancedSchedulerRuntimeSettings)
	return settings
}

func (s *OpenAIGatewayService) isOpenAIAdvancedSchedulerEnabled(ctx context.Context) bool {
	return s.openAIAdvancedSchedulerRuntimeSettings(ctx).enabled
}

func (s *OpenAIGatewayService) isOpenAILowUpstreamRatePriorityEnabled(ctx context.Context) bool {
	settings := s.openAIAdvancedSchedulerRuntimeSettings(ctx)
	return !settings.enabled && settings.lowUpstreamRatePriorityEnabled
}

func (s *OpenAIGatewayService) openAIOAuthSchedulingRateMultiplier(ctx context.Context) *float64 {
	return s.openAIAdvancedSchedulerRuntimeSettings(ctx).oauthSchedulingRateMultiplier
}

func (s *OpenAIGatewayService) isOpenAIAdvancedSchedulerStickyWeightedEnabled(ctx context.Context) bool {
	settings := s.openAIAdvancedSchedulerRuntimeSettings(ctx)
	return settings.enabled && settings.stickyWeightedEnabled
}

func (s *OpenAIGatewayService) isOpenAIAdvancedSchedulerSubscriptionPriorityEnabled(ctx context.Context) bool {
	settings := s.openAIAdvancedSchedulerRuntimeSettings(ctx)
	return settings.enabled && settings.subscriptionPriorityEnabled
}

func openAIAdvancedSchedulerRuntimeSettingKeys() []string {
	keys := []string{
		SettingKeyOpenAILowUpstreamRatePriorityEnabled,
		SettingKeyOpenAIOAuthSchedulingRateMultiplier,
		openAIAdvancedSchedulerSettingKey,
		SettingKeyOpenAIAdvancedSchedulerStickyWeightedEnabled,
		SettingKeyOpenAIAdvancedSchedulerSubscriptionPriorityEnabled,
		SettingKeyOpenAIAdvancedSchedulerLBTopK,
	}
	for _, spec := range openAIAdvancedSchedulerWeightOverrideSpecs() {
		keys = append(keys, spec.key)
	}
	return keys
}

type openAIAdvancedSchedulerWeightOverrideSpec struct {
	key  string
	name string
}

func openAIAdvancedSchedulerWeightOverrideSpecs() []openAIAdvancedSchedulerWeightOverrideSpec {
	return []openAIAdvancedSchedulerWeightOverrideSpec{
		{key: SettingKeyOpenAIAdvancedSchedulerWeightPriority, name: "priority"},
		{key: SettingKeyOpenAIAdvancedSchedulerWeightLoad, name: "load"},
		{key: SettingKeyOpenAIAdvancedSchedulerWeightQueue, name: "queue"},
		{key: SettingKeyOpenAIAdvancedSchedulerWeightErrorRate, name: "error_rate"},
		{key: SettingKeyOpenAIAdvancedSchedulerWeightTTFT, name: "ttft"},
		{key: SettingKeyOpenAIAdvancedSchedulerWeightReset, name: "reset"},
		{key: SettingKeyOpenAIAdvancedSchedulerWeightQuotaHeadroom, name: "quota_headroom"},
		{key: SettingKeyOpenAIAdvancedSchedulerWeightUpstreamCost, name: "upstream_cost"},
		{key: SettingKeyOpenAIAdvancedSchedulerWeightPreviousResponse, name: "previous_response"},
		{key: SettingKeyOpenAIAdvancedSchedulerWeightSessionSticky, name: "session_sticky"},
	}
}

func parsePositiveIntOverride(raw string) int {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return 0
	}
	value, err := strconv.Atoi(raw)
	if err != nil || value <= 0 {
		return 0
	}
	return value
}

func parseOpenAIAdvancedSchedulerWeightOverrides(values map[string]string) map[string]float64 {
	overrides := map[string]float64{}
	for _, spec := range openAIAdvancedSchedulerWeightOverrideSpecs() {
		raw := strings.TrimSpace(values[spec.key])
		if raw == "" {
			continue
		}
		value, err := strconv.ParseFloat(raw, 64)
		if err != nil || value < 0 || math.IsNaN(value) || math.IsInf(value, 0) {
			continue
		}
		overrides[spec.name] = value
	}
	return overrides
}

func cloneOpenAIAdvancedSchedulerWeightOverrides(in map[string]float64) map[string]float64 {
	if len(in) == 0 {
		return nil
	}
	out := make(map[string]float64, len(in))
	for key, value := range in {
		out[key] = value
	}
	return out
}

func (s *OpenAIGatewayService) getOpenAIAccountScheduler(ctx context.Context) OpenAIAccountScheduler {
	if s == nil {
		return nil
	}
	if !s.isOpenAIAdvancedSchedulerEnabled(ctx) {
		return nil
	}
	s.openaiSchedulerOnce.Do(func() {
		if s.openaiAccountStats == nil {
			s.openaiAccountStats = newOpenAIAccountRuntimeStats()
		}
		if s.openaiScheduler == nil {
			s.openaiScheduler = newDefaultOpenAIAccountScheduler(s, s.openaiAccountStats)
		}
	})
	return s.openaiScheduler
}

func resetOpenAIAdvancedSchedulerSettingCacheForTest() {
	openAIAdvancedSchedulerSettingCache = atomic.Value{}
	openAIAdvancedSchedulerSettingSF = singleflight.Group{}
}

func (s *OpenAIGatewayService) SelectAccountWithScheduler(
	ctx context.Context,
	groupID *int64,
	previousResponseID string,
	sessionHash string,
	requestedModel string,
	excludedIDs map[int64]struct{},
	requiredTransport OpenAIUpstreamTransport,
	requireCompact bool,
) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
	return s.selectAccountWithScheduler(ctx, groupID, previousResponseID, sessionHash, requestedModel, excludedIDs, requiredTransport, "", "", requireCompact, PlatformOpenAI, false, true)
}

// SelectAccountWithSchedulerForCapability 按能力要求调度账号。
// previousResponseCanMove 表示首包 input 可自行重建工具续链，previous_response_id 允许跨账号迁移
// （粘性加权模式下改为加权偏好而非硬粘连）。
func (s *OpenAIGatewayService) SelectAccountWithSchedulerForCapability(
	ctx context.Context,
	groupID *int64,
	previousResponseID string,
	sessionHash string,
	requestedModel string,
	excludedIDs map[int64]struct{},
	requiredTransport OpenAIUpstreamTransport,
	requiredCapability OpenAIEndpointCapability,
	requireCompact bool,
	previousResponseCanMove bool,
	useUpstreamTokenCost bool,
	platformOverride ...string,
) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
	platform := PlatformOpenAI
	if len(platformOverride) > 0 {
		platform = platformOverride[0]
	}
	return s.selectAccountWithScheduler(ctx, groupID, previousResponseID, sessionHash, requestedModel, excludedIDs, requiredTransport, requiredCapability, "", requireCompact, platform, previousResponseCanMove, useUpstreamTokenCost)
}

func (s *OpenAIGatewayService) SelectAccountWithSchedulerForImages(
	ctx context.Context,
	groupID *int64,
	sessionHash string,
	requestedModel string,
	excludedIDs map[int64]struct{},
	requiredCapability OpenAIImagesCapability,
	imageSizeTier string,
	imageCostRoutingMode string,
	imageCostTolerancePercent float64,
	imageCostStaleAfterSeconds int,
) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
	selection, decision, err := s.selectAccountWithSchedulerWithImageCost(ctx, groupID, "", sessionHash, requestedModel, excludedIDs, OpenAIUpstreamTransportHTTPSSE, "", requiredCapability, false, PlatformOpenAI, false, false, imageSizeTier, imageCostRoutingMode, imageCostTolerancePercent, imageCostStaleAfterSeconds)
	if err == nil && selection != nil && selection.Account != nil {
		return selection, decision, nil
	}
	// 如果要求 native 能力（如指定了模型）但没有可用的 APIKey 账号，回退到 basic（OAuth 账号）
	if requiredCapability == OpenAIImagesCapabilityNative {
		return s.selectAccountWithSchedulerWithImageCost(ctx, groupID, "", sessionHash, requestedModel, excludedIDs, OpenAIUpstreamTransportHTTPSSE, "", OpenAIImagesCapabilityBasic, false, PlatformOpenAI, false, false, imageSizeTier, imageCostRoutingMode, imageCostTolerancePercent, imageCostStaleAfterSeconds)
	}
	return selection, decision, err
}

// selectAccountWithSchedulerOnce wraps selectAccountWithSchedulerCore with a
// fail-open second pass for the proxy stream circuit (#5056): when the only
// reason no account is available is that every candidate sits behind a
// quarantined proxy, the quarantine must degrade to a preference instead of
// zeroing out capacity. The retry re-runs the exact same selection with the
// quarantine checks bypassed, so healthy proxies always win the first pass
// and quarantined ones only serve when nothing else can.
func (s *OpenAIGatewayService) selectAccountWithSchedulerOnce(
	ctx context.Context,
	groupID *int64,
	previousResponseID string,
	sessionHash string,
	requestedModel string,
	excludedIDs map[int64]struct{},
	previousResponseExcludedIDs map[int64]struct{},
	separatePreviousExclusions bool,
	requiredTransport OpenAIUpstreamTransport,
	requiredCapability OpenAIEndpointCapability,
	requiredImageCapability OpenAIImagesCapability,
	requireCompact bool,
	platform string,
	previousResponseCanMove bool,
	useUpstreamTokenCost bool,
) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
	if _, imageRequest := OpenAIImageRequestFromContext(ctx); imageRequest {
		ctx = s.WithOpenAIImageRequestPolicy(ctx, groupID)
	}
	if NormalizeOpenAICompatiblePlatform(platform) == PlatformOpenAI && openAIFixedRetryAccountID(ctx) == 0 && openAIImageRequestNeedsPreference(ctx) {
		knownCtx := context.WithValue(ctx, openAIImageKnownOnlyKey{}, true)
		selection, decision, err := s.selectAccountWithSchedulerImagePass(knownCtx, groupID, previousResponseID, sessionHash, requestedModel, excludedIDs, previousResponseExcludedIDs, separatePreviousExclusions, requiredTransport, requiredCapability, requiredImageCapability, requireCompact, platform, previousResponseCanMove, useUpstreamTokenCost)
		if err == nil && selection != nil && selection.Account != nil {
			return selection, decision, nil
		}
		if err != nil && !errors.Is(err, ErrNoAvailableAccounts) && !errors.Is(err, ErrNoAvailableCompactAccounts) {
			return selection, decision, err
		}
	}
	return s.selectAccountWithSchedulerImagePass(ctx, groupID, previousResponseID, sessionHash, requestedModel, excludedIDs, previousResponseExcludedIDs, separatePreviousExclusions, requiredTransport, requiredCapability, requiredImageCapability, requireCompact, platform, previousResponseCanMove, useUpstreamTokenCost)
}

func (s *OpenAIGatewayService) selectAccountWithSchedulerImagePass(
	ctx context.Context, groupID *int64, previousResponseID, sessionHash, requestedModel string,
	excludedIDs, previousResponseExcludedIDs map[int64]struct{}, separatePreviousExclusions bool,
	requiredTransport OpenAIUpstreamTransport, requiredCapability OpenAIEndpointCapability,
	requiredImageCapability OpenAIImagesCapability, requireCompact bool, platform string,
	previousResponseCanMove, useUpstreamTokenCost bool,
) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
	selection, decision, err := s.selectAccountWithSchedulerBySize(ctx, groupID, previousResponseID, sessionHash, requestedModel, excludedIDs, previousResponseExcludedIDs, separatePreviousExclusions, requiredTransport, requiredCapability, requiredImageCapability, requireCompact, platform, previousResponseCanMove, useUpstreamTokenCost)
	if err == nil || openAIProxyStreamQuarantineBypassed(ctx) {
		return selection, decision, err
	}
	if !errors.Is(err, ErrNoAvailableAccounts) && !errors.Is(err, ErrNoAvailableCompactAccounts) {
		return selection, decision, err
	}
	// The circuit only ever quarantines PlatformOpenAI accounts.
	if NormalizeOpenAICompatiblePlatform(platform) != PlatformOpenAI {
		return selection, decision, err
	}
	blocked := s.getOpenAIProxyStreamCircuit().activeBlockCount(time.Now())
	if blocked == 0 {
		return selection, decision, err
	}
	s.logOpenAIProxyStreamQuarantineFailOpen(requestedModel, blocked)
	return s.selectAccountWithSchedulerBySize(withOpenAIProxyStreamQuarantineBypass(ctx), groupID, previousResponseID, sessionHash, requestedModel, excludedIDs, previousResponseExcludedIDs, separatePreviousExclusions, requiredTransport, requiredCapability, requiredImageCapability, requireCompact, platform, previousResponseCanMove, useUpstreamTokenCost)
}

// selectAccountWithSchedulerBySize runs the image-policy pass once per
// image size pass recorded by WithOpenAIImageSizeRouting, or once when the
// request carries no image size. A spillover pass that acquires a slot hands
// the session binding to bindOpenAIImageSizeSpilloverAccount together with the
// binding read before the first pass.
func (s *OpenAIGatewayService) selectAccountWithSchedulerBySize(
	ctx context.Context,
	groupID *int64,
	previousResponseID string,
	sessionHash string,
	requestedModel string,
	excludedIDs map[int64]struct{},
	previousResponseExcludedIDs map[int64]struct{},
	separatePreviousExclusions bool,
	requiredTransport OpenAIUpstreamTransport,
	requiredCapability OpenAIEndpointCapability,
	requiredImageCapability OpenAIImagesCapability,
	requireCompact bool,
	platform string,
	previousResponseCanMove bool,
	useUpstreamTokenCost bool,
) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
	var initialStickyAccountID int64
	if strings.TrimSpace(sessionHash) != "" && openAIImageSizeRoutingUsesPreference(ctx) {
		if accountID, err := s.getStickySessionAccountID(ctx, groupID, sessionHash); err == nil {
			initialStickyAccountID = accountID
		}
	}
	return selectOpenAIAccountByImageSizePasses(ctx, func(passCtx context.Context) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
		selection, decision, err := s.selectAccountWithSchedulerCore(passCtx, groupID, previousResponseID, sessionHash, requestedModel, excludedIDs, previousResponseExcludedIDs, separatePreviousExclusions, requiredTransport, requiredCapability, requiredImageCapability, requireCompact, platform, previousResponseCanMove, useUpstreamTokenCost)
		if err == nil && selection != nil && selection.Acquired && openAIImageSizeSpilloverPass(passCtx) {
			s.bindOpenAIImageSizeSpilloverAccount(passCtx, groupID, sessionHash, initialStickyAccountID, selection)
		}
		return selection, decision, err
	})
}

type openAIGroupPrivacyRequirementContextKey struct{}

type openAIGroupPrivacyRequirement struct {
	groupID  int64
	required bool
}

func (s *OpenAIGatewayService) withOpenAIGroupPrivacyRequirement(ctx context.Context, groupID *int64) context.Context {
	return context.WithValue(ctx, openAIGroupPrivacyRequirementContextKey{}, openAIGroupPrivacyRequirement{
		groupID:  derefGroupID(groupID),
		required: s.loadOpenAIGroupRequiresPrivacySet(ctx, groupID),
	})
}

func (s *OpenAIGatewayService) openAIGroupRequiresPrivacySet(ctx context.Context, groupID *int64) bool {
	if cached, ok := ctx.Value(openAIGroupPrivacyRequirementContextKey{}).(openAIGroupPrivacyRequirement); ok && cached.groupID == derefGroupID(groupID) {
		return cached.required
	}
	return s.loadOpenAIGroupRequiresPrivacySet(ctx, groupID)
}

func (s *OpenAIGatewayService) loadOpenAIGroupRequiresPrivacySet(ctx context.Context, groupID *int64) bool {
	if s == nil || groupID == nil {
		return false
	}
	// 直连请求的被调度分组即认证分组，复用 auth 快照；composite 等 ID 不一致时回源。
	if ctxGroup, ok := ctx.Value(ctxkey.Group).(*Group); ok && IsGroupContextValid(ctxGroup) && ctxGroup.ID == *groupID {
		return ctxGroup.RequirePrivacySet
	}
	if s.schedulerSnapshot == nil {
		return false
	}
	// GetByID 会聚合账号计数；隐私开关只在分组行上。
	group, err := s.schedulerSnapshot.GetGroupByIDLite(ctx, *groupID)
	if err != nil {
		return true
	}
	return group != nil && group.RequirePrivacySet
}

// applyLegacySelectionDecision 把非高级调度路径的选号结果回填到决策：记录选中账号，
// 命中会话粘性时标记 session_hash 层，否则保持 load_balance。
func applyLegacySelectionDecision(decision *OpenAIAccountScheduleDecision, selection *AccountSelectionResult) {
	if decision == nil || selection == nil || selection.Account == nil {
		return
	}
	decision.SelectedAccountID = selection.Account.ID
	decision.SelectedAccountType = selection.Account.Type
	if selection.stickySessionHit {
		decision.Layer = openAIAccountScheduleLayerSessionSticky
		decision.StickySessionHit = true
	}
}

// selectLegacyAccountByPreviousResponse 在非高级调度路径按 previous_response_id 命中持有该响应的账号，
// 先按请求模型做渠道限制检查，再复用高级调度器 previous_response 层的账号兼容校验
// （分组、隐私、运行期封禁、代理隔离、上游模型渠道限制、传输与能力）；未命中返回 (nil, false, nil)。
func (s *OpenAIGatewayService) selectLegacyAccountByPreviousResponse(
	ctx context.Context,
	groupID *int64,
	previousResponseID string,
	sessionHash string,
	requestedModel string,
	excludedIDs map[int64]struct{},
	requiredTransport OpenAIUpstreamTransport,
	requiredCapability OpenAIEndpointCapability,
	requiredImageCapability OpenAIImagesCapability,
	requireCompact bool,
	platform string,
) (*AccountSelectionResult, bool, error) {
	if strings.TrimSpace(previousResponseID) == "" || platform != PlatformOpenAI {
		return nil, false, nil
	}
	if s.checkChannelPricingRestriction(ctx, groupID, requestedModel) {
		return nil, false, fmt.Errorf("%w supporting model: %s (channel pricing restriction)", ErrNoAvailableAccounts, requestedModel)
	}
	selection, err := s.selectAccountByPreviousResponseIDForCapability(ctx, groupID, previousResponseID, requestedModel, excludedIDs, requiredCapability, requireCompact)
	if err != nil {
		return nil, false, err
	}
	if selection == nil || selection.Account == nil {
		return nil, false, nil
	}
	account := selection.Account
	if openAICapacityTargetKeyExcluded(openAICapacityExcludedTargets(ctx), account) {
		if selection.ReleaseFunc != nil {
			selection.ReleaseFunc()
		}
		return nil, false, nil
	}
	scheduler := &defaultOpenAIAccountScheduler{service: s, stats: newOpenAIAccountRuntimeStats()}
	compatible, _ := scheduler.isAccountRequestCompatibleReason(withOpenAIImageSizeStickyAccount(ctx, account.ID), account, OpenAIAccountScheduleRequest{
		GroupID:                    groupID,
		Platform:                   platform,
		RequestedModel:             requestedModel,
		RequiredTransport:          requiredTransport,
		RequiredCapability:         requiredCapability,
		RequiredImageCapability:    requiredImageCapability,
		RequireCompact:             requireCompact,
		ExcludedIDs:                excludedIDs,
		ExcludedConcurrencyTargets: openAICapacityExcludedTargets(ctx),
		RequirePrivacySet:          s.openAIGroupRequiresPrivacySet(ctx, groupID),
	})
	if !s.openAIAccountMatchesSchedulingGroup(account, groupID) || !compatible || !scheduler.isAccountTransportCompatible(account, requiredTransport) {
		if selection.ReleaseFunc != nil {
			selection.ReleaseFunc()
		}
		return nil, false, nil
	}
	if sessionHash != "" {
		_ = s.bindOpenAIStickySessionDuringSelection(ctx, groupID, sessionHash, account.ID)
	}
	return selection, true, nil
}

func (s *OpenAIGatewayService) selectAccountWithSchedulerCore(
	ctx context.Context,
	groupID *int64,
	previousResponseID string,
	sessionHash string,
	requestedModel string,
	excludedIDs map[int64]struct{},
	previousResponseExcludedIDs map[int64]struct{},
	separatePreviousExclusions bool,
	requiredTransport OpenAIUpstreamTransport,
	requiredCapability OpenAIEndpointCapability,
	requiredImageCapability OpenAIImagesCapability,
	requireCompact bool,
	platform string,
	previousResponseCanMove bool,
	useUpstreamTokenCost bool,
) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
	pick := func(inner context.Context, exclusions map[int64]struct{}) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
		return s.selectAccountWithSchedulerBase(inner, groupID, previousResponseID, sessionHash, requestedModel, exclusions, previousResponseExcludedIDs, separatePreviousExclusions, requiredTransport, requiredCapability, requiredImageCapability, requireCompact, platform, previousResponseCanMove, useUpstreamTokenCost)
	}
	r := adaptiveFrom(ctx)
	if r == nil || requiredImageCapability != "" || (previousResponseID != "" && !previousResponseCanMove) || preserveOpenAIGuardianParentBinding(ctx, sessionHash) || s.resolveOpenAIGuardianParentAccountID(ctx, groupID) > 0 {
		return pick(ctx, excludedIDs)
	}
	return adaptiveSelect(ctx, r, groupID, requestedModel, excludedIDs, s.isOpenAIAdvancedSchedulerSubscriptionPriorityEnabled(ctx), pick, func() []Account {
		accounts, _ := s.listSchedulableAccounts(ctx, groupID, platform)
		return accounts
	}, nil)
}

func (s *OpenAIGatewayService) selectAccountWithSchedulerBase(
	ctx context.Context,
	groupID *int64,
	previousResponseID string,
	sessionHash string,
	requestedModel string,
	excludedIDs map[int64]struct{},
	previousResponseExcludedIDs map[int64]struct{},
	separatePreviousExclusions bool,
	requiredTransport OpenAIUpstreamTransport,
	requiredCapability OpenAIEndpointCapability,
	requiredImageCapability OpenAIImagesCapability,
	requireCompact bool,
	platform string,
	previousResponseCanMove bool,
	useUpstreamTokenCost bool,
) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
	ctx = s.withOpenAIQuotaAutoPauseContext(ctx)
	ctx = s.withOpenAISchedulingAdmission(ctx, requestedModel, requireCompact)
	ctx = s.withOpenAIGroupPrivacyRequirement(ctx, groupID)
	ctx = s.withOpenAIVideoSchedulingChannelContext(ctx, groupID)
	platform = NormalizeOpenAICompatiblePlatform(platform)
	decision := OpenAIAccountScheduleDecision{}
	imageSizeTier, imageCostMode, imageCostTolerance, imageCostStale := imageCostRoutingFromContext(ctx)
	if fixedID := openAIFixedRetryAccountID(ctx); fixedID > 0 {
		return s.selectFixedOpenAIRetryAccount(ctx, OpenAIAccountScheduleRequest{
			GroupID: groupID, Platform: platform, SessionHash: sessionHash,
			RequestedModel: requestedModel, RequiredTransport: requiredTransport,
			RequiredCapability: requiredCapability, RequiredImageCapability: requiredImageCapability,
			RequireCompact: requireCompact, ExcludedIDs: excludedIDs,
			RequirePrivacySet:          s.openAIGroupRequiresPrivacySet(ctx, groupID),
			ExcludedConcurrencyTargets: openAICapacityExcludedTargets(ctx),
		}, fixedID)
	}
	imageCostRouting := requiredImageCapability != "" && imageCostMode != "" && imageCostMode != "off"
	preserveGuardianParentBinding := preserveOpenAIGuardianParentBinding(ctx, sessionHash)
	preserveStickyBinding := preserveGuardianParentBinding || openAIImageSizeSpilloverPass(ctx)
	guardianParentAccountID := int64(0)
	if strings.TrimSpace(previousResponseID) == "" {
		guardianParentAccountID = s.resolveOpenAIGuardianParentAccountID(ctx, groupID)
	}
	scheduler := s.getOpenAIAccountScheduler(ctx)
	if scheduler == nil && imageCostRouting {
		// A group can opt into image-cost routing independently of the global
		// advanced scheduler switch. Reuse the same scheduler implementation so
		// price layers still retain health, load, queue and shared-slot checks.
		s.openaiSchedulerOnce.Do(func() {
			if s.openaiAccountStats == nil {
				s.openaiAccountStats = newOpenAIAccountRuntimeStats()
			}
			if s.openaiScheduler == nil {
				s.openaiScheduler = newDefaultOpenAIAccountScheduler(s, s.openaiAccountStats)
			}
		})
		scheduler = s.openaiScheduler
	}
	if scheduler == nil {
		decision.Layer = openAIAccountScheduleLayerLoadBalance
		if selection, hit, err := s.selectLegacyAccountByPreviousResponse(ctx, groupID, previousResponseID, sessionHash, requestedModel, excludedIDs, requiredTransport, requiredCapability, requiredImageCapability, requireCompact, platform); err != nil {
			return nil, decision, err
		} else if hit {
			decision.Layer = openAIAccountScheduleLayerPreviousResponse
			decision.StickyPreviousHit = true
			decision.SelectedAccountID = selection.Account.ID
			decision.SelectedAccountType = selection.Account.Type
			return selection, decision, nil
		}
		if guardianParentAccountID > 0 {
			if s.checkChannelPricingRestriction(ctx, groupID, requestedModel) {
				return nil, decision, fmt.Errorf("%w supporting model: %s (channel pricing restriction)", ErrNoAvailableAccounts, requestedModel)
			}
			fallbackScheduler := &defaultOpenAIAccountScheduler{service: s, stats: newOpenAIAccountRuntimeStats()}
			selection, _, err := fallbackScheduler.selectBySessionHash(ctx, OpenAIAccountScheduleRequest{
				GroupID:                    groupID,
				Platform:                   platform,
				SessionHash:                sessionHash,
				StickyAccountID:            guardianParentAccountID,
				PreserveStickyBinding:      true,
				RequestedModel:             requestedModel,
				RequiredTransport:          requiredTransport,
				RequiredCapability:         requiredCapability,
				RequiredImageCapability:    requiredImageCapability,
				RequireCompact:             requireCompact,
				ExcludedIDs:                excludedIDs,
				ExcludedConcurrencyTargets: openAICapacityExcludedTargets(ctx),
				RequirePrivacySet:          s.openAIGroupRequiresPrivacySet(ctx, groupID),
			})
			if err != nil {
				return nil, decision, err
			}
			if selection != nil && selection.Account != nil {
				decision.Layer = openAIAccountScheduleLayerGuardianParent
				decision.StickySessionHit = true
				decision.SelectedAccountID = selection.Account.ID
				decision.SelectedAccountType = selection.Account.Type
				return selection, decision, nil
			}
		}
		legacySessionHash := sessionHash
		if preserveStickyBinding {
			legacySessionHash = ""
		}
		effectiveExcludedIDs := cloneExcludedAccountIDs(excludedIDs)
		for {
			selection, err := s.selectAccountWithLoadAwareness(ctx, groupID, platform, legacySessionHash, requestedModel, effectiveExcludedIDs, requireCompact, requiredCapability, requiredImageCapability, useUpstreamTokenCost, requiredTransport)
			if err != nil {
				return nil, decision, err
			}
			if selection == nil || selection.Account == nil {
				return selection, decision, nil
			}
			if s.isOpenAIAccountTransportCompatible(selection.Account, requiredTransport) &&
				accountSupportsOpenAICapabilities(selection.Account, requiredCapability, requiredImageCapability) &&
				s.openAIImageCandidateFailure(ctx, selection.Account, OpenAIAccountScheduleRequest{GroupID: groupID, RequestedModel: requestedModel, RequiredImageCapability: requiredImageCapability}) == "" {
				applyLegacySelectionDecision(&decision, selection)
				return selection, decision, nil
			}
			if selection.ReleaseFunc != nil {
				selection.ReleaseFunc()
			}
			if effectiveExcludedIDs == nil {
				effectiveExcludedIDs = make(map[int64]struct{})
			}
			if _, exists := effectiveExcludedIDs[selection.Account.ID]; exists {
				return nil, decision, ErrNoAvailableAccounts
			}
			effectiveExcludedIDs[selection.Account.ID] = struct{}{}
		}
	}

	if s.checkChannelPricingRestriction(ctx, groupID, requestedModel) {
		slog.Warn("channel pricing restriction blocked request",
			"group_id", derefGroupID(groupID),
			"model", requestedModel)
		return nil, decision, fmt.Errorf("%w supporting model: %s (channel pricing restriction)", ErrNoAvailableAccounts, requestedModel)
	}

	var stickyAccountID int64
	var stickyAffinity bool
	if sessionHash != "" && s.cache != nil {
		if owner := openAIStickySessionOwner(ctx, excludedIDs); owner > 0 {
			stickyAccountID, stickyAffinity = owner, true
		} else if accountID, err := s.getStickySessionAccountID(ctx, groupID, sessionHash); err == nil && accountID > 0 {
			stickyAccountID = accountID
		}
	}
	adaptiveSticky(ctx, stickyAccountID)
	// Only a bound, non-excluded owner gets a direct try in selectBySessionHash.
	stickyWeighted := s.isOpenAIAdvancedSchedulerStickyWeightedEnabled(ctx) && !stickyAffinity
	subscriptionPriority := s.isOpenAIAdvancedSchedulerSubscriptionPriorityEnabled(ctx)
	stickyPreviousAccountID := int64(0)
	if stickyWeighted && previousResponseCanMove && strings.TrimSpace(previousResponseID) != "" && platform == PlatformOpenAI {
		stickyPreviousAccountID = s.ResolveAccountIDByPreviousResponseIDForScheduler(ctx, groupID, previousResponseID, requestedModel, excludedIDs, requiredCapability, requireCompact)
	}

	return scheduler.Select(ctx, OpenAIAccountScheduleRequest{
		GroupID:                     groupID,
		Platform:                    platform,
		SessionHash:                 sessionHash,
		StickyAccountID:             stickyAccountID,
		GuardianParentAccountID:     guardianParentAccountID,
		StickyPreviousAccountID:     stickyPreviousAccountID,
		StickyWeighted:              stickyWeighted,
		SubscriptionPriority:        subscriptionPriority,
		PreserveStickyBinding:       cacheGuardTentativeSelection(ctx) || openAITTFTGuardExcludedAccount(ctx, stickyAccountID) || preserveStickyBinding,
		DisableStickyEscape:         cacheGuardKeepSession(ctx) || stickyAffinity,
		RequirePrivacySet:           s.openAIGroupRequiresPrivacySet(ctx, groupID),
		PreviousResponseID:          previousResponseID,
		PreviousResponseCanMove:     previousResponseCanMove,
		UseUpstreamTokenCost:        useUpstreamTokenCost,
		RequestedModel:              requestedModel,
		RequiredTransport:           requiredTransport,
		RequiredCapability:          requiredCapability,
		RequiredImageCapability:     requiredImageCapability,
		ImageSizeTier:               imageSizeTier,
		ImageCostRoutingMode:        imageCostMode,
		ImageCostTolerancePercent:   imageCostTolerance,
		ImageCostStaleAfterSeconds:  imageCostStale,
		RequireCompact:              requireCompact,
		ExcludedIDs:                 excludedIDs,
		ExcludedConcurrencyTargets:  openAICapacityExcludedTargets(ctx),
		PreviousResponseExcludedIDs: previousResponseExcludedIDs,
		SeparatePreviousExclusions:  separatePreviousExclusions,
	})
}

func accountSupportsOpenAICapabilities(account *Account, requiredCapability OpenAIEndpointCapability, requiredImageCapability OpenAIImagesCapability) bool {
	if account == nil {
		return false
	}
	return account.SupportsOpenAIEndpointCapability(requiredCapability) &&
		account.SupportsOpenAIImageCapability(requiredImageCapability)
}

func cloneExcludedAccountIDs(excludedIDs map[int64]struct{}) map[int64]struct{} {
	if len(excludedIDs) == 0 {
		return nil
	}
	cloned := make(map[int64]struct{}, len(excludedIDs))
	for id := range excludedIDs {
		cloned[id] = struct{}{}
	}
	return cloned
}

func (s *OpenAIGatewayService) isOpenAIAccountTransportCompatible(account *Account, requiredTransport OpenAIUpstreamTransport) bool {
	if requiredTransport == OpenAIUpstreamTransportAny || requiredTransport == OpenAIUpstreamTransportHTTPSSE {
		return true
	}
	if s == nil || account == nil {
		return false
	}
	if requiredTransport == OpenAIUpstreamTransportResponsesWebsocketV2Ingress {
		if account.Platform == PlatformGrok {
			return true
		}
		if s.cfg == nil || !s.cfg.Gateway.OpenAIWS.ModeRouterV2Enabled {
			return s.getOpenAIWSProtocolResolver().Resolve(account).Transport == OpenAIUpstreamTransportResponsesWebsocketV2
		}
		mode := account.ResolveOpenAIResponsesWebSocketV2Mode(s.cfg.Gateway.OpenAIWS.IngressModeDefault)
		switch mode {
		case OpenAIWSIngressModeCtxPool, OpenAIWSIngressModePassthrough, OpenAIWSIngressModeHTTPBridge, OpenAIWSIngressModeShared, OpenAIWSIngressModeDedicated:
			return true
		default:
			return false
		}
	}
	return s.getOpenAIWSProtocolResolver().Resolve(account).Transport == requiredTransport
}

func (s *OpenAIGatewayService) ReportOpenAIAccountScheduleResult(accountRef any, model string, success bool, firstTokenMs *int, observedErr ...error) bool {
	return s.reportOpenAIAccountScheduleResult(nil, accountRef, model, success, firstTokenMs, observedErr...)
}

func (s *OpenAIGatewayService) ReportOpenAIAccountScheduleResultForGroup(groupID *int64, accountRef any, model string, success bool, firstTokenMs *int, observedErr ...error) bool {
	return s.reportOpenAIAccountScheduleResult(groupID, accountRef, model, success, firstTokenMs, observedErr...)
}

func (s *OpenAIGatewayService) reportOpenAIAccountScheduleResult(groupID *int64, accountRef any, model string, success bool, firstTokenMs *int, observedErr ...error) bool {
	return s.reportOpenAIAccountScheduleResultWithObservation(groupID, accountRef, model, success, firstTokenMs, true, observedErr...)
}

// Real gateway attempts already published their timed, deduplicated TTFT fact.
// Keep health and scheduler metrics without adding a second completion-timed sample.
func (s *OpenAIGatewayService) ReportOpenAIAccountScheduleResultForCompletedAttempt(groupID *int64, accountRef any, model string, success bool, firstTokenMs *int, observedErr ...error) bool {
	return s.reportOpenAIAccountScheduleResultWithObservation(groupID, accountRef, model, success, firstTokenMs, false, observedErr...)
}

func (s *OpenAIGatewayService) reportOpenAIAccountScheduleResultWithObservation(groupID *int64, accountRef any, model string, success bool, firstTokenMs *int, observeTTFT bool, observedErr ...error) bool {
	var account *Account
	var accountID int64
	switch value := accountRef.(type) {
	case *Account:
		account = value
		if account != nil {
			accountID = account.ID
		}
	case int64:
		accountID = value
	case int:
		accountID = int64(value)
	}
	if account == nil && accountID <= 0 {
		return false
	}
	if !success && len(observedErr) > 0 {
		var validationErr *apicompat.InputAudioValidationError
		if errors.As(observedErr[0], &validationErr) {
			return false
		}
	}
	healthTripped := false
	if s != nil && s.rateLimitService != nil {
		if success && account != nil {
			s.rateLimitService.ObserveOpenAIAPIKeyHealthSuccess(context.Background(), account)
		} else if account != nil && len(observedErr) > 0 && observedErr[0] != nil {
			healthTripped = s.rateLimitService.ObserveOpenAIAPIKeyHealthFailure(context.Background(), account, observedErr[0])
		}
	}
	if observeTTFT && groupID != nil && *groupID > 0 && ((account != nil && account.Platform == PlatformOpenAI && schedulingProtectionAccountSelected(s.groupProtectionPolicyResolver, account)) || (account == nil && s != nil && schedulingProtectionPlatformSelected(s.groupProtectionPolicyResolver, PlatformOpenAI) && s.isOpenAITTFTGuardEligibleAccount(accountID))) {
		s.reportOpenAITTFTGuard(*groupID, accountID, model, success, firstTokenMs, accountUpstreamKeyID(account))
	}
	if success {
		s.openaiOAuth429RetryStartedAt.Delete(accountID)
		s.clearOpenAIAccountModelTransientState(accountID, normalizeOpenAIAccountModelTransientModel(model))
	}
	scheduler := s.getOpenAIAccountScheduler(context.Background())
	if scheduler == nil {
		return healthTripped
	}
	scheduler.ReportResult(accountID, success, firstTokenMs)
	return healthTripped
}

// ObserveOpenAIAccountHealthFailure records failures that cannot reach the
// scheduler-result path, for example after semantic response bytes were sent.
func (s *OpenAIGatewayService) ObserveOpenAIAccountHealthFailure(ctx context.Context, account *Account, observedErr error) bool {
	if s == nil || s.rateLimitService == nil || account == nil || observedErr == nil {
		return false
	}
	return s.rateLimitService.ObserveOpenAIAPIKeyHealthFailure(ctx, account, observedErr)
}

func (s *OpenAIGatewayService) RecordOpenAIAccountSwitch() {
	scheduler := s.getOpenAIAccountScheduler(context.Background())
	if scheduler == nil {
		return
	}
	scheduler.ReportSwitch()
}

func (s *OpenAIGatewayService) SnapshotOpenAIAccountSchedulerMetrics() OpenAIAccountSchedulerMetricsSnapshot {
	scheduler := s.getOpenAIAccountScheduler(context.Background())
	if scheduler == nil {
		return OpenAIAccountSchedulerMetricsSnapshot{}
	}
	return scheduler.SnapshotMetrics()
}

func (s *OpenAIGatewayService) openAIWSSessionStickyTTL() time.Duration {
	if s != nil {
		return openAIConfiguredSessionStickyTTL(s.cfg)
	}
	return openAIConfiguredSessionStickyTTL(nil)
}

// The original sticky binding and cache-protection affinity share one idle TTL.
func openAIConfiguredSessionStickyTTL(cfg *config.Config) time.Duration {
	if cfg != nil && cfg.Gateway.OpenAIWS.StickySessionTTLSeconds > 0 {
		return time.Duration(cfg.Gateway.OpenAIWS.StickySessionTTLSeconds) * time.Second
	}
	return openaiStickySessionTTL
}

func (s *OpenAIGatewayService) openAIWSLBTopK() int {
	if s != nil && s.cfg != nil && s.cfg.Gateway.OpenAIWS.LBTopK > 0 {
		return s.cfg.Gateway.OpenAIWS.LBTopK
	}
	return 7
}

func (s *OpenAIGatewayService) openAIWSLBTopKForRequest(ctx context.Context) int {
	base := s.openAIWSLBTopK()
	settings := s.openAIAdvancedSchedulerRuntimeSettings(ctx)
	// DB 覆盖值与 stickyWeighted/subscriptionPriority 一样受总开关门控：
	// 关闭高级调度器后所有调用方（含管理页分数快照）都应回到配置/默认行为。
	if !settings.enabled {
		return base
	}
	if settings.lbTopKOverride > 0 {
		return settings.lbTopKOverride
	}
	return base
}

func (s *OpenAIGatewayService) openAIStickyEscapeConfig() openAIStickyEscapeConfig {
	if s != nil && s.cfg != nil {
		cfg := s.cfg.Gateway.OpenAIScheduler
		enabled := cfg.StickyEscapeEnabled
		if !enabled && cfg.StickyEscapeTTFTMs == 0 && cfg.StickyEscapeErrorRate == 0 {
			enabled = true
		}
		ttftMs := float64(cfg.StickyEscapeTTFTMs)
		if ttftMs <= 0 {
			ttftMs = 15000
		}
		errorRate := cfg.StickyEscapeErrorRate
		if errorRate < 0 || errorRate > 1 {
			errorRate = 0.5
		}
		if errorRate == 0 && cfg.StickyEscapeTTFTMs == 0 && cfg.StickyEscapeErrorRate == 0 {
			errorRate = 0.5
		}
		return openAIStickyEscapeConfig{
			enabled:   enabled,
			ttftMs:    ttftMs,
			errorRate: errorRate,
		}
	}
	return openAIStickyEscapeConfig{
		enabled:   true,
		ttftMs:    15000,
		errorRate: 0.5,
	}
}

func (s *OpenAIGatewayService) openAIWSSchedulerWeights() GatewayOpenAIWSSchedulerScoreWeightsView {
	if s != nil && s.cfg != nil {
		return GatewayOpenAIWSSchedulerScoreWeightsView{
			Priority:      s.cfg.Gateway.OpenAIWS.SchedulerScoreWeights.Priority,
			Load:          s.cfg.Gateway.OpenAIWS.SchedulerScoreWeights.Load,
			Queue:         s.cfg.Gateway.OpenAIWS.SchedulerScoreWeights.Queue,
			ErrorRate:     s.cfg.Gateway.OpenAIWS.SchedulerScoreWeights.ErrorRate,
			TTFT:          s.cfg.Gateway.OpenAIWS.SchedulerScoreWeights.TTFT,
			Reset:         s.cfg.Gateway.OpenAIWS.SchedulerScoreWeights.Reset,
			QuotaHeadroom: s.cfg.Gateway.OpenAIWS.SchedulerScoreWeights.QuotaHeadroom,
			UpstreamCost:  s.cfg.Gateway.OpenAIWS.SchedulerScoreWeights.UpstreamCost,
			Previous:      s.cfg.Gateway.OpenAIWS.SchedulerScoreWeights.PreviousResponse,
			SessionSticky: s.cfg.Gateway.OpenAIWS.SchedulerScoreWeights.SessionSticky,
		}
	}
	return GatewayOpenAIWSSchedulerScoreWeightsView{
		Priority:      1.0,
		Load:          1.0,
		Queue:         0.7,
		ErrorRate:     0.8,
		TTFT:          0.5,
		Reset:         0.0,
		QuotaHeadroom: 0.0,
		UpstreamCost:  0.0,
		Previous:      5.0,
		SessionSticky: 3.0,
	}
}

func (s *OpenAIGatewayService) openAIWSSchedulerWeightsForRequest(ctx context.Context) GatewayOpenAIWSSchedulerScoreWeightsView {
	weights := s.openAIWSSchedulerWeights()
	settings := s.openAIAdvancedSchedulerRuntimeSettings(ctx)
	// 同 openAIWSLBTopKForRequest：总开关关闭时不应用 DB 覆盖值。
	if !settings.enabled {
		return weights
	}
	overridden := applyOpenAIAdvancedSchedulerWeightOverrides(weights, settings.weightOverrides)
	if !overridden.configWeights().IsValid() {
		return weights
	}
	return overridden
}

func applyOpenAIAdvancedSchedulerWeightOverrides(
	weights GatewayOpenAIWSSchedulerScoreWeightsView,
	overrides map[string]float64,
) GatewayOpenAIWSSchedulerScoreWeightsView {
	for key, value := range overrides {
		switch key {
		case "priority":
			weights.Priority = value
		case "load":
			weights.Load = value
		case "queue":
			weights.Queue = value
		case "error_rate":
			weights.ErrorRate = value
		case "ttft":
			weights.TTFT = value
		case "reset":
			weights.Reset = value
		case "quota_headroom":
			weights.QuotaHeadroom = value
		case "upstream_cost":
			weights.UpstreamCost = value
		case "previous_response":
			weights.Previous = value
		case "session_sticky":
			weights.SessionSticky = value
		}
	}
	return weights
}

type GatewayOpenAIWSSchedulerScoreWeightsView struct {
	Priority  float64
	Load      float64
	Queue     float64
	ErrorRate float64
	TTFT      float64
	// Reset 倾向「会话窗口最早重置」的账号；0 表示关闭（默认）。
	Reset         float64
	QuotaHeadroom float64
	UpstreamCost  float64
	Previous      float64
	SessionSticky float64
}

func (w GatewayOpenAIWSSchedulerScoreWeightsView) configWeights() config.GatewayOpenAIWSSchedulerScoreWeights {
	return config.GatewayOpenAIWSSchedulerScoreWeights{
		Priority:         w.Priority,
		Load:             w.Load,
		Queue:            w.Queue,
		ErrorRate:        w.ErrorRate,
		TTFT:             w.TTFT,
		Reset:            w.Reset,
		QuotaHeadroom:    w.QuotaHeadroom,
		UpstreamCost:     w.UpstreamCost,
		PreviousResponse: w.Previous,
		SessionSticky:    w.SessionSticky,
	}
}

type OpenAIAccountSchedulerScoreSnapshot struct {
	BaseScore             float64
	StickyScore           float64
	StickyScoreInfinity   bool
	StickyWeightedEnabled bool
	Factors               []OpenAIAccountSchedulerScoreFactor
}

// OpenAIAccountSchedulerScoreFactor explains one contribution to a scheduler
// score. Raw and normalized values are both included because most scheduler
// factors are normalized relative to the current candidate pool.
type OpenAIAccountSchedulerScoreFactor struct {
	RateSource      string  `json:"rate_source,omitempty"`
	PreferredExempt bool    `json:"preferred_exempt,omitempty"`
	Name            string  `json:"name"`
	Raw             float64 `json:"raw"`
	Normalized      float64 `json:"normalized"`
	Weight          float64 `json:"weight"`
	Contribution    float64 `json:"contribution"`
	Available       bool    `json:"available"`
	Stale           bool    `json:"stale"`
	Reason          string  `json:"reason,omitempty"`
}

func (s *RateLimitService) BuildOpenAIAccountSchedulerScoreSnapshot(
	ctx context.Context, accounts []*Account, loadMap map[int64]*AccountLoadInfo,
) map[int64]OpenAIAccountSchedulerScoreSnapshot {
	return s.BuildOpenAIAccountSchedulerGroupScoreSnapshot(ctx, accounts, loadMap, nil)
}

func (s *RateLimitService) BuildOpenAIAccountSchedulerGroupScoreSnapshot(
	ctx context.Context, accounts []*Account, loadMap map[int64]*AccountLoadInfo, groupID *int64,
) map[int64]OpenAIAccountSchedulerScoreSnapshot {
	gateway := &OpenAIGatewayService{rateLimitService: s}
	if s == nil {
		return openAIScoreScope{groupID: groupID, oauthDefault: true}.build(accounts, loadMap, gateway.openAIWSSchedulerWeights(), false, parseOpenAIOAuthSchedulingRateMultiplier(nil))
	}
	gateway.cfg = s.cfg
	settings := gateway.openAIAdvancedSchedulerRuntimeSettings(ctx)
	return openAIScoreScope{groupID: groupID, oauthDefault: !settings.oauthRateExplicit}.build(
		accounts, loadMap, gateway.openAIWSSchedulerWeightsForRequest(ctx),
		settings.enabled && settings.stickyWeightedEnabled, settings.oauthSchedulingRateMultiplier)
}

func BuildOpenAIAccountSchedulerScoreSnapshot(accounts []*Account, loadMap map[int64]*AccountLoadInfo) map[int64]OpenAIAccountSchedulerScoreSnapshot {
	return (*RateLimitService)(nil).BuildOpenAIAccountSchedulerScoreSnapshot(context.Background(), accounts, loadMap)
}

type openAIScoreScope struct {
	groupID      *int64
	oauthDefault bool
}

func buildOpenAIAccountSchedulerScoreSnapshot(accounts []*Account, loadMap map[int64]*AccountLoadInfo, weights GatewayOpenAIWSSchedulerScoreWeightsView, stickyWeightedEnabled bool, oauthSchedulingRateMultiplier *float64) map[int64]OpenAIAccountSchedulerScoreSnapshot {
	return openAIScoreScope{}.build(accounts, loadMap, weights, stickyWeightedEnabled, oauthSchedulingRateMultiplier)
}

func (scope openAIScoreScope) build(
	accounts []*Account,
	loadMap map[int64]*AccountLoadInfo,
	weights GatewayOpenAIWSSchedulerScoreWeightsView,
	stickyWeightedEnabled bool,
	oauthSchedulingRateMultiplier *float64,
) map[int64]OpenAIAccountSchedulerScoreSnapshot {
	if len(accounts) == 0 {
		return nil
	}
	candidates := make([]openAIAccountCandidateScore, 0, len(accounts))
	for _, account := range accounts {
		if account == nil {
			continue
		}
		loadInfo := loadMap[account.ID]
		loadKnown := loadInfo != nil
		if loadInfo == nil {
			loadInfo = &AccountLoadInfo{AccountID: account.ID}
		}
		candidates = append(candidates, openAIAccountCandidateScore{
			account:   account,
			loadInfo:  loadInfo,
			loadKnown: loadKnown,
		})
	}
	if len(candidates) == 0 {
		return nil
	}

	minPriority, maxPriority := openAIAccountSchedulingPriority(candidates[0].account), openAIAccountSchedulingPriority(candidates[0].account)
	maxWaiting := 1
	for i := range candidates {
		candidate := &candidates[i]
		candidate.priority = openAIAccountSchedulingPriority(candidate.account)
		if candidate.priority < minPriority {
			minPriority = candidate.priority
		}
		if candidate.priority > maxPriority {
			maxPriority = candidate.priority
		}
		if candidate.loadInfo.WaitingCount > maxWaiting {
			maxWaiting = candidate.loadInfo.WaitingCount
		}
	}

	minResetRemaining, maxResetRemaining := 0.0, 0.0
	var resetRemaining []float64
	now := time.Now()
	upstreamCostFactors := map[int64]float64(nil)
	hasUpstreamCostSignal := false
	if weights.UpstreamCost > 0 {
		upstreamCostFactors = openAIUpstreamCostFactors(accounts, now, oauthSchedulingRateMultiplier)
		for _, factor := range upstreamCostFactors {
			if factor != openAIUpstreamCostNeutralFactor {
				hasUpstreamCostSignal = true
				break
			}
		}
	}
	if weights.Reset > 0 {
		resetRemaining = make([]float64, len(candidates))
		for index, candidate := range candidates {
			end, ok := openAISchedulingResetWindowEnd(candidate.account, now)
			if !ok {
				continue
			}
			remaining := end.Sub(now).Seconds()
			resetRemaining[index] = remaining
			if minResetRemaining == 0 || remaining < minResetRemaining {
				minResetRemaining = remaining
			}
			if remaining > maxResetRemaining {
				maxResetRemaining = remaining
			}
		}
	}

	result := make(map[int64]OpenAIAccountSchedulerScoreSnapshot, len(candidates))
	for index, candidate := range candidates {
		priorityFactor := 1.0
		if maxPriority > minPriority {
			priorityFactor = 1 - float64(candidate.priority-minPriority)/float64(maxPriority-minPriority)
		}
		loadFactor := 1 - clamp01(float64(candidate.loadInfo.LoadRate)/100.0)
		queueFactor := 1 - clamp01(float64(candidate.loadInfo.WaitingCount)/float64(maxWaiting))
		errorFactor := 1.0
		ttftFactor := 0.5
		resetRaw, resetFactor := 0.0, 0.0
		resetReason := "disabled"
		if resetRemaining != nil {
			resetRaw = resetRemaining[index]
			resetReason = "reset_window_missing"
			if resetRaw > 0 {
				resetReason = ""
				if maxResetRemaining > minResetRemaining {
					resetFactor = 1 - clamp01((resetRaw-minResetRemaining)/(maxResetRemaining-minResetRemaining))
				} else {
					resetFactor = 1
				}
			}
		}
		quota := openAIQuotaHeadroom(candidate.account, now)
		upstreamCostFactor := openAIUpstreamCostNeutralFactor
		if factor, ok := upstreamCostFactors[candidate.account.ID]; ok {
			upstreamCostFactor = factor
		}
		upstreamRate, upstreamRateKnown, source := openAISchedulingRateSource(candidate.account, now, oauthSchedulingRateMultiplier)
		if source == "oauth_setting" && scope.oauthDefault {
			source = "oauth_default"
		}
		upstreamCostWeight := weights.UpstreamCost
		upstreamRateReason := ""
		switch {
		case !upstreamRateKnown:
			upstreamRateReason = "upstream_rate_unavailable"
			upstreamCostWeight = 0
		case source == "billing_default" || source == "oauth_default":
			upstreamRateReason = "billing_rate_fallback"
			// Show the effective weight when default rates help differentiate the pool.
			if !hasUpstreamCostSignal {
				upstreamCostWeight = 0
			}
		}
		preferred := isAccountPreferredForGroup(candidate.account, scope.groupID)
		if preferred {
			upstreamCostWeight = 0
		}
		loadReason := ""
		if !candidate.loadKnown {
			loadReason = "load_snapshot_missing"
		}
		factors := []OpenAIAccountSchedulerScoreFactor{
			{Name: "protocol_compatibility", Reason: "request_context_unavailable"},
			{Name: "priority", Raw: float64(candidate.priority), Normalized: priorityFactor, Weight: weights.Priority, Contribution: weights.Priority * priorityFactor, Available: true},
			{Name: "load", Raw: float64(candidate.loadInfo.LoadRate), Normalized: loadFactor, Weight: weights.Load, Contribution: weights.Load * loadFactor, Available: candidate.loadKnown, Reason: loadReason},
			{Name: "queue_depth", Raw: float64(candidate.loadInfo.WaitingCount), Normalized: queueFactor, Weight: weights.Queue, Contribution: weights.Queue * queueFactor, Available: candidate.loadKnown, Reason: loadReason},
			{Name: "error_rate", Normalized: errorFactor, Weight: weights.ErrorRate, Contribution: weights.ErrorRate * errorFactor, Reason: "runtime_stats_unavailable"},
			{Name: "ttft", Normalized: ttftFactor, Weight: weights.TTFT, Contribution: weights.TTFT * ttftFactor, Reason: "runtime_stats_unavailable"},
			{Name: "cache_hit_rate", Reason: "runtime_stats_unavailable"},
			{Name: "reset", Raw: resetRaw, Normalized: resetFactor, Weight: weights.Reset, Contribution: weights.Reset * resetFactor, Available: resetRaw > 0, Reason: resetReason},
			{Name: "quota_headroom", Raw: quota.raw, Normalized: quota.factor, Weight: weights.QuotaHeadroom, Contribution: weights.QuotaHeadroom * quota.factor, Available: quota.reason == "", Stale: quota.reason == "quota_snapshot_stale", Reason: quota.reason},
			{Name: "upstream_multiplier", RateSource: source, PreferredExempt: preferred, Raw: upstreamRate, Normalized: upstreamCostFactor, Weight: upstreamCostWeight, Contribution: upstreamCostWeight * (upstreamCostFactor - openAIUpstreamCostNeutralFactor), Available: upstreamRateKnown, Reason: upstreamRateReason},
			{Name: "group_priority", Reason: "group_context_unavailable"},
		}
		baseScore := 0.0
		for _, factor := range factors {
			baseScore += factor.Contribution
		}
		score := OpenAIAccountSchedulerScoreSnapshot{
			BaseScore:             baseScore,
			StickyWeightedEnabled: stickyWeightedEnabled,
			StickyScoreInfinity:   !stickyWeightedEnabled,
			Factors:               factors,
		}
		if stickyWeightedEnabled {
			score.StickyScore = baseScore + weights.Previous + weights.SessionSticky
			score.Factors = append(score.Factors,
				OpenAIAccountSchedulerScoreFactor{Name: "previous_response_sticky", Normalized: 1, Weight: weights.Previous, Contribution: weights.Previous, Available: true, Reason: "static_sticky_projection"},
				OpenAIAccountSchedulerScoreFactor{Name: "sticky_session", Normalized: 1, Weight: weights.SessionSticky, Contribution: weights.SessionSticky, Available: true, Reason: "static_sticky_projection"},
			)
		}
		result[candidate.account.ID] = score
	}
	return result
}

func openAIUpstreamCostFactors(accounts []*Account, now time.Time, oauthSchedulingRateMultiplier *float64) map[int64]float64 {
	type rateSample struct {
		accountID int64
		rate      float64
	}

	factors := make(map[int64]float64, len(accounts))
	samples := make([]rateSample, 0, len(accounts))
	eligibleCount := 0
	for _, account := range accounts {
		if account == nil {
			continue
		}
		factors[account.ID] = openAIUpstreamCostNeutralFactor
		if !account.IsOpenAIApiKey() && !account.IsOpenAIOAuthLike() {
			continue
		}
		eligibleCount++
		if rate, ok := openAISchedulingRate(account, now, oauthSchedulingRateMultiplier); ok {
			samples = append(samples, rateSample{accountID: account.ID, rate: rate})
		}
	}
	if len(samples) < 2 || eligibleCount == 0 {
		return factors
	}

	allEqual := true
	positiveLogs := make([]float64, 0, len(samples))
	for i, sample := range samples {
		if i > 0 && sample.rate != samples[0].rate {
			allEqual = false
		}
		if sample.rate > 0 {
			positiveLogs = append(positiveLogs, math.Log(sample.rate))
		}
	}
	if allEqual || len(positiveLogs) == 0 {
		return factors
	}

	sort.Float64s(positiveLogs)
	middle := len(positiveLogs) / 2
	medianLog := positiveLogs[middle]
	if len(positiveLogs)%2 == 0 {
		medianLog = (positiveLogs[middle-1] + positiveLogs[middle]) / 2
	}
	center := math.Exp(medianLog)
	if center <= 0 || math.IsNaN(center) || math.IsInf(center, 0) {
		return factors
	}

	coverage := float64(len(samples)) / float64(eligibleCount)
	for _, sample := range samples {
		rawFactor := 1.0
		if sample.rate > 0 {
			rawFactor = 1 / (1 + sample.rate/center)
		}
		factors[sample.accountID] = clamp01(openAIUpstreamCostNeutralFactor + coverage*(rawFactor-openAIUpstreamCostNeutralFactor))
	}
	return factors
}

type openAILegacyUpstreamRateOrder struct {
	enabled bool
	rates   map[int64]float64
}

func newOpenAILegacyUpstreamRateOrder(accounts []*Account, now time.Time, oauthSchedulingRateMultiplier *float64) openAILegacyUpstreamRateOrder {
	rates := make(map[int64]float64, len(accounts))
	var first float64
	distinct := false
	for _, account := range accounts {
		if account == nil {
			continue
		}
		// 与 openAIUpstreamCostFactors 使用同一道平台门控：只有 OpenAI 平台账号
		// 的倍率参与 legacy 低倍率优先排序。上游自报倍率来自中转方，不能让它对
		// 其他平台的调度产生影响——否则自报低价即可吸走流量，而实际结算走本地倍率。
		if !account.IsOpenAIApiKey() && !account.IsOpenAIOAuthLike() {
			continue
		}
		rate, ok := openAISchedulingRate(account, now, oauthSchedulingRateMultiplier)
		if !ok {
			continue
		}
		if len(rates) == 0 {
			first = rate
		} else if rate != first {
			distinct = true
		}
		rates[account.ID] = rate
	}
	return openAILegacyUpstreamRateOrder{enabled: len(rates) >= 2 && distinct, rates: rates}
}

func openAISchedulingRate(account *Account, now time.Time, oauthSchedulingRateMultiplier *float64) (float64, bool) {
	rate, known, _ := resolveOpenAISchedulingRate(account, now, oauthSchedulingRateMultiplier)
	return rate, known
}

func resolveOpenAISchedulingRate(account *Account, now time.Time, oauthSchedulingRateMultiplier *float64) (rate float64, known, usedDefault bool) {
	rate, known, source := openAISchedulingRateSource(account, now, oauthSchedulingRateMultiplier)
	return rate, known, source == "billing_default"
}

func openAISchedulingRateSource(account *Account, now time.Time, oauthSchedulingRateMultiplier *float64) (rate float64, known bool, source string) {
	if account == nil || (!account.IsOpenAIApiKey() && !account.IsOpenAIOAuthLike()) {
		return 0, false, ""
	}
	if account.IsUpstreamBound() || account.IsSub2APIUpstream() {
		rate, ok := upstreamSourceSchedulingRate(account)
		if !ok {
			return 0, false, ""
		}
		return rate, true, "upstream"
	}
	if account.IsOpenAIOAuthLike() {
		if rate := oauthSchedulingRateMultiplier; rate != nil && *rate >= 0 && !math.IsNaN(*rate) && !math.IsInf(*rate, 0) {
			return *rate, true, "oauth_setting"
		}
	} else if rate, ok := openAIFreshUpstreamBillingRate(account, now); ok {
		return rate, true, "probe"
	}
	rate = account.BillingRateMultiplier()
	if math.IsNaN(rate) || math.IsInf(rate, 0) {
		return 0, false, ""
	}
	if account.RateMultiplier == nil || *account.RateMultiplier < 0 {
		return rate, true, "billing_default"
	}
	return rate, true, "account"
}

// compare returns -1 when a should be selected before b, 1 when b should be
// selected first, and 0 when the rate signal does not distinguish them.
func (o openAILegacyUpstreamRateOrder) compare(a, b *Account) int {
	if !o.enabled || a == nil || b == nil {
		return 0
	}
	aRate, aKnown := o.rates[a.ID]
	bRate, bKnown := o.rates[b.ID]
	return legacy.CompareRateOnly(legacy.Candidate{Rate: aRate, RateKnown: aKnown}, legacy.Candidate{Rate: bRate, RateKnown: bKnown})
}

func openAIFreshUpstreamBillingRate(account *Account, now time.Time) (float64, bool) {
	if !isUpstreamBillingProbeAccount(account) {
		return 0, false
	}
	snapshot := decodeUpstreamBillingProbeSnapshot(account.Extra)
	if snapshot == nil || (snapshot.Status != UpstreamBillingProbeStatusOK && snapshot.Status != UpstreamBillingProbeStatusFailed) ||
		snapshot.ReceivedAt == nil || snapshot.ReceivedAt.IsZero() {
		return 0, false
	}
	receivedAt := *snapshot.ReceivedAt
	freshUntil := snapshot.FreshUntil
	if freshUntil == nil && snapshot.Status == UpstreamBillingProbeStatusOK {
		interval := snapshot.NextProbeAt.Sub(receivedAt)
		if interval > 0 {
			freshUntil = probeTimePtr(receivedAt.Add(2 * interval))
		}
	}
	if freshUntil == nil || !freshUntil.After(receivedAt) || now.Before(receivedAt) || now.After(*freshUntil) {
		return 0, false
	}
	return upstreamBillingRateAt(snapshot.Data, now)
}

func openAIQuotaHeadroomFactor(account *Account, now time.Time) float64 {
	return openAIQuotaHeadroom(account, now).factor
}

type quotaHeadroom struct {
	raw, factor float64
	reason      string
}

func openAIQuotaHeadroom(account *Account, now time.Time) quotaHeadroom {
	q := quotaHeadroom{factor: openAIQuotaHeadroomNeutralFactor, reason: "quota_snapshot_missing"}
	if account == nil || account.Extra["codex_usage_updated_at"] == nil {
		return q
	}
	if openAIQuotaHeadroomSnapshotStale(account.Extra, now) {
		q.reason = "quota_snapshot_stale"
		return q
	}
	window5h, window7d := openAICanonicalQuotaWindows(account.Extra, now)
	if !window7d.hasUsed {
		q.reason = "quota_window_missing"
		return q
	}
	if window7d.reset {
		q.reason = "quota_window_reset"
		return q
	}
	q.raw = 1 - clamp01(window7d.usedPercent/100)
	q.factor, q.reason = q.raw, ""
	if window5h.hasUsed && !window5h.reset && 1-clamp01(window5h.usedPercent/100) < openAIQuotaHeadroomSecondaryLowRemain {
		q.factor *= openAIQuotaHeadroomNeutralFactor
	}
	return q
}

type openAICanonicalQuotaWindow struct {
	usedPercent float64
	hasUsed     bool
	reset       bool
}

// 规范字段优先；历史原始字段复用写入端 Normalize 的窗口分类，不能固定把 primary 当作 7d。
func openAICanonicalQuotaWindows(extra map[string]any, now time.Time) (window5h, window7d openAICanonicalQuotaWindow) {
	if used, ok := resolveAccountExtraNumber(extra, "codex_5h_used_percent"); ok {
		window5h = openAICanonicalQuotaWindow{usedPercent: used, hasUsed: true, reset: openAIQuotaWindowReset(extra, "5h", now)}
	}
	if used, ok := resolveAccountExtraNumber(extra, "codex_7d_used_percent"); ok {
		window7d = openAICanonicalQuotaWindow{usedPercent: used, hasUsed: true, reset: openAIQuotaWindowReset(extra, "7d", now)}
	}
	if window5h.hasUsed && window7d.hasUsed {
		return window5h, window7d
	}

	snapshot := &OpenAICodexUsageSnapshot{}
	if used, ok := resolveAccountExtraNumber(extra, "codex_primary_used_percent"); ok {
		snapshot.PrimaryUsedPercent = &used
	}
	if used, ok := resolveAccountExtraNumber(extra, "codex_secondary_used_percent"); ok {
		snapshot.SecondaryUsedPercent = &used
	}
	if minutes := parseExtraInt(extra["codex_primary_window_minutes"]); minutes > 0 {
		snapshot.PrimaryWindowMinutes = &minutes
	}
	if minutes := parseExtraInt(extra["codex_secondary_window_minutes"]); minutes > 0 {
		snapshot.SecondaryWindowMinutes = &minutes
	}
	normalized := snapshot.Normalize()
	if normalized == nil {
		return window5h, window7d
	}
	fromRaw := func(used *float64) openAICanonicalQuotaWindow {
		if used == nil {
			return openAICanonicalQuotaWindow{}
		}
		// Normalize 保留原始字段指针，据此配对同一个窗口的用量和重置时间。
		window := "secondary"
		if used == snapshot.PrimaryUsedPercent {
			window = "primary"
		}
		return openAICanonicalQuotaWindow{usedPercent: *used, hasUsed: true, reset: openAIQuotaWindowReset(extra, window, now)}
	}
	if !window5h.hasUsed {
		window5h = fromRaw(normalized.Used5hPercent)
	}
	if !window7d.hasUsed {
		window7d = fromRaw(normalized.Used7dPercent)
	}
	return window5h, window7d
}

func openAISchedulingResetWindowEnd(account *Account, now time.Time) (time.Time, bool) {
	if account == nil {
		return time.Time{}, false
	}
	if end, ok := openAICodexWindowResetAt(account.Extra, "5h"); ok && now.Before(end) {
		return end, true
	}
	if end := account.SessionWindowEnd; end != nil && now.Before(*end) {
		return *end, true
	}
	return time.Time{}, false
}

func openAIQuotaHeadroomSnapshotStale(extra map[string]any, now time.Time) bool {
	updatedRaw, ok := extra["codex_usage_updated_at"]
	if !ok {
		return true
	}
	updatedAt, err := parseTime(fmt.Sprint(updatedRaw))
	if err != nil {
		return true
	}
	return now.Sub(updatedAt) >= openAIQuotaHeadroomSnapshotStaleAfter
}

func clamp01(value float64) float64 {
	switch {
	case value < 0:
		return 0
	case value > 1:
		return 1
	default:
		return value
	}
}

func calcLoadSkewByMoments(sum float64, sumSquares float64, count int) float64 {
	if count <= 1 {
		return 0
	}
	mean := sum / float64(count)
	variance := sumSquares/float64(count) - mean*mean
	if variance < 0 {
		variance = 0
	}
	return math.Sqrt(variance)
}
