package service

import (
	"context"
	"log/slog"
	"strings"
	"sync/atomic"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/google/uuid"
)

const (
	OperationalCostSourceHealthProbe          = "health_probe"
	OperationalCostSourceManualHealthProbe    = "manual_health_probe"
	OperationalCostSourceConfidenceProbe      = "confidence_probe"
	OperationalCostSourceAccountTest          = "account_test"
	OperationalCostSourceScheduledAccountTest = "scheduled_account_test"
	OperationalCostSourceCapabilityProbe      = "capability_probe"
	OperationalCostSourceQuotaProbe           = "quota_probe"
	OperationalCostSourceChannelMonitor       = "channel_monitor"
	OperationalCostSourceBusinessRetry        = "business_retry"
	OperationalCostSourceExternalSearch       = "external_search"
	OperationalCostSourceExternalSearchTest   = "external_search_test"
	OperationalCostSourceExternalModeration   = "external_moderation"
	OperationalCostSourceLive                 = "live"
)

type OperationalCostScope struct {
	Source, RoundID, Model, Protocol, Provider, RequestID string
	Account                                               *Account
	MonitorID, GroupID                                    int64
	LocalMonitor, VerifiedExternalMonitor                 bool
}

type operationalCostScopeKey struct{}

func HasOperationalCostScope(ctx context.Context) bool {
	scope, ok := ctx.Value(operationalCostScopeKey{}).(OperationalCostScope)
	return ok && scope.Source != ""
}

func WithOperationalCostScope(ctx context.Context, scope OperationalCostScope) context.Context {
	if previous, ok := ctx.Value(operationalCostScopeKey{}).(OperationalCostScope); ok {
		if scope.Source == "" {
			scope.Source = previous.Source
		}
		if scope.Source == previous.Source {
			scope.RoundID = firstNonEmpty(scope.RoundID, previous.RoundID)
			scope.RequestID = firstNonEmpty(scope.RequestID, previous.RequestID)
			scope.Provider = firstNonEmpty(scope.Provider, previous.Provider)
			scope.Protocol = firstNonEmpty(scope.Protocol, previous.Protocol)
			scope.Model = firstNonEmpty(scope.Model, previous.Model)
			if scope.Account == nil {
				scope.Account = previous.Account
			}
			if scope.MonitorID == 0 {
				scope.MonitorID = previous.MonitorID
			}
			if scope.GroupID == 0 {
				scope.GroupID = previous.GroupID
			}
			scope.LocalMonitor = scope.LocalMonitor || previous.LocalMonitor
			scope.VerifiedExternalMonitor = scope.VerifiedExternalMonitor || previous.VerifiedExternalMonitor
		}
	}
	if scope.RoundID == "" {
		scope.RoundID = uuid.NewString()
	}
	return context.WithValue(ctx, operationalCostScopeKey{}, scope)
}

type OperationalCostUsage struct {
	Tokens          UsageTokens                     `json:"tokens"`
	ReasoningTokens int                             `json:"reasoning_tokens,omitempty"`
	Requests        int                             `json:"requests,omitempty"`
	Units           float64                         `json:"units,omitempty"`
	Unit            string                          `json:"unit,omitempty"`
	Complete        bool                            `json:"complete"`
	Pricing         *OperationalCostPricingSnapshot `json:"pricing,omitempty"`
}

type OperationalCostPricingSnapshot struct {
	Basis     string             `json:"basis"`
	UnitPrice map[string]float64 `json:"unit_price,omitempty"`
}

type OperationalCostEntry struct {
	AttemptID, RoundID, Source                 string
	OccurredAt                                 time.Time
	AccountID, UpstreamConfigID, UpstreamKeyID int64
	MonitorID, GroupID                         int64
	Provider, Model, Protocol, RequestID       string
	Usage                                      OperationalCostUsage
	Status, Reason, Currency                   string
	BaseCost, AccountRateMultiplier            *float64
	ToCNYRate, CostCNY                         *float64
	HTTPStatus                                 int
}

type OperationalCostRepository interface {
	InsertOperationalCost(context.Context, OperationalCostEntry) error
}

type operationalCostRecorder struct {
	repo    OperationalCostRepository
	billing *BillingService
	pending chan OperationalCostEntry
	spool   string
	wake    chan struct{}
	cancel  context.CancelFunc
	done    chan struct{}
}

var operationalCosts atomic.Pointer[operationalCostRecorder]

func InitOperationalCostRecorder(repo OperationalCostRepository, billing *BillingService, spool string) {
	if repo == nil {
		return
	}
	ctx, cancel := context.WithCancel(context.Background())
	r := &operationalCostRecorder{
		repo: repo, billing: billing, pending: make(chan OperationalCostEntry, 2048),
		spool: spool, wake: make(chan struct{}, 1), cancel: cancel, done: make(chan struct{}),
	}
	if operationalCosts.CompareAndSwap(nil, r) {
		go r.writeLoop(ctx)
		return
	}
	cancel()
}

func ShutdownOperationalCostRecorder(ctx context.Context) error {
	r := operationalCosts.Swap(nil)
	if r == nil {
		return nil
	}
	r.cancel()
	select {
	case <-r.done:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

func (r *operationalCostRecorder) submit(entry OperationalCostEntry) {
	if r.spool != "" {
		if err := r.persistPending(entry); err == nil {
			select {
			case r.wake <- struct{}{}:
			default:
			}
			return
		}
		slog.Error("operational_cost.spool_write_failed", "attempt_id", entry.AttemptID, "source", entry.Source)
	}
	select {
	case r.pending <- entry:
	default:
		slog.Error("operational_cost.queue_full", "attempt_id", entry.AttemptID, "source", entry.Source)
	}
}

func mergeOperationalCostScope(entry *OperationalCostEntry, scope OperationalCostScope) {
	entry.Source = firstNonEmpty(entry.Source, scope.Source)
	entry.RoundID = firstNonEmpty(entry.RoundID, scope.RoundID)
	entry.Model = firstNonEmpty(entry.Model, scope.Model)
	entry.Provider = firstNonEmpty(entry.Provider, scope.Provider)
	entry.Protocol = firstNonEmpty(entry.Protocol, scope.Protocol)
	entry.RequestID = firstNonEmpty(entry.RequestID, scope.RequestID)
	if entry.GroupID == 0 {
		entry.GroupID = scope.GroupID
	}
	if entry.MonitorID == 0 {
		entry.MonitorID = scope.MonitorID
	}
	if account := scope.Account; account != nil {
		entry.Provider = firstNonEmpty(entry.Provider, account.Platform)
		if entry.AccountID == 0 {
			entry.AccountID = account.ID
		}
		if entry.AccountRateMultiplier == nil {
			rate := account.BillingRateMultiplier()
			entry.AccountRateMultiplier = &rate
		}
		config, key, currency, rate := CaptureUpstreamUsageSnapshot(account)
		if config != nil && entry.UpstreamConfigID == 0 {
			entry.UpstreamConfigID, entry.UpstreamKeyID = *config, *key
			entry.Currency, entry.ToCNYRate = *currency, rate
		}
	}
	if entry.AttemptID == "" {
		entry.AttemptID = uuid.NewString()
	}
	if entry.RoundID == "" {
		entry.RoundID = entry.AttemptID
	}
	if entry.OccurredAt.IsZero() {
		entry.OccurredAt = time.Now().UTC()
	}
}

func operationalCostPricing(billing *BillingService, model string, account *Account, occurredAt time.Time) *ResolvedPricing {
	model = strings.TrimSpace(model)
	if billing == nil || model == "" {
		return nil
	}
	base, source, err := billing.resolveModelPricingAt(model, occurredAt, true)
	if err != nil && strings.EqualFold(model, "deepseek-v4.1-flash") {
		// The official V4.1 Flash model is sold as deepseek-flash. Older
		// catalogs and the built-in price card use deepseek-v4-flash.
		base, source, err = billing.resolveModelPricingAt("deepseek-flash", occurredAt, true)
		if err != nil {
			base, source, err = billing.resolveModelPricingAt("deepseek-v4-flash", occurredAt, true)
		}
	}
	if err != nil {
		return nil
	}
	price := &ResolvedPricing{
		Mode: BillingModeToken, Source: source, BasePricing: base,
		SupportsCacheBreakdown: base.SupportsCacheBreakdown, longContextPricingEnabled: true,
	}
	if account != nil {
		price.longContextPricingEnabled = accountStatsLongContextPricingEnabled(openAILongContextBillingGate(account))
	}
	return price
}

func priceOperationalCost(r *operationalCostRecorder, entry *OperationalCostEntry, price *ResolvedPricing, serviceTier, effort string, quotaOnly bool) {
	if entry.Status != "" {
		return
	}
	entry.Status = "unknown"
	switch entry.Source {
	case OperationalCostSourceExternalModeration, OperationalCostSourceExternalSearch, OperationalCostSourceExternalSearchTest:
		priceOperationalSupplier(r, entry)
		return
	case OperationalCostSourceLive:
		entry.Reason = "missing_supplier_usage"
		return
	}
	if entry.BaseCost != nil && entry.Currency != "" {
		applyOperationalSupplierAmount(entry, "billed", "supplier_reported")
		return
	}
	if quotaOnly {
		entry.Status, entry.Reason = "quota_only", "subscription_quota"
		return
	}
	if !entry.Usage.Complete {
		entry.Reason = firstNonEmpty(entry.Reason, "usage_incomplete")
		return
	}
	if price == nil {
		entry.Reason = "missing_price"
		return
	}
	breakdown, err := r.billing.CalculateCostUnified(CostInput{
		Ctx: context.Background(), Model: entry.Model, Tokens: entry.Usage.Tokens,
		RateMultiplier: 1, PricingAt: entry.OccurredAt, ServiceTier: serviceTier, ReasoningEffort: effort,
		Resolver: NewModelPricingResolver(nil, r.billing), Resolved: price,
	})
	if err != nil || breakdown == nil || !validOperationalAmount(breakdown.TotalCost) {
		entry.Reason = "missing_price"
		return
	}
	// Some model catalog entries omit billable components. Avoid reporting a
	// zero estimated charge for nonzero usage if the price has no coverage.
	if breakdown.TotalCost == 0 && entry.Usage.Tokens != (UsageTokens{}) {
		entry.Reason = "missing_price"
		return
	}
	entry.BaseCost = &breakdown.TotalCost
	entry.Usage.Pricing = operationalModelPricingSnapshot(entry.Usage.Tokens, breakdown)
	if entry.ToCNYRate == nil || *entry.ToCNYRate <= 0 || entry.AccountRateMultiplier == nil {
		entry.Reason = "missing_conversion"
		return
	}
	amount := breakdown.TotalCost * *entry.ToCNYRate * *entry.AccountRateMultiplier
	if !validOperationalAmount(amount) {
		entry.Reason = "invalid_cost"
		return
	}
	entry.CostCNY, entry.Status, entry.Reason = &amount, "estimated", price.Source
}

func operationalModelPricingSnapshot(tokens UsageTokens, breakdown *CostBreakdown) *OperationalCostPricingSnapshot {
	unitPrice := make(map[string]float64)
	for _, part := range []struct {
		unit   string
		tokens int
		cost   float64
	}{
		{"input_tokens", max(0, tokens.InputTokens-tokens.ImageInputTokens), breakdown.InputCost},
		{"output_tokens", max(0, tokens.OutputTokens-tokens.ImageOutputTokens), breakdown.OutputCost},
		{"cache_read_tokens", tokens.CacheReadTokens, breakdown.CacheReadCost},
		{"cache_creation_tokens", tokens.CacheCreationTokens, breakdown.CacheCreationCost},
		{"image_input_tokens", min(tokens.ImageInputTokens, tokens.InputTokens), breakdown.ImageInputCost},
		{"image_output_tokens", tokens.ImageOutputTokens, breakdown.ImageOutputCost},
	} {
		if part.tokens > 0 {
			unitPrice[part.unit] = part.cost / float64(part.tokens)
		}
	}
	return &OperationalCostPricingSnapshot{Basis: "effective_token_price", UnitPrice: unitPrice}
}

func priceOperationalSupplier(r *operationalCostRecorder, entry *OperationalCostEntry) {
	var contract config.OperationalSupplierPricing
	if r.billing != nil && r.billing.cfg != nil {
		contract = r.billing.cfg.Pricing.OperationalSuppliers[entry.Provider]
	}
	if entry.BaseCost != nil && entry.Currency != "" {
		if entry.Currency == contract.Currency {
			entry.ToCNYRate = operationalSupplierConversion(contract)
		}
		applyOperationalSupplierAmount(entry, "billed", "supplier_reported")
		return
	}
	if len(contract.UnitPrice) == 0 {
		entry.Reason = "missing_supplier_contract_price"
		return
	}
	amount := 0.0
	for unit, unitPrice := range contract.UnitPrice {
		quantity := 0.0
		switch unit {
		case "requests":
			if entry.HTTPStatus < 200 || entry.HTTPStatus >= 300 || entry.Usage.Requests == 0 {
				entry.Reason = "missing_supplier_usage"
				return
			}
			quantity = float64(entry.Usage.Requests)
		case "credits":
			if !entry.Usage.Complete || entry.Usage.Unit != "credits" {
				entry.Reason = "missing_supplier_usage"
				return
			}
			quantity = entry.Usage.Units
		case "input_tokens", "output_tokens":
			if !entry.Usage.Complete {
				entry.Reason = "missing_supplier_usage"
				return
			}
			if unit == "input_tokens" {
				quantity = float64(entry.Usage.Tokens.InputTokens)
			} else {
				quantity = float64(entry.Usage.Tokens.OutputTokens)
			}
		}
		amount += unitPrice * quantity
	}
	entry.BaseCost, entry.Currency, entry.ToCNYRate = &amount, contract.Currency, operationalSupplierConversion(contract)
	entry.Usage.Pricing = &OperationalCostPricingSnapshot{Basis: "supplier_contract", UnitPrice: contract.UnitPrice}
	applyOperationalSupplierAmount(entry, "estimated", "supplier_contract")
}

func operationalSupplierConversion(contract config.OperationalSupplierPricing) *float64 {
	if contract.Currency == "CNY" {
		return new(1.0)
	}
	return contract.ToCNYRate
}

func applyOperationalSupplierAmount(entry *OperationalCostEntry, status, reason string) {
	if !validOperationalAmount(*entry.BaseCost) {
		entry.BaseCost, entry.Reason = nil, "invalid_cost"
		return
	}
	if entry.ToCNYRate == nil || *entry.ToCNYRate <= 0 {
		entry.Reason = "missing_conversion"
		return
	}
	amount := *entry.BaseCost * *entry.ToCNYRate
	if !validOperationalAmount(amount) {
		entry.Reason = "invalid_cost"
		return
	}
	entry.CostCNY, entry.Status, entry.Reason = &amount, status, reason
}

func validOperationalAmount(amount float64) bool {
	// NUMERIC(30,12) leaves 18 digits for the integer part.
	return amount >= 0 && amount < 1e18
}

// RecordOperationalCost records evidence from a caller that already decoded
// usage. Supply an explicit AttemptID for a replayable source.
func RecordOperationalCost(ctx context.Context, entry OperationalCostEntry) {
	r := operationalCosts.Load()
	if r == nil {
		return
	}
	scope, _ := ctx.Value(operationalCostScopeKey{}).(OperationalCostScope)
	mergeOperationalCostScope(&entry, scope)
	if entry.Source == "" {
		return
	}
	if entry.Status == "" {
		price := operationalCostPricing(r.billing, entry.Model, scope.Account, entry.OccurredAt)
		priceOperationalCost(r, &entry, price, "", "", scope.Account != nil && scope.Account.IsCodingPlan())
	}
	r.submit(entry)
}
