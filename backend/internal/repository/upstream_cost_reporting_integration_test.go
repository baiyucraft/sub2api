//go:build integration || distribution_postgres

package repository

import (
	"context"
	"testing"
	"time"

	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/pkg/usagestats"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/stretchr/testify/require"
)

func testUpstreamCostReportingProbeAndBusinessAttribution(t *testing.T, tx *dbent.Tx) {
	ctx := dbent.NewTxContext(context.Background(), tx)
	client := tx.Client()
	usage := newUsageLogRepositoryWithSQL(client, tx)
	upstream := NewUpstreamConfigRepository(client).(*upstreamConfigRepository)
	config := client.UpstreamConfig.Create().
		SetName("cost-report-probe-only").
		SetProvider(service.UpstreamProviderSub2API).
		SetSiteURL("https://cost-test.example.com").
		SetAuthMode(service.UpstreamAuthModeManualJWT).
		SaveX(ctx)
	now := time.Date(2026, 7, 10, 10, 30, 0, 0, time.UTC)
	start := now.Add(-time.Hour)
	at := start.Add(time.Minute)
	_, err := client.ExecContext(ctx, `UPDATE upstream_operational_cost_coverage SET started_at = $1, reports_enabled = true WHERE id = 1`, start)
	require.NoError(t, err)
	addAttempt := func(id, source, requestID, status, reason string, accountID *int64, cost *float64) {
		t.Helper()
		_, err := client.ExecContext(ctx, `
			INSERT INTO upstream_operational_cost_entries
				(attempt_id, round_id, occurred_at, source, upstream_config_id, account_id, request_id, status, reason, cost_cny)
			VALUES ($1, 'round', $2, $3, $4, $5, $6, $7, $8, $9)`,
			id, at, source, config.ID, accountID, requestID, status, reason, cost)
		require.NoError(t, err)
	}
	probeCost := 1.25
	oldConvertedProbeCost := 2 * probeCost
	addAttempt("probe-1", "health_probe", "", "estimated", "", nil, &oldConvertedProbeCost)
	_, err = client.ExecContext(ctx, `UPDATE upstream_operational_cost_entries
		SET currency = 'USD', to_cny_rate = 2, base_cost = 5, account_rate_multiplier = 0.25,
		    usage = '{"pricing":{"basis":"effective_token_price"}}'
		WHERE attempt_id = 'probe-1'`)
	require.NoError(t, err)
	usageFilter := UsageLogFilters{StartTime: &start, EndTime: &now, IncludeAccountCostBreakdown: true}
	probeStats, err := usage.GetStatsWithFilters(ctx, usageFilter)
	require.NoError(t, err)
	require.Zero(t, probeStats.TotalRequests)
	require.Zero(t, probeStats.TotalActualCost)
	require.Equal(t, probeCost, probeStats.AccountCostBreakdown.USD.OperationalCost)

	costs, err := usage.GetUpstreamCostBreakdown(ctx, start, now)
	require.NoError(t, err)
	require.Equal(t, 0.0, costs.BusinessRevenue)
	require.Equal(t, probeCost, costs.TotalCost)
	require.Equal(t, probeCost, costs.OperationalCost)
	require.Equal(t, -probeCost, costs.ProfitAfterOperations)

	filter := service.UpstreamDashboardFilter{Window: service.UpstreamDashboardWindow1h, Now: now}
	card, err := upstream.GetUpstreamDashboardDetail(ctx, config.ID, filter)
	require.NoError(t, err)
	require.Zero(t, card.Requests)
	require.Equal(t, 0.0, *card.Revenue)
	require.Equal(t, probeCost, *card.UpstreamCost)
	require.Nil(t, card.EstimatedGrossProfitRate)
	require.Len(t, card.RecentOperationalCosts, 1)
	require.Equal(t, "round", card.RecentOperationalCosts[0].RoundID)
	require.Equal(t, config.ID, *card.RecentOperationalCosts[0].UpstreamConfigID)
	require.Equal(t, probeCost, *card.RecentOperationalCosts[0].CostCNY)
	require.Len(t, card.Trend, 1)
	require.Equal(t, *costs, *card.Trend[0].Costs)

	user := client.User.Create().SetEmail("cost-reporting@example.com").SetPasswordHash("cost-test-password-hash").SaveX(ctx)
	key := client.APIKey.Create().SetUserID(user.ID).SetKey("sk-cost-report-business").SetName("business").SaveX(ctx)
	managedKey := client.APIKey.Create().SetUserID(user.ID).SetKey("sk-cost-report-monitor").SetName("monitor").
		SetPurpose("managed_monitor").SetManagedMonitorID(73).SaveX(ctx)
	upstreamKey := client.UpstreamKey.Create().SetUpstreamConfigID(config.ID).SetName("cost-test-key").
		SetKey("sk-cost-test-upstream").SetKeyHash(service.HashUpstreamKey("sk-cost-test-upstream")).
		SetPlatform(service.PlatformAnthropic).SetPlatformSource(service.UpstreamKeyPlatformSourceManual).
		SetPlatformDetectionStatus(service.UpstreamKeyPlatformDetectionDetected).
		SetRateMultiplier(1).SetSourceRateMultiplier(1).SetStatus(service.StatusActive).SaveX(ctx)
	account := client.Account.Create().SetName("cost-reporting-account").SetPlatform(service.PlatformAnthropic).
		SetType(service.AccountTypeAPIKey).SetUpstreamConfigID(config.ID).SetUpstreamKeyID(upstreamKey.ID).SaveX(ctx)
	insertUsage := func(requestID string, keyID int64, actual, rawCost float64, rate *float64, requestType service.RequestType) {
		t.Helper()
		_, err := usage.Create(ctx, &service.UsageLog{
			UserID: user.ID, APIKeyID: keyID, AccountID: account.ID, RequestID: requestID,
			Model: "cost-test-model", RequestType: requestType, CreatedAt: at,
			ActualCost: actual, TotalCost: rawCost, UpstreamConfigID: &config.ID, UpstreamCostToCNYRate: rate,
		})
		require.NoError(t, err)
	}
	rate := 2.0
	insertUsage("ordinary-request", key.ID, 8, 2, &rate, service.RequestTypeSync)
	insertUsage("managed-monitor", managedKey.ID, 3, 1, &rate, service.RequestTypeSync)
	insertUsage("client:local-monitor", key.ID, 5, 0.5, &rate, service.RequestTypeSync)
	insertUsage("missing-rate", key.ID, 1, 3, nil, service.RequestTypeSync)
	insertUsage("live-call", key.ID, 0, 0, nil, service.RequestTypeLive)
	addAttempt("live-1", "live", "live-call", "unknown", "missing_provider_usage", &account.ID, nil)
	addAttempt("manual-monitor-1", "channel_monitor", "client:local-monitor", "unknown", "local_gateway_usage_pending", nil, nil)
	addAttempt("manual-monitor-2", "channel_monitor", "client:no-usage", "unknown", "local_gateway_usage_pending", nil, nil)
	addAttempt("quota-1", "health_probe", "", "quota_only", "", nil, nil)
	retryCost := 0.25
	addAttempt("business-1", "business_retry", "ordinary-request", "estimated", "", &account.ID, &retryCost)
	addAttempt("business-2", "business_retry", "ordinary-request", "unknown", "missing_conversion", &account.ID, nil)
	_, err = client.ExecContext(ctx, `UPDATE usage_logs SET upstream_cost_currency = 'CNY'
		WHERE request_id IN ('ordinary-request', 'managed-monitor', 'client:local-monitor')`)
	require.NoError(t, err)

	usageStats, err := usage.GetStatsWithFilters(ctx, usageFilter)
	require.NoError(t, err)
	require.NotNil(t, usageStats.AccountCostBreakdown)
	require.Equal(t, 17.0, usageStats.TotalActualCost)
	require.Equal(t, 5.25, usageStats.AccountCostBreakdown.USD.BusinessCost)
	require.Equal(t, 2.75, usageStats.AccountCostBreakdown.USD.OperationalCost)

	filteredUsage := usageFilter
	filteredUsage.UserID = user.ID
	userStats, err := usage.GetStatsWithFilters(ctx, filteredUsage)
	require.NoError(t, err)
	require.Equal(t, 1.5, userStats.AccountCostBreakdown.USD.OperationalCost)
	filteredUsage.UserID = 0
	filteredUsage.UpstreamConfigID = config.ID + 1
	otherUpstream, err := usage.GetStatsWithFilters(ctx, filteredUsage)
	require.NoError(t, err)
	require.Zero(t, otherUpstream.TotalRequests)
	require.Zero(t, otherUpstream.AccountCostBreakdown.USD.OperationalCost)
	filteredUsage.UpstreamConfigID = config.ID
	filteredUsage.AccountID = account.ID
	filteredUsage.Model = "cost-test-model"
	filteredAccount, err := usage.GetStatsWithFilters(ctx, filteredUsage)
	require.NoError(t, err)
	require.Equal(t, 1.5, filteredAccount.AccountCostBreakdown.USD.OperationalCost)

	costs, err = usage.GetUpstreamCostBreakdown(ctx, start, now)
	require.NoError(t, err)
	require.Equal(t, 9.0, costs.BusinessRevenue)
	require.Equal(t, 5.25, costs.BusinessCost)
	require.Equal(t, retryCost, costs.BusinessRetryCost)
	require.Equal(t, 2.75, costs.OperationalCost)
	require.EqualValues(t, 5, costs.OperationalAttempts)
	require.EqualValues(t, 1, costs.QuotaOnlyCount)
	require.Equal(t, 1.0, costs.ProfitAfterOperations)

	card, err = upstream.GetUpstreamDashboardDetail(ctx, config.ID, filter)
	require.NoError(t, err)
	require.EqualValues(t, 3, card.Requests)
	require.False(t, card.ProfitUnavailable)
	require.Equal(t, *costs, *card.Costs)
	require.Len(t, card.Trend, 1)
	require.Equal(t, *costs, *card.Trend[0].Costs)
	trafficFilter := filter
	trafficFilter.Section = service.UpstreamDashboardTrafficSection
	traffic, err := upstream.GetUpstreamDashboardDetail(ctx, config.ID, trafficFilter)
	require.NoError(t, err)
	require.Equal(t, card.Trend, traffic.Trend)
	require.Equal(t, card.Traffic, traffic.Traffic)
	require.Empty(t, traffic.RecentOperationalCosts)
	operationsFilter := filter
	operationsFilter.Section = service.UpstreamDashboardOperationsSection
	operations, err := upstream.GetUpstreamDashboardDetail(ctx, config.ID, operationsFilter)
	require.NoError(t, err)
	require.Equal(t, card.RecentOperationalCosts, operations.RecentOperationalCosts)
	require.Empty(t, operations.Trend)
	require.Empty(t, operations.Traffic.Models)
	points, err := usage.GetUpstreamCostTrend(ctx, start, now, "hour")
	require.NoError(t, err)
	require.Len(t, points, 1)
	require.Equal(t, *costs, *points[0].UpstreamCosts)
	trend, err := QueryUpstreamUsageTrend(ctx, client, usagestats.UpstreamUsageTrendQuery{
		UpstreamConfigID: &config.ID, Now: now,
	})
	require.NoError(t, err)
	bucketAt := at.Truncate(time.Hour).Format(time.RFC3339)
	matchingBucket := len(trend.Points) - 2
	require.Equal(t, bucketAt, trend.Points[matchingBucket].Bucket)
	require.Equal(t, *costs, *trend.Points[matchingBucket].Costs)

	zero := 0.0
	_, err = usage.Create(ctx, &service.UsageLog{
		UserID: user.ID, APIKeyID: key.ID, AccountID: account.ID, RequestID: "search-emulation",
		Model: "cost-test-model", RequestType: service.RequestTypeSync, CreatedAt: at,
		ActualCost: 1.5, TotalCost: 2.5, AccountStatsCost: &zero, UpstreamConfigID: &config.ID,
	})
	require.NoError(t, err)
	addAttempt("search-1", "external_search", "search-emulation", "unknown", "missing_provider_price", &account.ID, nil)
	searchCosts, err := usage.GetUpstreamCostBreakdown(ctx, start, now)
	require.NoError(t, err)
	require.Equal(t, costs.BusinessRevenue+1.5, searchCosts.BusinessRevenue)
	require.Equal(t, costs.TotalCost, searchCosts.TotalCost)

	ledgerQuery := service.UpstreamOperationalCostFilter{ConfigID: config.ID, Window: filter.Window, Now: now, Limit: 2}
	firstPage, err := upstream.ListUpstreamOperationalCosts(ctx, ledgerQuery)
	require.NoError(t, err)
	require.Equal(t, start, firstPage.StartAt)
	require.Equal(t, now, firstPage.EndAt)
	require.Len(t, firstPage.Items, 2)
	require.Equal(t, "search-1", firstPage.Items[0].AttemptID)
	require.Equal(t, "quota-1", firstPage.Items[1].AttemptID)
	require.NotNil(t, firstPage.NextCursor)
	ledgerQuery.Before = firstPage.NextCursor
	secondPage, err := upstream.ListUpstreamOperationalCosts(ctx, ledgerQuery)
	require.NoError(t, err)
	require.Len(t, secondPage.Items, 2)
	require.Equal(t, "probe-1", secondPage.Items[0].AttemptID)
	require.Equal(t, "manual-monitor-2", secondPage.Items[1].AttemptID)
	ledgerQuery.Before = nil
	ledgerQuery.AccountID = account.ID
	ledgerQuery.Status = "no_charge"
	ledgerQuery.Source = "live"
	filteredPage, err := upstream.ListUpstreamOperationalCosts(ctx, ledgerQuery)
	require.NoError(t, err)
	require.Len(t, filteredPage.Items, 1)
	require.Equal(t, "live-1", filteredPage.Items[0].AttemptID)
	require.Zero(t, *filteredPage.Items[0].CostCNY)
	require.Nil(t, filteredPage.NextCursor)

	windowStart := now.Add(-24 * time.Hour)
	_, err = client.ExecContext(ctx, `INSERT INTO upstream_operational_cost_entries
		(attempt_id, round_id, occurred_at, source, upstream_config_id, status, cost_cny)
		VALUES ('rolling-start', 'rolling', $1, 'health_probe', $3, 'estimated', 2),
		       ('rolling-end', 'rolling', $2, 'health_probe', $3, 'estimated', 4)`,
		windowStart, now, config.ID)
	require.NoError(t, err)
	rolling, err := QueryUpstreamUsageTrend(ctx, client, usagestats.UpstreamUsageTrendQuery{
		UpstreamConfigID: &config.ID, Now: now,
	})
	require.NoError(t, err)
	require.Equal(t, windowStart, rolling.StartAt)
	require.Equal(t, now, rolling.EndAt)
	require.Len(t, rolling.Points, 25)
	require.Equal(t, 2.0, rolling.Points[0].Costs.OperationalCost)
	require.Zero(t, rolling.Points[len(rolling.Points)-1].Costs.OperationalCost)

	// A provider-supplied USD amount is usable even when the CNY report lacked its rate.
	_, err = client.ExecContext(ctx, `INSERT INTO upstream_operational_cost_entries
		(attempt_id, round_id, occurred_at, source, request_id, provider, status, reason, currency, base_cost, usage)
		VALUES ('exa-usd', 'round', $1, 'external_search_test', 'usd-only', 'exa',
		        'unknown', 'missing_conversion', 'USD', 0.125, '{"complete": true}')`, at)
	require.NoError(t, err)
	usageFilter.RequestID = "usd-only"
	usdOnly, err := usage.GetStatsWithFilters(ctx, usageFilter)
	require.NoError(t, err)
	require.Equal(t, 0.125, usdOnly.AccountCostBreakdown.USD.OperationalCost)

	// Legacy reporting still needs to scan a bucket containing ordinary usage.
	_, err = client.ExecContext(ctx, `UPDATE upstream_operational_cost_coverage SET reports_enabled = false WHERE id = 1`)
	require.NoError(t, err)
	card, err = upstream.GetUpstreamDashboardDetail(ctx, config.ID, filter)
	require.NoError(t, err)
	require.Len(t, card.Trend, 1)
	_, err = client.ExecContext(ctx, `UPDATE upstream_operational_cost_coverage SET reports_enabled = true WHERE id = 1`)
	require.NoError(t, err)

	// The historical DeepSeek alias recovers only rows with sufficient evidence.
	peak := time.Date(2026, 11, 30, 1, 0, 0, 0, time.UTC)
	_, err = client.ExecContext(ctx, `INSERT INTO upstream_operational_cost_entries
		(attempt_id, round_id, occurred_at, source, upstream_config_id, upstream_key_id, account_id,
		 provider, model, protocol, status, reason, http_status, currency, to_cny_rate, account_rate_multiplier, usage)
		VALUES ('legacy-flash', 'legacy', $1, 'confidence_probe', $2, $3, $4,
		        'deepseek', 'deepseek-v4.1-flash', 'chat_completions', 'unknown', 'missing_price', 200, 'CNY', 1, 0.3,
		        '{"complete":true,"tokens":{"InputTokens":1000,"OutputTokens":500,"CacheReadTokens":1000}}'),
		       ('failed-403', 'legacy', $1, 'health_probe', $2, $3, $4,
		        'deepseek', 'deepseek-v4.1-flash', 'chat_completions', 'unknown', 'usage_incomplete', 403, 'CNY', 1, 0.3, '{}'),
		       ('failed-502', 'legacy', $1, 'health_probe', $2, $3, $4,
		        'deepseek', 'deepseek-v4.1-flash', 'chat_completions', 'unknown', 'usage_incomplete', 502, 'CNY', 1, 0.3, '{}'),
		       ('failed-503', 'legacy', $1, 'health_probe', $2, $3, $4,
		        'deepseek', 'deepseek-v4.1-flash', 'chat_completions', 'unknown', 'usage_incomplete', 503, 'CNY', 1, 0.3, '{}')`,
		peak, config.ID, upstreamKey.ID, account.ID)
	require.NoError(t, err)
	peakEnd := peak.Add(time.Hour)
	expected := 0.0002718 // Flash peak price times the account's 0.3 multiplier.
	legacyCard, err := upstream.GetUpstreamDashboardDetail(ctx, config.ID, service.UpstreamDashboardFilter{
		Window: service.UpstreamDashboardWindow1h, Now: peakEnd,
	})
	require.NoError(t, err)
	require.Equal(t, expected, legacyCard.Costs.OperationalCost)
	require.Equal(t, expected, legacyCard.Trend[0].Costs.TotalCost)
	require.Len(t, legacyCard.RecentOperationalCosts, 4)
	require.Equal(t, "estimated", legacyCard.RecentOperationalCosts[0].Status)
	require.Equal(t, expected, *legacyCard.RecentOperationalCosts[0].CostCNY)
	for _, item := range legacyCard.RecentOperationalCosts[1:] {
		require.Equal(t, "no_charge", item.Status)
		require.Equal(t, "usage_incomplete", item.Reason)
		require.Zero(t, *item.CostCNY)
	}
	legacyStats, err := usage.GetStatsWithFilters(ctx, UsageLogFilters{
		StartTime: &peak, EndTime: &peakEnd, IncludeAccountCostBreakdown: true,
	})
	require.NoError(t, err)
	require.Equal(t, expected, legacyStats.AccountCostBreakdown.USD.OperationalCost)
	legacyTrend, err := QueryUpstreamUsageTrend(ctx, client, usagestats.UpstreamUsageTrendQuery{
		UpstreamConfigID: &config.ID, Now: peakEnd,
	})
	require.NoError(t, err)
	require.Equal(t, "USD", legacyTrend.Currency)
	require.Equal(t, expected, legacyTrend.Points[len(legacyTrend.Points)-1].Costs.TotalCost)
	stored, err := client.QueryContext(ctx, `SELECT status, cost_cny IS NULL FROM upstream_operational_cost_entries WHERE attempt_id = 'legacy-flash'`)
	require.NoError(t, err)
	defer stored.Close()
	require.True(t, stored.Next())
	var state string
	var unchanged bool
	require.NoError(t, stored.Scan(&state, &unchanged))
	require.Equal(t, "unknown", state)
	require.True(t, unchanged)
}
