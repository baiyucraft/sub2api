package admin

import (
	"github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
)

// Never copy the surrounding extra map or runtime observations into audit metadata.
func auditAdaptiveConcurrency(c *gin.Context, extra map[string]any) {
	if enabled, start, ok := service.AdaptiveConcurrencyValues(extra); ok {
		middleware.SetAuditExtra(c, gin.H{"adaptive_concurrency_enabled": enabled, "adaptive_concurrency_start": start})
	}
}

func auditAdaptiveSettings(c *gin.Context, cfg *service.AdaptiveSchedulingSettings) {
	if cfg != nil {
		middleware.SetAuditExtra(c, gin.H{"adaptive_scheduling_enabled": cfg.Enabled, "low_rate_first": cfg.LowRateFirst, "adaptive_concurrency_enabled": cfg.AdaptiveConcurrency})
	}
}

func auditGroupLowRateFirst(c *gin.Context, input service.GroupSchedulingProtectionPolicyInput) {
	if input.ClearLowRateFirst {
		middleware.SetAuditExtra(c, gin.H{"low_rate_first_inherit": true})
	} else if input.LowRateFirst != nil {
		middleware.SetAuditExtra(c, gin.H{"low_rate_first": *input.LowRateFirst})
	}
}
