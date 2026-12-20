package middleware

import (
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

func TestAuditExtraAdaptiveSchedulingOnlyAllowsScalars(t *testing.T) {
	c, _ := gin.CreateTestContext(httptest.NewRecorder())
	SetAuditExtra(c, map[string]any{
		"adaptive_concurrency_enabled": false, "adaptive_concurrency_start": 0,
		"adaptive_concurrency": map[string]any{"enabled": true}, "extra": "ignored",
		"adaptive_scheduling_enabled": []string{"ignored"}, "low_rate_first": false,
	})
	require.Equal(t, map[string]any{
		"adaptive_concurrency_enabled": false, "adaptive_concurrency_start": 0,
		"low_rate_first": false,
	}, c.GetStringMap(auditCtxKeyExtra))
}
