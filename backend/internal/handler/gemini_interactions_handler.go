package handler

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"

	pkghttputil "github.com/Wei-Shaw/sub2api/internal/pkg/httputil"
	"github.com/Wei-Shaw/sub2api/internal/pkg/ip"
	"github.com/Wei-Shaw/sub2api/internal/pkg/logger"
	"github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/tidwall/gjson"
	"go.uber.org/zap"
)

// GeminiV1BetaInteractions proxies Gemini Interactions API requests:
// POST /v1beta/interactions
func (h *GatewayHandler) GeminiV1BetaInteractions(c *gin.Context) {
	apiKey, ok := middleware.GetAPIKeyFromContext(c)
	if !ok || apiKey == nil {
		googleError(c, http.StatusUnauthorized, "Invalid API key")
		return
	}
	authSubject, ok := middleware.GetAuthSubjectFromContext(c)
	if !ok {
		googleError(c, http.StatusInternalServerError, "User context not found")
		return
	}
	reqLog := requestLogger(
		c,
		"handler.gemini_v1beta.interactions",
		zap.Int64("user_id", authSubject.UserID),
		zap.Int64("api_key_id", apiKey.ID),
		zap.Any("group_id", apiKey.GroupID),
	)

	if middleware.HasForcePlatform(c) {
		forcePlatform, _ := middleware.GetForcePlatformFromContext(c)
		if forcePlatform != service.PlatformGemini {
			googleError(c, http.StatusBadRequest, "Interactions API is only supported for gemini platform")
			return
		}
	} else if effectiveAPIKeyPlatform(c, apiKey) != service.PlatformGemini {
		googleError(c, http.StatusBadRequest, "API key group platform is not gemini")
		return
	}

	body, err := pkghttputil.ReadRequestBodyWithPrealloc(c.Request)
	if err != nil {
		if handleRequestBodyReadError(c, reqLog, err) {
			return
		}
		status, message := requestBodyReadFailure(reqLog, c.Request, err)
		googleErrorWithType(c, status, "invalid_request_error", "", message)
		return
	}
	if len(body) == 0 {
		googleError(c, http.StatusBadRequest, "Request body is empty")
		return
	}
	if !gjson.ValidBytes(body) {
		googleError(c, http.StatusBadRequest, "Invalid JSON request body")
		return
	}

	modelName := strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(gjson.GetBytes(body, "model").String()), "models/"))
	if modelName == "" {
		googleError(c, http.StatusBadRequest, "Missing model in request body")
		return
	}
	if !service.IsSafeGeminiModelPathSegment(modelName) {
		googleError(c, http.StatusBadRequest, "Invalid model in request body")
		return
	}
	urlModel := modelName
	if resolvedModel, ok := service.ResolvedUpstreamModelFromContext(c.Request.Context()); ok && strings.TrimSpace(resolvedModel) != "" {
		modelName = strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(resolvedModel), "models/"))
	}

	stream := gjson.GetBytes(body, "stream").Bool()
	reqLog = reqLog.With(zap.String("model", modelName), zap.Bool("stream", stream))

	setOpsRequestContext(c, modelName, stream)
	setOpsEndpointContext(c, "", int16(service.RequestTypeFromLegacy(stream, false)))
	c.Request = c.Request.WithContext(service.WithGatewayInputTokenEstimate(c.Request.Context(), service.EstimateGatewayInputTokens(body, "gemini_interactions")))
	pricingCtx, pricingAt := service.WithGatewayTokenRequestPricing(c.Request.Context())
	billingKey := service.ChannelCustomizationBillingAPIKey(pricingCtx, apiKey)
	pricingCtx = service.WithGatewayTokenRequestBillingGroup(pricingCtx, billingKey.Group)
	routeCtx, route := h.resolveGatewayChannelRoute(pricingCtx, apiKey, modelName)
	routingGroupID := route.groupID(apiKey)
	c.Request = c.Request.WithContext(routeCtx)
	channelMapping := route.mapping
	reqModel := modelName
	if geminiImageGenerationRejected(c, apiKey, body, urlModel, reqModel, channelMapping.MappedModel) {
		googleError(c, http.StatusBadRequest, service.ImageGenerationPermissionMessage())
		return
	}

	if decision := h.checkSecurityAudit(c, reqLog, apiKey, authSubject, service.ContentModerationProtocolGemini, reqModel, body); decision != nil && !decision.AllowNextStage {
		googleSecurityAuditError(c, decision)
		return
	}

	if channelMapping.Mapped {
		modelName = channelMapping.MappedModel
	}

	subscription, _ := middleware.GetSubscriptionFromContext(c)
	subscription = service.ChannelCustomizationBillingSubscription(c.Request.Context(), subscription)
	geminiConcurrency := NewConcurrencyHelper(h.concurrencyHelper.concurrencyService, SSEPingFormatNone, 0)
	streamStarted := false
	if h.errorPassthroughService != nil {
		service.BindErrorPassthroughService(c, h.errorPassthroughService)
	}
	userReleaseFunc, err := geminiConcurrency.AcquireUserSlotWithWait(c, authSubject.UserID, authSubject.Concurrency, stream, &streamStarted)
	if err != nil {
		reqLog.Warn("gemini.interactions.user_slot_acquire_failed", zap.Error(err))
		googleConcurrencyError(c, err, "user")
		return
	}
	userReleaseFunc = wrapReleaseOnDone(c.Request.Context(), userReleaseFunc)
	if userReleaseFunc != nil {
		defer userReleaseFunc()
	}

	if err := checkBillingEligibilityForRequest(c, h.billingCacheService, billingKey, subscription, service.QuotaPlatform(c.Request.Context(), billingKey)); err != nil {
		reqLog.Info("gemini.interactions.billing_eligibility_check_failed", zap.Error(err))
		status, code, message, retryAfter := billingErrorDetails(err)
		if retryAfter > 0 {
			c.Header("Retry-After", strconv.Itoa(retryAfter))
		}
		googleErrorWithType(c, status, code, "", message)
		return
	}

	estimate := tokenInflightEstimate(reqModel, body)
	if service.IsGeminiImageGenerationIntent(body, urlModel, reqModel, modelName) {
		estimate.Kind = service.InflightEstimateImage
	}
	inflightRelease, err := reserveInflightBalance(c, h.billingCacheService, h.gatewayService, billingKey, subscription, estimate)
	if err != nil {
		reqLog.Info("gemini.interactions.inflight_reservation_rejected", zap.Error(err))
		status, code, message, retryAfter := billingErrorDetails(err)
		if retryAfter > 0 {
			c.Header("Retry-After", strconv.Itoa(retryAfter))
		}
		googleErrorWithType(c, status, code, "", message)
		return
	}
	defer inflightRelease()

	sessionKey := buildGeminiInteractionSessionKey(apiKey.ID, reqModel, body)
	var sessionBoundAccountID int64
	if sessionKey != "" {
		sessionBoundAccountID, _ = h.gatewayService.GetCachedSessionAccountID(c.Request.Context(), routingGroupID, sessionKey)
		if sessionBoundAccountID > 0 {
			prefetchedGroupID := int64(0)
			if routingGroupID != nil {
				prefetchedGroupID = *routingGroupID
			}
			ctx := service.WithPrefetchedStickySession(c.Request.Context(), sessionBoundAccountID, prefetchedGroupID, h.metadataBridgeEnabled())
			c.Request = c.Request.WithContext(ctx)
		}
	}

	hasBoundSession := sessionKey != "" && sessionBoundAccountID > 0
	maxAccountSwitches := h.maxAccountSwitchesGemini
	fs := NewFailoverState(maxAccountSwitches, hasBoundSession)
	fs.SetBoundAccountID(sessionBoundAccountID)
	stickyGuard := newStickySessionRollbackGuard(h.gatewayService, sessionKey)
	defer func() {
		stickyGuard.RollbackIfUnserved(c.Request.Context(), reqLog)
	}()
	skippedIncompatible := false

	for {
		selection, err := h.gatewayService.SelectAccountWithLoadAwareness(c.Request.Context(), routingGroupID, sessionKey, modelName, fs.FailedAccountIDs, "", authSubject.UserID)
		if err != nil {
			if failoverClientGone(c) {
				reqLog.Info("gemini.interactions.account_select_aborted_client_disconnected", zap.Error(err))
				return
			}
			if len(fs.FailedAccountIDs) == 0 {
				cls := route.classifyNoAccount(c, h.gatewayService, apiKey, reqModel, service.PlatformGemini)
				if !cls.ModelNotFound {
					markOpsRoutingCapacityLimitedIfNoAvailable(c, err)
				}
				message := cls.Message
				if !cls.ModelNotFound {
					message = "No available Gemini accounts: " + err.Error()
				}
				googleError(c, cls.Status, message)
				return
			}
			if fs.LastFailoverErr == nil && skippedIncompatible {
				googleError(c, http.StatusBadRequest, "No compatible Gemini accounts available for Interactions API")
				return
			}
			action := fs.HandleSelectionExhausted(c.Request.Context())
			switch action {
			case FailoverContinue:
				ctx := service.WithSingleAccountRetry(c.Request.Context(), true, h.metadataBridgeEnabled())
				c.Request = c.Request.WithContext(ctx)
				continue
			case FailoverCanceled:
				failoverClientGone(c)
				return
			default:
				h.handleGeminiFailoverExhausted(c, fs.LastFailoverErr)
				return
			}
		}

		account := selection.Account
		stickyGuard.RecordSelection(routingGroupID, selection)
		if !service.IsGeminiInteractionsSupportedAccount(account) {
			if selection.Acquired && selection.ReleaseFunc != nil {
				selection.ReleaseFunc()
			}
			stickyGuard.MarkAccountCleared(routingGroupID, account.ID)
			fs.FailedAccountIDs[account.ID] = struct{}{}
			skippedIncompatible = true
			continue
		}
		if rejectSelectedAccountIfModerated(c, account.ID, selectionReleaseFunc(selection), googleSecurityAuditError) {
			return
		}
		setOpsSelectedAccount(c, account.ID, account.Platform)

		accountReleaseFunc := selection.ReleaseFunc
		if !selection.Acquired {
			if selection.WaitPlan == nil {
				markOpsRoutingCapacityLimited(c)
				googleError(c, http.StatusServiceUnavailable, "No available Gemini accounts")
				return
			}
			accountWaitCounted := false
			canWait, err := geminiConcurrency.IncrementAccountWaitCountForAccount(c.Request.Context(), account, selection.WaitPlan.MaxWaiting)
			if err != nil {
				reqLog.Warn("gemini.interactions.account_wait_counter_increment_failed", zap.Int64("account_id", account.ID), zap.Error(err))
			} else if !canWait {
				googleError(c, http.StatusTooManyRequests, "Too many pending requests, please retry later")
				return
			}
			if err == nil && canWait {
				accountWaitCounted = true
			}
			defer func() {
				if accountWaitCounted {
					geminiConcurrency.DecrementAccountWaitCountForAccount(c.Request.Context(), account)
				}
			}()

			accountReleaseFunc, err = geminiConcurrency.AcquireAccountSlotWithWaitTimeoutForAccount(c, account,
				selection.WaitPlan.Timeout,
				stream,
				&streamStarted,
			)
			if err != nil {
				reqLog.Warn("gemini.interactions.account_slot_acquire_failed", zap.Int64("account_id", account.ID), zap.Error(err))
				googleConcurrencyError(c, err, "account")
				return
			}
			if accountWaitCounted {
				geminiConcurrency.DecrementAccountWaitCountForAccount(c.Request.Context(), account)
				accountWaitCounted = false
			}
		}

		admissionCtx := service.ContextWithSelectionProfitGate(c.Request.Context(), selection)
		latest, vetoed, reason := h.gatewayService.GatewayProfitControlVetoLatest(admissionCtx, account)
		if vetoed {
			if accountReleaseFunc != nil {
				accountReleaseFunc()
			}
			reqLog.Debug("gemini.interactions.account_slot_profit_vetoed", zap.Int64("account_id", account.ID), zap.String("reason", reason))
			if fs.RecordProfitVeto(account.ID) == FailoverExhausted {
				markOpsRoutingCapacityLimited(c)
				googleError(c, http.StatusServiceUnavailable, profitVetoExhaustedMessage)
				return
			}
			continue
		}
		account = latest
		selection.Account = latest
		if selection.SchedulingProtectionBindingDeferred() {
			admissionCtx = h.gatewayService.WithGatewaySchedulingProtectionMigration(admissionCtx, routingGroupID, sessionKey, selection)
		} else if selection.RequiresStickyAdmissionBinding() || (!selection.Acquired && !selection.AdaptiveTemporary()) {
			bound, err := h.gatewayService.BindStickySessionAfterProfitAdmissionStatus(admissionCtx, routingGroupID, sessionKey, account.ID)
			if err != nil {
				reqLog.Warn("gemini.interactions.bind_sticky_session_failed", zap.Int64("account_id", account.ID), zap.Error(err))
			} else {
				stickyGuard.RecordPostAdmissionBind(routingGroupID, bound, account.ID)
			}
		}
		accountReleaseFunc = wrapReleaseOnDone(c.Request.Context(), accountReleaseFunc)

		requestCtx := admissionCtx
		if fs.SwitchCount > 0 {
			requestCtx = service.WithAccountSwitchCount(requestCtx, fs.SwitchCount, h.metadataBridgeEnabled())
		}
		result, interactionID, err := h.geminiCompatService.ForwardInteractions(requestCtx, c, account, modelName, stream, body)
		if accountReleaseFunc != nil {
			accountReleaseFunc()
		}
		if err != nil && result == nil {
			var failoverErr *service.UpstreamFailoverError
			if errors.As(err, &failoverErr) {
				failoverAction := fs.HandleFailoverError(c.Request.Context(), h.gatewayService, account.ID, account.Platform, account.GetPoolModeRetryCount(), failoverErr)
				switch failoverAction {
				case FailoverContinue:
					if h.gatewayService.ShouldClearStickyAccount(account, modelName) {
						stickyGuard.MarkAccountCleared(routingGroupID, account.ID)
					}
					continue
				case FailoverExhausted:
					h.handleGeminiFailoverExhausted(c, fs.LastFailoverErr)
					return
				case FailoverCanceled:
					failoverClientGone(c)
					return
				}
			}
			failoverClientGone(c)
			reqLog.Error("gemini.interactions.forward_failed", zap.Int64("account_id", account.ID), zap.Error(err))
			return
		}

		userAgent := c.GetHeader("User-Agent")
		clientIP := ip.GetClientIP(c)
		requestPayloadHash := service.HashUsageRequestPayload(body)
		inboundEndpoint := GetInboundEndpoint(c)
		upstreamEndpoint := GetUpstreamEndpoint(c, account.Platform)
		forceCacheBilling := fs.ForceCacheBillingFor(account.ID)
		quotaPlatform := service.QuotaPlatform(c.Request.Context(), apiKey)
		sessionID := service.ExtractClientSessionID(c)
		forwardFailed := err != nil || result.UpstreamIncomplete
		channelUsageFields := route.usageFields(c, reqModel, result.UpstreamModel)
		h.submitMandatoryUsageRecordTask(requestCtx, func(ctx context.Context) {
			if err := h.gatewayService.RecordUsage(ctx, &service.RecordUsageInput{
				Result:             result,
				ForwardFailed:      forwardFailed,
				QuotaPlatform:      quotaPlatform,
				APIKey:             apiKey,
				User:               apiKey.User,
				Account:            account,
				Subscription:       subscription,
				PricingAt:          pricingAt,
				InboundEndpoint:    inboundEndpoint,
				UpstreamEndpoint:   upstreamEndpoint,
				UserAgent:          userAgent,
				IPAddress:          clientIP,
				RequestPayloadHash: requestPayloadHash,
				ForceCacheBilling:  forceCacheBilling,
				APIKeyService:      h.apiKeyService,
				SessionID:          sessionID,
				ChannelUsageFields: channelUsageFields,
			}); err != nil {
				logger.L().With(
					zap.String("component", "handler.gemini_v1beta.interactions"),
					zap.Int64("user_id", authSubject.UserID),
					zap.Int64("api_key_id", apiKey.ID),
					zap.Any("group_id", routingGroupID),
					zap.String("model", modelName),
					zap.Int64("account_id", account.ID),
				).Error("gemini.interactions.record_usage_failed", zap.Error(err))
			}
		})
		if forwardFailed || result.ClientDisconnect {
			return
		}
		stickyGuard.MarkServed()
		if selection.AdaptiveTemporary() {
			return
		}
		if sessionKey != "" && (stickyGuard.ShouldRefreshOnSuccess(routingGroupID, account.ID) || skippedIncompatible) {
			bindCtx, cancelBind := context.WithTimeout(context.WithoutCancel(c.Request.Context()), 5*time.Second)
			replaceable := stickyGuard.ReplaceableAccountIDs(routingGroupID, account.ID, nil)
			if sessionBoundAccountID > 0 && skippedIncompatible && sessionBoundAccountID != account.ID {
				replaceable = append(replaceable, sessionBoundAccountID)
			}
			_ = h.gatewayService.BindStickySessionUnlessRebound(bindCtx, routingGroupID, sessionKey, account.ID, replaceable)
			cancelBind()
		}
		if interactionID != "" {
			nextKey := geminiInteractionStickyKey(apiKey.ID, interactionID)
			bindCtx, cancelBind := context.WithTimeout(context.WithoutCancel(c.Request.Context()), 5*time.Second)
			_ = h.gatewayService.BindStickySession(bindCtx, routingGroupID, nextKey, account.ID)
			cancelBind()
		}
		return
	}
}

func buildGeminiInteractionSessionKey(apiKeyID int64, model string, body []byte) string {
	prevID := strings.TrimSpace(gjson.GetBytes(body, "previous_interaction_id").String())
	if prevID != "" {
		return geminiInteractionStickyKey(apiKeyID, prevID)
	}
	inputRaw := strings.TrimSpace(gjson.GetBytes(body, "input").Raw)
	if inputRaw == "" {
		return ""
	}
	sum := sha256.Sum256([]byte(strconv.FormatInt(apiKeyID, 10) + ":" + model + ":" + inputRaw))
	return "gemini:interaction:" + hex.EncodeToString(sum[:16])
}

func geminiInteractionStickyKey(apiKeyID int64, interactionID string) string {
	sum := sha256.Sum256([]byte(strconv.FormatInt(apiKeyID, 10) + ":" + strings.TrimSpace(interactionID)))
	return "gemini:interaction:" + hex.EncodeToString(sum[:16])
}
