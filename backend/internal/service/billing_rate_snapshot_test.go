package service

import (
	"context"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/stretchr/testify/require"
)

func TestBillingRateSnapshotKeepsAdmittedRateDuringSettlement(t *testing.T) {
	zero, positive := 0.0, 100.0
	repo := &userGroupRateResolverRepoStub{percent: &zero}
	billing := NewBillingCacheService(nil, nil, nil, nil, nil, repo, &config.Config{}, nil)
	t.Cleanup(billing.Stop)
	user := &User{ID: 1}
	group := &Group{ID: 2, RateMultiplier: 1.5}
	key := &APIKey{ID: 3, User: user, Group: group, GroupID: &group.ID}
	ctx := context.Background()

	rate, err := billing.CheckBillingEligibilityWithRate(ctx, user, key, group, nil, "")
	require.NoError(t, err)
	require.True(t, rate.ExplicitZero)
	require.Equal(t, 1, repo.calls)
	repo.percent = &positive
	billing.userGroupRateResolver.Invalidate(user.ID, group.ID)

	logs := &openAIRecordUsageLogRepoStub{inserted: true}
	charges := &openAIRecordUsageBillingRepoStub{}
	gateway := newOpenAIRecordUsageServiceForTest(logs, nil, nil, repo)
	gateway.billingCacheService = billing
	gateway.usageBillingRepo = charges
	input := &OpenAIRecordUsageInput{
		Result: &OpenAIForwardResult{RequestID: "frozen-rate", Model: "gpt-5.1", Usage: OpenAIUsage{InputTokens: 1200, OutputTokens: 300}},
		APIKey: key, User: user, Account: &Account{ID: 4},
	}

	require.Error(t, gateway.RecordUsage(ctx, input))
	require.Zero(t, charges.calls)
	wrong := rate
	wrong.GroupID++
	require.Error(t, gateway.RecordUsage(WithBillingRateSnapshot(ctx, wrong), input))
	require.Zero(t, charges.calls)

	worker, cancel := context.WithCancel(context.Background())
	cancel()
	require.NoError(t, gateway.RecordUsage(WithBillingRateSnapshot(worker, rate), input))
	require.Equal(t, 1, repo.calls, "settlement must not fetch a new rate")
	require.Positive(t, logs.lastLog.TotalCost)
	require.Zero(t, logs.lastLog.ActualCost)
	require.Zero(t, charges.lastCmd.BalanceCost)
}

func TestBillingRateSnapshotAdmissionRejectsLookupFailure(t *testing.T) {
	group := &Group{ID: 2, RateMultiplier: 2}
	user := &User{ID: 1}
	repo := &userGroupRateResolverRepoStub{err: context.DeadlineExceeded}
	billing := NewBillingCacheService(nil, nil, nil, nil, nil, repo, &config.Config{}, nil)
	t.Cleanup(billing.Stop)
	_, err := billing.CheckBillingEligibilityWithRate(context.Background(), user, nil, group, nil, "")
	require.ErrorIs(t, err, ErrBillingServiceUnavailable)
	require.ErrorIs(t, err, context.DeadlineExceeded)
}
