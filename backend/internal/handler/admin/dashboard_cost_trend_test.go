package admin

import (
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/pkg/usagestats"
	"github.com/stretchr/testify/require"
)

func TestDashboardTrendPreservesDailyExtraCostsWithoutUsage(t *testing.T) {
	usage := []usagestats.TrendDataPoint{{Date: "2026-07-10", AccountCost: 7}}
	operational := []usagestats.TrendDataPoint{{
		Date: "2026-07-12", UpstreamCosts: &usagestats.UpstreamCostBreakdown{OperationalCost: 2},
	}}
	extraCosts := map[string]float64{"2026-07-10": 1, "2026-07-11": 3}

	daily := mergeTrendCosts(usage, operational, extraCosts)
	require.Len(t, daily, 3)
	require.Equal(t, 8.0, daily[0].AccountCost)
	require.Equal(t, 1.0, daily[0].ExtraCost)
	require.Equal(t, "2026-07-11", daily[1].Date)
	require.Equal(t, 3.0, daily[1].AccountCost)
	require.Equal(t, 3.0, daily[1].ExtraCost)
	require.Equal(t, 2.0, daily[2].UpstreamCosts.OperationalCost)
	require.Zero(t, daily[2].AccountCost)
	require.Equal(t, 7.0, usage[0].AccountCost)
}
