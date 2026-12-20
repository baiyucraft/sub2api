package admin

import (
	"github.com/Wei-Shaw/sub2api/internal/pkg/response"
	"github.com/gin-gonic/gin"
)

func (h *SettingHandler) GetRegistrationIPBlacklist(c *gin.Context) {
	list, err := h.settingService.GetRegistrationIPBlacklist(c.Request.Context())
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, list)
}

func (h *SettingHandler) ImportRegistrationIPs(c *gin.Context) {
	var req struct {
		Text string `json:"text" binding:"required"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		response.BadRequest(c, "A text field is required.")
		return
	}
	result, err := h.settingService.ImportRegistrationIPs(c.Request.Context(), req.Text)
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, result)
}

func (h *SettingHandler) RemoveRegistrationIP(c *gin.Context) {
	var req struct {
		Entry string `json:"entry" binding:"required"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		response.BadRequest(c, "An entry field is required.")
		return
	}
	result, err := h.settingService.RemoveRegistrationIP(c.Request.Context(), req.Entry)
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, result)
}
