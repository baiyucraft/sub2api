package repository

import (
	"context"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
)

// Share the existing Redis pool without widening the mandatory concurrency cache interface.
func (c *concurrencyCache) AdaptiveHealthStore() *service.AdaptiveHealth {
	if c == nil || c.rdb == nil {
		return nil
	}
	return service.NewAdaptiveHealth(c.rdb)
}

func (r *settingRepository) AppendAdaptiveEvent(ctx context.Context, a *service.Account, state service.AdaptiveState) error {
	if !a.IsUpstreamBound() {
		return nil
	}
	severity := "warning"
	if state.Reason == "account_recovered" || state.Reason == "route_recovered" || state.Reason == "concurrency_increased" {
		severity = "info"
	}
	payload := map[string]any{"reason": state.Reason, "retry_after_seconds": state.RetryAfterSeconds}
	if state.EffectiveConcurrency > 0 {
		payload["previous_concurrency"] = state.PreviousConcurrency
		payload["effective_concurrency"] = state.EffectiveConcurrency
	} else {
		payload["failures"] = state.Failures
		payload["samples"] = state.Samples
	}
	return r.client.UpstreamEvent.Create().SetUpstreamConfigID(*a.UpstreamConfigID).
		SetUpstreamKeyID(*a.UpstreamKeyID).SetAccountID(a.ID).
		SetEventType("adaptive_scheduling_changed").SetSeverity(severity).SetSource("scheduler").
		SetMessage(state.Reason).SetPayload(payload).SetOccurredAt(time.Now()).Exec(ctx)
}
