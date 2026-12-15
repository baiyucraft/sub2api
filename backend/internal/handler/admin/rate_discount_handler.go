package admin

import (
	"errors"

	"github.com/Wei-Shaw/sub2api/internal/pkg/response"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
)

func (h *SettingHandler) GetRateDiscountSettings(c *gin.Context) {
	if h.dailyActivityService == nil {
		response.Error(c, 503, "rate discount service is unavailable")
		return
	}
	settings, err := h.dailyActivityService.RateDiscountSettings(c.Request.Context())
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, settings)
}

func (h *SettingHandler) UpdateRateDiscountSettings(c *gin.Context) {
	if h.dailyActivityService == nil {
		response.Error(c, 503, "rate discount service is unavailable")
		return
	}
	var req service.RateDiscountSettingsInput
	if err := c.ShouldBindJSON(&req); err != nil {
		response.BadRequest(c, "Invalid request: "+err.Error())
		return
	}
	if err := service.ValidateRateDiscountTiers(req.Tiers); err != nil {
		response.BadRequest(c, err.Error())
		return
	}
	settings, err := h.dailyActivityService.SaveRateDiscountSettings(c.Request.Context(), req)
	if errors.Is(err, service.ErrRateDiscountVersionConflict) {
		response.Error(c, 409, err.Error())
		return
	}
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, settings)
}
