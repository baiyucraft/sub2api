package admin

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strconv"
	"strings"

	"github.com/Wei-Shaw/sub2api/internal/pkg/response"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
)

type upstreamProbeModelsRequest struct {
	Models map[string]string `json:"models"`
}

type upstreamManagementSettingsRequest struct {
	AdaptiveScheduling            json.RawMessage                          `json:"adaptive_scheduling"`
	SchedulingProtectionPlatforms *[]string                                `json:"scheduling_protection_platforms"`
	SchedulingPriority            *string                                  `json:"scheduling_priority"`
	CacheGuard                    json.RawMessage                          `json:"cache_guard"`
	TTFTGuard                     *service.OpenAITTFTGuardSettings         `json:"ttft_guard"`
	ProbeModels                   *service.UpstreamProbeModels             `json:"probe_models"`
	ProbeIntervalSeconds          *int                                     `json:"probe_interval_seconds"`
	ProbeIntervalsByPlatform      map[string]int                           `json:"probe_interval_seconds_by_platform"`
	ProbeGuard                    *service.UpstreamProbeGuardSettings      `json:"probe_guard"`
	ModelAliasRules               map[string]string                        `json:"model_alias_rules"`
	ConfidenceProbeTimeoutSeconds *int                                     `json:"confidence_probe_timeout_seconds"`
	ConfidenceProbe               *service.UpstreamConfidenceProbeSettings `json:"confidence_probe"`
	PoolModeRetryStatusCodes      *[]int                                   `json:"pool_mode_retry_status_codes"`
}

func decodeUpstreamCacheGuardSettings(raw json.RawMessage) (*service.UpstreamCacheGuardSettings, error) {
	if len(raw) == 0 || string(raw) == "null" {
		return nil, nil
	}
	var settings service.UpstreamCacheGuardSettings
	if err := json.Unmarshal(raw, &settings); err != nil {
		return nil, err
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		return nil, err
	}
	if value, ok := fields["recovery_min_sessions"]; ok {
		var sessions int
		if err := json.Unmarshal(value, &sessions); err != nil || sessions < 1 || sessions > 100 {
			return nil, fmt.Errorf("recovery_min_sessions must be an integer between 1 and 100")
		}
		settings.RecoveryMinSessions = sessions
	}
	return &settings, nil
}

func (h *UpstreamConfigHandler) ListUpstreamHealthHistories(ctx context.Context, keyIDs []int64, limit int) (map[int64][]service.UpstreamHealthObservation, error) {
	return h.service.ListUpstreamHealthHistories(ctx, keyIDs, limit)
}

func (h *UpstreamConfigHandler) GetUpstreamHealthConfidence(ctx context.Context, keyID int64) (service.UpstreamHealthConfidenceSummary, error) {
	return h.service.GetUpstreamHealthConfidence(ctx, keyID)
}

func (h *UpstreamConfigHandler) upstreamHealthAdminResponse(ctx context.Context, item service.UpstreamHealthSnapshot, limit int) (gin.H, error) {
	histories, err := h.service.ListUpstreamHealthHistories(ctx, []int64{item.KeyID}, limit)
	if err != nil {
		return nil, err
	}
	if confidence, confidenceErr := h.service.GetUpstreamHealthConfidence(ctx, item.KeyID); confidenceErr == nil {
		item = service.MergeUpstreamHealthConfidence(item, confidence)
	}
	return gin.H{
		"key_id": item.KeyID, "status": item.Status, "observation_enabled": item.ObservationEnabled,
		"reason": item.Reason, "last_probe_at": item.LastProbeAt, "last_probe_status": item.LastProbeStatus,
		"last_evidence_at": item.LastEvidenceAt, "last_traffic_status": item.LastTrafficStatus,
		"consecutive_failures": item.ConsecutiveFails, "recovery_samples": item.RecoverySamples,
		"recovery_samples_required": item.RecoverySamplesRequired, "last_failure_source": item.LastFailureSource,
		"last_failure_class": item.LastFailureClass, "suspension_source": item.SuspensionSource, "updated_at": item.UpdatedAt,
		"history":              histories[item.KeyID],
		"confidence_score_24h": item.ConfidenceScore24h, "confidence_score_7d": item.ConfidenceScore7d,
		"confidence_sample_count_24h": item.ConfidenceSampleCount24h, "confidence_sample_count_7d": item.ConfidenceSampleCount7d,
		"confidence_last_score": item.ConfidenceLastScore, "confidence_last_probe_at": item.ConfidenceLastProbeAt,
		"confidence_status": item.ConfidenceStatus, "confidence_requested_effort": item.ConfidenceRequestedEffort,
		"confidence_reasoning_tokens": item.ConfidenceReasoningTokens, "confidence_breakdown": item.ConfidenceBreakdown,
		"confidence_prompt_version": item.ConfidencePromptVersion, "confidence_evidence": item.ConfidenceEvidence,
		"confidence_summary":       item.ConfidenceSummary,
		"confidence_attempted_24h": item.ConfidenceAttempted24h, "confidence_attempted_7d": item.ConfidenceAttempted7d,
		"confidence_valid_completed_24h": item.ConfidenceValidCompleted24h, "confidence_valid_completed_7d": item.ConfidenceValidCompleted7d,
		"confidence_current_success_24h": item.ConfidenceCurrentSuccess24h, "confidence_current_success_7d": item.ConfidenceCurrentSuccess7d,
		"confidence_mixed_24h": item.ConfidenceMixed24h, "confidence_mixed_7d": item.ConfidenceMixed7d,
		"confidence_unsuccessful_24h": item.ConfidenceUnsuccessful24h, "confidence_unsuccessful_7d": item.ConfidenceUnsuccessful7d,
		"confidence_network_error_24h": item.ConfidenceNetworkError24h, "confidence_network_error_7d": item.ConfidenceNetworkError7d,
		"confidence_coverage_hard_anomaly_24h": item.ConfidenceCoverageHardAnomaly24h, "confidence_coverage_hard_anomaly_7d": item.ConfidenceCoverageHardAnomaly7d,
		"confidence_output_rewrite_24h": item.ConfidenceOutputRewrite24h, "confidence_output_rewrite_7d": item.ConfidenceOutputRewrite7d,
	}, nil
}

func (h *AccountHandler) ListUpstreamManagement(c *gin.Context) {
	q := c.Request.URL.Query()
	q.Set("scope", string(service.AccountListScopeUpstream))
	c.Request.URL.RawQuery = q.Encode()
	h.List(c)
}

func (h *UpstreamConfigHandler) GetUpstreamProbeModels(c *gin.Context) {
	models, err := h.service.GetProbeModels(c.Request.Context())
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, gin.H{"models": models.AsMap()})
}

func (h *UpstreamConfigHandler) PutUpstreamProbeModels(c *gin.Context) {
	var req upstreamProbeModelsRequest
	if err := c.ShouldBindJSON(&req); err != nil || req.Models == nil {
		response.BadRequest(c, "models is required")
		return
	}
	models := service.UpstreamProbeModelsFromMap(req.Models)
	if err := h.service.SetProbeModels(c.Request.Context(), models); err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, gin.H{"models": models.AsMap()})
}

func (h *UpstreamConfigHandler) GetUpstreamManagementSettings(c *gin.Context) {
	settings, err := h.service.GetManagementSettings(c.Request.Context())
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, settings)
}

func (h *UpstreamConfigHandler) PutUpstreamManagementSettings(c *gin.Context) {
	var req upstreamManagementSettingsRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		response.BadRequest(c, "invalid upstream management settings: "+err.Error())
		return
	}
	var confidenceTimeout int
	if req.ConfidenceProbeTimeoutSeconds != nil {
		confidenceTimeout = *req.ConfidenceProbeTimeoutSeconds
		if err := service.ValidateUpstreamConfidenceProbeTimeoutSeconds(confidenceTimeout); err != nil {
			response.ErrorFrom(c, err)
			return
		}
	}
	cacheGuard, cacheErr := decodeUpstreamCacheGuardSettings(req.CacheGuard)
	if cacheErr != nil {
		response.BadRequest(c, cacheErr.Error())
		return
	}
	currentSettings, err := h.service.GetManagementSettings(c.Request.Context())
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	probeGuard := currentSettings.ProbeGuard
	modelAliasRules := req.ModelAliasRules
	if req.ProbeGuard != nil {
		probeGuard = *req.ProbeGuard
	}
	if modelAliasRules == nil {
		modelAliasRules = currentSettings.ModelAliasRules
	}
	probeModels := currentSettings.ProbeModels
	if req.ProbeModels != nil {
		probeModels = *req.ProbeModels
	}
	ttftGuard := currentSettings.TTFTGuard
	if req.TTFTGuard != nil {
		ttftGuard = *req.TTFTGuard
	}
	probeInterval := currentSettings.ProbeIntervalSeconds
	if req.ProbeIntervalSeconds != nil {
		probeInterval = *req.ProbeIntervalSeconds
	}
	confidenceProbe := currentSettings.ConfidenceProbe
	if req.ConfidenceProbe != nil {
		confidenceProbe = *req.ConfidenceProbe
	}
	// The form includes the current model when saving other probe settings.
	confidenceProbe.ModelSelectionVersion = currentSettings.ConfidenceProbe.ModelSelectionVersion
	if strings.TrimSpace(probeModels.OpenAI) != strings.TrimSpace(currentSettings.ProbeModels.OpenAI) {
		confidenceProbe.ModelSelectionVersion = 1
	} else if currentSettings.ConfidenceProbe.ModelSelectionVersion == 0 && currentSettings.ConfidenceProbe.Enabled {
		// Preserve the rollback setting that kept this legacy selection pinned.
		confidenceProbe.Enabled = true
	}
	priority := currentSettings.SchedulingPriority
	if req.SchedulingPriority != nil {
		priority = *req.SchedulingPriority
	}
	settings := service.UpstreamManagementSettings{
		SchedulingPriority: priority, CacheGuard: cacheGuard, TTFTGuard: ttftGuard,
		ProbeModels: probeModels, ProbeIntervalSeconds: probeInterval, ProbeIntervalsByPlatform: req.ProbeIntervalsByPlatform,
		ProbeGuard: probeGuard, ModelAliasRules: modelAliasRules,
		ConfidenceProbeTimeoutSeconds: confidenceTimeout, ConfidenceProbe: confidenceProbe,
	}
	if req.SchedulingProtectionPlatforms != nil {
		settings.SchedulingProtectionPlatforms = append([]string{}, (*req.SchedulingProtectionPlatforms)...)
	}
	if settings.ProbeIntervalSeconds == 0 {
		settings.ProbeIntervalSeconds = service.DefaultUpstreamProbeIntervalSeconds
	}
	var setErr error
	// The probe-settings alias shares this handler but must never trigger an
	// account credential overwrite. Retry status codes belong to the ordinary
	// upstream-management settings action only.
	if strings.HasSuffix(c.Request.URL.Path, "/probe-settings") {
		req.PoolModeRetryStatusCodes = nil
		settings.CacheGuard = nil
		settings.SchedulingProtectionPlatforms = nil
	} else if len(req.AdaptiveScheduling) > 0 {
		adaptive, err := service.DecodeAdaptiveSettings(req.AdaptiveScheduling, service.EffectiveAdaptiveSettings(&currentSettings))
		if err != nil {
			response.ErrorFrom(c, err)
			return
		}
		settings.AdaptiveScheduling = &adaptive
	}
	if req.PoolModeRetryStatusCodes != nil {
		setErr = h.service.SetManagementSettingsWithRetryStatusCodes(c.Request.Context(), settings, req.PoolModeRetryStatusCodes)
	} else {
		setErr = h.service.SetManagementSettings(c.Request.Context(), settings)
	}
	if setErr != nil {
		response.ErrorFrom(c, setErr)
		return
	}
	auditAdaptiveSettings(c, settings.AdaptiveScheduling)
	saved, err := h.service.GetManagementSettings(c.Request.Context())
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, saved)
}

func (h *UpstreamConfigHandler) GetUpstreamProbeModelCandidates(c *gin.Context) {
	candidates, err := h.service.GetProbeModelCandidates(c.Request.Context())
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	platforms := h.service.GetProbePlatformCatalog()
	response.Success(c, gin.H{"candidates": candidates, "platforms": platforms})
}

func parseUpstreamManagementKeyID(c *gin.Context) (int64, bool) {
	id, err := strconv.ParseInt(c.Param("id"), 10, 64)
	if err != nil || id <= 0 {
		response.Error(c, http.StatusBadRequest, "invalid upstream key id")
		return 0, false
	}
	return id, true
}

func (h *UpstreamConfigHandler) SetKeyObservationAdmin(c *gin.Context) {
	id, ok := parseUpstreamManagementKeyID(c)
	if !ok {
		return
	}
	var req struct {
		Enabled *bool `json:"enabled"`
	}
	if err := c.ShouldBindJSON(&req); err != nil || req.Enabled == nil {
		response.BadRequest(c, "enabled is required")
		return
	}
	item, err := h.service.SetKeyObservation(c.Request.Context(), id, *req.Enabled)
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	payload, err := h.upstreamHealthAdminResponse(c.Request.Context(), item, service.UpstreamHealthListHistoryLimit)
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, payload)
}

func (h *UpstreamConfigHandler) ProbeKeyAdmin(c *gin.Context) {
	id, ok := parseUpstreamManagementKeyID(c)
	if !ok {
		return
	}
	item, err := h.service.ProbeKey(c.Request.Context(), id)
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	payload, err := h.upstreamHealthAdminResponse(c.Request.Context(), item, service.UpstreamHealthListHistoryLimit)
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, payload)
}

func (h *UpstreamConfigHandler) ListKeyEventsAdmin(c *gin.Context) {
	id, ok := parseUpstreamManagementKeyID(c)
	if !ok {
		return
	}
	key, err := h.service.GetKeyByID(c.Request.Context(), id)
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	if key == nil {
		response.ErrorFrom(c, service.ErrUpstreamKeyNotFound)
		return
	}
	limit := 50
	offset := 0
	if raw := strings.TrimSpace(c.Query("limit")); raw != "" {
		if parsed, parseErr := strconv.Atoi(raw); parseErr == nil {
			limit = parsed
		}
	}
	if raw := strings.TrimSpace(c.Query("offset")); raw != "" {
		if parsed, parseErr := strconv.Atoi(raw); parseErr == nil {
			offset = parsed
		}
	}
	items, total, err := h.service.ListKeyEvents(c.Request.Context(), key.UpstreamConfigID, id, limit, offset)
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	histories, err := h.service.ListUpstreamHealthHistories(c.Request.Context(), []int64{id}, service.UpstreamHealthHistoryLimit)
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, gin.H{"items": items, "total": total, "limit": limit, "offset": offset, "health_history": histories[id]})
}

func (h *UpstreamConfigHandler) GetKeyHealthTrendAdmin(c *gin.Context) {
	id, ok := parseUpstreamManagementKeyID(c)
	if !ok {
		return
	}
	trend, err := h.service.GetUpstreamHealthTrend(c.Request.Context(), id, c.Query("range"))
	if err != nil {
		response.ErrorFrom(c, err)
		return
	}
	response.Success(c, trend)
}
