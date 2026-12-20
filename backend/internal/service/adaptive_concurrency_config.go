package service

import (
	"fmt"

	infraerrors "github.com/Wei-Shaw/sub2api/internal/pkg/errors"
)

const AdaptiveConcurrencyExtraKey = "adaptive_concurrency"

// AdaptiveConcurrencyValues accepts only the two public configuration fields.
// Admin JSON decodes numbers as float64, while service callers can pass ints.
func AdaptiveConcurrencyValues(extra map[string]any) (enabled bool, start int, valid bool) {
	cfg, ok := extra[AdaptiveConcurrencyExtraKey].(map[string]any)
	if !ok || len(cfg) != 2 {
		return false, 0, false
	}
	enabled, ok = cfg["enabled"].(bool)
	start, integer := upstreamAccountInteger(cfg["start"])
	return enabled, start, ok && integer && start >= 0 && start <= MaxUpstreamSchedulerConcurrency
}

func validateAdaptiveConcurrency(extra map[string]any, ceiling int) error {
	if _, exists := extra["adaptive_scheduling"]; exists {
		return infraerrors.BadRequest("ADAPTIVE_SCHEDULING_READ_ONLY", "adaptive_scheduling is read-only")
	}
	if _, exists := extra[AdaptiveConcurrencyExtraKey]; !exists {
		return nil
	}
	if ceiling <= 0 {
		return infraerrors.BadRequest("ADAPTIVE_CONCURRENCY_UNSUPPORTED", "adaptive concurrency requires a standalone OAuth account or a finite upstream concurrency limit")
	}
	if _, start, ok := AdaptiveConcurrencyValues(extra); !ok || start > ceiling {
		return infraerrors.BadRequest("INVALID_ADAPTIVE_CONCURRENCY", fmt.Sprintf("adaptive_concurrency requires a boolean enabled and an integer start between 0 and %d", ceiling))
	}
	return nil
}

func ValidateAccountAdaptiveConcurrency(account *Account, extra map[string]any) error {
	ceiling := 0
	if account != nil && account.Type == AccountTypeOAuth && !account.IsShadow() && account.UpstreamConfigID == nil && account.UpstreamKeyID == nil {
		ceiling = account.Concurrency
	}
	return validateAdaptiveConcurrency(extra, ceiling)
}

func UpstreamAdaptiveConcurrencyLimit(extra map[string]any) int {
	limit := ResolveUpstreamSchedulerConcurrency(extra).Limit
	// A manual override must also respect a known finite provider ceiling.
	if provider := ResolveUpstreamSchedulerConcurrency(map[string]any{upstreamConcurrencySnapshotKey: extra[upstreamConcurrencySnapshotKey]}); provider.Source == UpstreamConcurrencySourceProvider {
		limit = min(limit, provider.Limit)
	}
	return limit
}

func ValidateUpstreamAdaptiveConcurrency(extra map[string]any) error {
	return validateAdaptiveConcurrency(extra, UpstreamAdaptiveConcurrencyLimit(extra))
}

func preserveAdaptiveConcurrency(next, current map[string]any) {
	if old, exists := current[AdaptiveConcurrencyExtraKey]; exists {
		if _, provided := next[AdaptiveConcurrencyExtraKey]; !provided {
			next[AdaptiveConcurrencyExtraKey] = old
		}
	}
}
