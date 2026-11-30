//go:build integration

package repository

import "testing"

func TestUpstreamCostReportingProbeAndBusinessAttribution(t *testing.T) {
	testUpstreamCostReportingProbeAndBusinessAttribution(t, testEntTx(t))
}
