package admin

// InvalidateDashboardQueryCaches clears dashboard and usage snapshots whose
// account-cost totals can include the extra-cost ledger.
func InvalidateDashboardQueryCaches() {
	for _, cache := range []*snapshotCache{
		usageStatsCache,
		dashboardTrendCache,
		dashboardModelStatsCache,
		dashboardGroupStatsCache,
		dashboardUsersTrendCache,
		dashboardAPIKeysTrendCache,
		dashboardSnapshotV2Cache,
		dashboardSnapshotV2ReportCache,
		usageStatsReportCache,
		dashboardStatsReportCache,
		dashboardModelsReportCache,
		dashboardUsersTrendReportCache,
		dashboardUsersRankingReportCache,
		dashboardBatchUsersUsageReportCache,
		dashboardUsersRankingCache,
		dashboardBatchUsersUsageCache,
		dashboardBatchAPIKeysUsageCache,
		upstreamDashboardListCache,
		upstreamDashboardDetailCache,
	} {
		cache.Clear()
	}
}
