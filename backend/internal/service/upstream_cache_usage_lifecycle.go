package service

import (
	"context"
	"strings"
	"sync"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/upstreamcacheusage"
	"github.com/gin-gonic/gin"
)

type cacheUsageAttemptContextKey struct{}

func cacheGuardRequestContext(c *gin.Context) context.Context {
	if c == nil || c.Request == nil {
		return nil
	}
	return c.Request.Context()
}

// One holder belongs to one physical-account attempt, not an entire retry chain
// or WebSocket connection. Probes never install this request metadata.
type cacheUsageAttempt struct {
	mu                 sync.Mutex
	apiKeyID           int64
	groupID            *int64
	sessionHash        string
	admission          *UpstreamCacheGuardAdmission
	begun              bool
	beginError         error
	finished           bool
	protectionFinished bool
	account            *Account
	model              string
	protocol           string
	sendAttempts       uint64
	completedEvidence  *UpstreamCacheUsageEvidence
	completedAt        time.Time
}

// Freeze only after a successful terminal and its complete raw usage have been
// delivered. Later request cancellation must not rewrite that physical outcome.
// Keeping the copy on the account attempt also isolates retries and WS turns.
func freezeUpstreamCacheGuardCompletion(ctx context.Context, evidence *UpstreamCacheUsageEvidence, terminalSucceeded, downstreamDelivered bool) {
	if ctx == nil {
		return
	}
	a, _ := ctx.Value(cacheUsageAttemptContextKey{}).(*cacheUsageAttempt)
	if a == nil {
		return
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.finished {
		return
	}
	// A later explicit usage revision or failure terminal is authoritative.
	// Read errors/cancellation alone do not constitute an evidence revision.
	if !terminalSucceeded || evidence != nil && (!evidence.Known() || evidence.StreamIncomplete) {
		a.completedEvidence, a.completedAt = nil, time.Time{}
		return
	}
	if evidence == nil {
		return
	}
	if a.completedEvidence != nil && *a.completedEvidence == *evidence {
		return
	}
	if ctx.Err() != nil || !downstreamDelivered {
		a.completedEvidence, a.completedAt = nil, time.Time{}
		return
	}
	copy := *evidence
	a.completedEvidence, a.completedAt = &copy, time.Now()
}

func WithUpstreamCacheGuardAttempt(ctx context.Context, apiKeyID int64, groupID *int64, sessionHash string, stream bool) context.Context {
	if ctx == nil || !stream || apiKeyID <= 0 || groupID == nil || strings.TrimSpace(sessionHash) == "" {
		return ctx
	}
	identity, ok := ctx.Value(cacheGuardSchedulingKey{}).(cacheGuardSchedulingIdentity)
	if !ok || identity.APIKeyID != apiKeyID || identity.RequestID == "" {
		return ctx
	}
	group := *groupID
	return context.WithValue(ctx, cacheUsageAttemptContextKey{}, &cacheUsageAttempt{apiKeyID: apiKeyID, groupID: &group, sessionHash: sessionHash})
}

// BeginUpstreamCacheGuardSend freezes warm/cohort state immediately before the
// first send to this account. Same-account transport retries share the holder.
func BeginUpstreamCacheGuardSend(ctx context.Context, account *Account, model, protocol string) error {
	if ctx == nil {
		return nil
	}
	if r := adaptiveFrom(ctx); r != nil {
		r.register(ctx, account, model)
	}
	prepareCacheGuardEntryDiagnostics(ctx, account, model, protocol)
	if protocol == "openai_ws" {
		PrepareOpenAIUpstreamCacheGuardSend(ctx, account, model, protocol)
		if err := runSchedulingProtectionBeforeSend(ctx, account, model); err != nil {
			return err
		}
		if err := MarkSchedulingProtectionTrialSent(ctx, account, model); err != nil {
			return err
		}
		markOpenAITTFTGuardSend(ctx, account, model, protocol)
	}
	if err := beginUpstreamCacheGuardSend(ctx, account, model, protocol); err != nil {
		return err
	}
	if protocol != "openai" {
		markUpstreamCacheGuardSend(ctx, account)
	}
	return nil
}

// HTTP OpenAI paths prepare metadata before host/plugin admission, then freeze
// the admission at their shared physical transport entry. Other providers and
// WS frame writes keep their existing immediate Begin behavior.
func PrepareOpenAIUpstreamCacheGuardSend(ctx context.Context, account *Account, model, protocol string) {
	if ctx == nil {
		return
	}
	if r := adaptiveFrom(ctx); r != nil {
		r.register(ctx, account, model)
	}
	prepareCacheGuardEntryDiagnostics(ctx, account, model, protocol)
	if fact, _ := ctx.Value(openAITTFTAttemptKey{}).(*openAITTFTAttempt); fact != nil {
		fact.mu.Lock()
		fact.preparedModel, fact.preparedProtocol = model, protocol
		if fact.sentAt.IsZero() {
			fact.account, fact.model, fact.protocol = account, model, protocol
		}
		fact.mu.Unlock()
	}
	a, _ := ctx.Value(cacheUsageAttemptContextKey{}).(*cacheUsageAttempt)
	if a == nil {
		return
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if !a.begun {
		a.account, a.model, a.protocol = account, model, protocol
	}
}

func beginUpstreamCacheGuardSend(ctx context.Context, account *Account, model, protocol string) error {
	if !schedulingProtectionSendSelected(ctx, account) {
		return nil
	}
	a, _ := ctx.Value(cacheUsageAttemptContextKey{}).(*cacheUsageAttempt)
	if a == nil {
		return nil
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.begun {
		return a.beginError
	}
	a.begun = true
	a.account, a.model, a.protocol = account, model, protocol
	a.admission, a.beginError = beginUpstreamCacheGuardRequest(ctx, a.apiKeyID, a.groupID, a.sessionHash, model, protocol, account)
	return a.beginError
}

func FinishUpstreamCacheGuardAttempt(ctx context.Context, evidence *UpstreamCacheUsageEvidence, success bool, completedAt time.Time) {
	finishUpstreamCacheGuardAttempt(ctx, evidence, success, "", completedAt)
}

func finishUpstreamCacheGuardAttempt(ctx context.Context, evidence *UpstreamCacheUsageEvidence, success bool, reason string, completedAt time.Time) {
	if ctx == nil {
		return
	}
	a, _ := ctx.Value(cacheUsageAttemptContextKey{}).(*cacheUsageAttempt)
	if a == nil {
		return
	}
	a.mu.Lock()
	if a.finished {
		a.mu.Unlock()
		return
	}
	a.finished = true
	admission := a.admission
	account, groupID, sends, begun := a.account, a.groupID, a.sendAttempts, a.begun
	frozenEvidence, frozenAt := a.completedEvidence, a.completedAt
	a.mu.Unlock()
	if admission == nil {
		if r := currentUpstreamCacheGuardRunner(); r != nil && account != nil && groupID != nil {
			outcome := "attempt_completed_without_admission"
			if !begun {
				outcome = "attempt_not_admitted_before_finish"
			}
			r.diagnostics.record(outcome, *groupID, account.ID, accountUpstreamKeyID(account))
		}
		return
	}
	frozen := frozenEvidence != nil && reason != "non_text_output"
	if frozen {
		evidence, success, reason, completedAt = frozenEvidence, true, "", frozenAt
	}
	if reason == "" {
		switch {
		case ctx.Err() != nil && !frozen:
			reason = "canceled"
		case evidence != nil && evidence.StreamIncomplete:
			reason = "stream_incomplete"
		case !success:
			reason = "unsuccessful"
		case evidence == nil || !evidence.Known():
			reason = "usage_unknown"
			if evidence != nil && evidence.Status == "invalid" {
				reason = "usage_invalid"
			}
		case !admission.Admission.WarmAtStart:
			reason = "cold"
		default:
			reason = "valid_candidate"
		}
	}
	if sends == 0 {
		if r := currentUpstreamCacheGuardRunner(); r != nil {
			r.diagnostics.record("attempt_without_send_confirmation", admission.Request.GroupID, admission.Request.AccountID, admission.Request.UpstreamKeyID)
		}
	}
	protocol := ""
	if evidence != nil {
		protocol = evidence.Protocol
	}
	completed := upstreamcacheusage.Complete(evidence, protocol, success, completedAt)
	observeUpstreamCacheGuardResult(admission, completed, success && evidence != nil && evidence.Known() && !evidence.StreamIncomplete, reason, completedAt)
}

// Count transport invocations separately from account attempts: retries share
// the immutable admission but can invoke the upstream transport more than once.
func markUpstreamCacheGuardSend(ctx context.Context, account *Account) {
	if ctx == nil || account == nil {
		return
	}
	recordCacheGuardEntryDiagnostics(ctx, account)
	a, _ := ctx.Value(cacheUsageAttemptContextKey{}).(*cacheUsageAttempt)
	if a == nil {
		return
	}
	a.mu.Lock()
	if a.finished || a.account == nil || a.account.ID != account.ID || accountUpstreamKeyID(a.account) != accountUpstreamKeyID(account) {
		a.mu.Unlock()
		return
	}
	a.sendAttempts++
	first, groupID := a.sendAttempts == 1, a.groupID
	a.mu.Unlock()
	if r := currentUpstreamCacheGuardRunner(); r != nil && groupID != nil {
		r.diagnostics.record("transport_send_attempt", *groupID, account.ID, accountUpstreamKeyID(account))
		if first {
			r.diagnostics.record("account_attempt_sent", *groupID, account.ID, accountUpstreamKeyID(account))
		}
	}
}

func UpstreamCacheGuardTextRequest(path string, body []byte) bool {
	eligible, _ := upstreamCacheGuardTextRequestReason(path, body)
	return eligible
}

// upstreamCacheGuardTextRequestReason classifies request-level exclusions.
// A declared image_generation tool is not, by itself, an image request: the
// caller may set tool_choice=none or the model may answer with text. Actual
// image output is rejected from the evidence in Finish* below. Explicitly
// selecting the image tool remains excluded because it is an image-only turn.
func upstreamCacheGuardTextRequestReason(path string, body []byte) (bool, cacheGuardEligibilityReason) {
	path = strings.ToLower(path)
	if strings.Contains(path, "compact") || strings.Contains(path, "/images") || strings.Contains(path, "/audio") || strings.Contains(path, "/video") || strings.Contains(path, "web_search") || strings.Contains(path, "count_tokens") {
		return false, cacheGuardEligibilityPath
	}
	root := openAIRequestPayloadView(body)
	model := strings.ToLower(root.Get("model").String())
	if strings.Contains(model, "image") || strings.Contains(model, "video") || strings.Contains(model, "tts") || strings.Contains(model, "transcribe") || strings.Contains(model, "audio") {
		return false, cacheGuardEligibilityModel
	}
	choice := root.Get("tool_choice")
	if choice.IsObject() && strings.EqualFold(choice.Get("type").String(), "image_generation") {
		return false, cacheGuardEligibilityExplicitImageTool
	}
	return true, cacheGuardEligibilityNone
}

// cacheGuardEligibilityReason is deliberately small and stable: it is used
// only for aggregate diagnostics and never contains request content.
type cacheGuardEligibilityReason uint8

const (
	cacheGuardEligibilityNone cacheGuardEligibilityReason = iota
	cacheGuardEligibilityPath
	cacheGuardEligibilityModel
	cacheGuardEligibilityExplicitImageTool
	cacheGuardEligibilityReasonCount
)

func (r cacheGuardEligibilityReason) String() string {
	switch r {
	case cacheGuardEligibilityPath:
		return "non_text_path"
	case cacheGuardEligibilityModel:
		return "non_text_model"
	case cacheGuardEligibilityExplicitImageTool:
		return "explicit_image_tool_choice"
	default:
		return "none"
	}
}

// WithUpstreamCacheGuardTurn derives an independent logical request from the
// authenticated connection metadata. Same-turn transport retries retain it.
func WithUpstreamCacheGuardTurn(ctx context.Context, body []byte, first bool) context.Context {
	if ctx == nil {
		return nil
	}
	if !first {
		ctx = context.WithValue(ctx, cacheGuardProtectedSelectionKey{}, false)
		if selection, _ := ctx.Value(protectionSelectionKey{}).(*protectionSelection); selection != nil {
			next := *selection
			next.trial = nil
			// A later WS turn is an existing logical binding, not a new
			// allocation funded by the first turn's selection or trial.
			next.newAllocation = false
			next.selectionPath = "session_binding"
			ctx = context.WithValue(ctx, protectionSelectionKey{}, &next)
		}
	}
	a, _ := ctx.Value(cacheUsageAttemptContextKey{}).(*cacheUsageAttempt)
	ttft, _ := ctx.Value(openAITTFTAttemptKey{}).(*openAITTFTAttempt)
	seed, hasSeed := ctx.Value(cacheGuardWSConnectionKey{}).(cacheGuardWSConnectionSeed)
	text := UpstreamCacheGuardTextRequest("/v1/responses", body)
	// Body markers belong to this frame. A missing marker on a later frame
	// must not inherit the first frame's conversation; handshake headers do.
	session := UpstreamCacheGuardLogicalSession(nil, body)
	headerFixed, _ := ctx.Value(cacheGuardLogicalSessionHeaderKey{}).(bool)
	if hasSeed {
		if seed.headerSession != "" {
			session = seed.headerSession
		} else if first && session == "" {
			session = seed.firstSession
		}
		ctx = context.WithValue(ctx, cacheGuardLogicalSessionKey{}, session)
		ctx = context.WithValue(ctx, cacheGuardLogicalSessionHeaderKey{}, seed.headerSession != "")
	} else if !headerFixed && (!first || session != "") {
		ctx = context.WithValue(ctx, cacheGuardLogicalSessionKey{}, session)
	}
	if ttft != nil {
		if !first {
			ctx = context.WithValue(ctx, cacheGuardSchedulingKey{}, cacheGuardSchedulingIdentity{})
			ctx = WithUpstreamCacheGuardScheduling(ctx, ttft.apiKeyID)
		}
		if text {
			ctx = WithOpenAITTFTGuardAttempt(ctx, ttft.service, ttft.apiKeyID, &ttft.groupID)
		} else {
			ctx = context.WithValue(ctx, openAITTFTAttemptKey{}, (*openAITTFTAttempt)(nil))
		}
	}
	if hasSeed {
		ctx = context.WithValue(ctx, cacheUsageAttemptContextKey{}, (*cacheUsageAttempt)(nil))
		if !text || session == "" {
			return ctx
		}
		if !first && ttft == nil {
			ctx = context.WithValue(ctx, cacheGuardSchedulingKey{}, cacheGuardSchedulingIdentity{})
		}
		ctx = WithUpstreamCacheGuardScheduling(ctx, seed.apiKeyID)
		return WithUpstreamCacheGuardAttempt(ctx, seed.apiKeyID, &seed.groupID, seed.sessionHash, true)
	}
	if a == nil || !text {
		return context.WithValue(ctx, cacheUsageAttemptContextKey{}, (*cacheUsageAttempt)(nil))
	}
	if !first && ttft == nil {
		ctx = context.WithValue(ctx, cacheGuardProtectedSelectionKey{}, false)
		ctx = context.WithValue(ctx, cacheGuardSchedulingKey{}, cacheGuardSchedulingIdentity{})
		ctx = WithUpstreamCacheGuardScheduling(ctx, a.apiKeyID)
	}
	return WithUpstreamCacheGuardAttempt(ctx, a.apiKeyID, a.groupID, a.sessionHash, true)
}

func FinishOpenAIUpstreamCacheGuardAttempt(ctx context.Context, result *OpenAIForwardResult, err error) {
	var evidence *UpstreamCacheUsageEvidence
	reason := ""
	success := err == nil && result != nil && !result.ClientDisconnect && result.SucceededForScheduling()
	if result != nil {
		evidence = result.CacheUsageEvidence
		if evidence == nil {
			evidence = result.Usage.CacheUsageEvidence
		}
		if result.ImageCount > 0 || result.Usage.ImageOutputTokens > 0 || result.VideoCount > 0 || result.AudioUsage != nil || result.WebSearchCalls > 0 {
			success = false
			reason = "non_text_output"
		}
		if result.ClientDisconnect && reason == "" {
			reason = "client_disconnected"
		}
	}
	if evidence != nil && evidence.StreamIncomplete {
		success = false
	}
	finishOpenAITTFTGuardAttempt(ctx, result, success && ctx.Err() == nil)
	if selection, _ := ctx.Value(protectionSelectionKey{}).(*protectionSelection); selection != nil {
		var ms *int
		if result != nil {
			ms = result.FirstTokenMs
		}
		if selection.trial != nil {
			// Completion only releases this runtime lease. Scope changes and
			// unsent attempts must also release it; recovery is independently
			// validated by the identified observation lifecycle above.
			selection.trial.finish(success && ctx.Err() == nil, ms)
		}
		a, _ := ctx.Value(cacheUsageAttemptContextKey{}).(*cacheUsageAttempt)
		if a != nil {
			a.mu.Lock()
			if !a.protectionFinished {
				a.protectionFinished = true
				if schedulingProtectionSendSelected(ctx, a.account) {
					var ms *int
					if result != nil {
						ms = result.FirstTokenMs
					}
					if key, ok := protectionSessionKey(ctx, selection.groupID, a.account, a.model, a.protocol); ok && a.account != nil {
						now := time.Now()
						e := selection.service.protectionSession(key, now)
						e.mu.Lock()
						if now.Sub(e.last) >= 15*time.Minute || e.threshold != selection.threshold {
							e.slow = 0
						}
						e.threshold = selection.threshold
						if success && ctx.Err() == nil && ms != nil && time.Duration(*ms)*time.Millisecond > selection.threshold {
							e.slow++
						} else {
							e.slow = 0
						}
						e.last = now
						e.mu.Unlock()
					}
				}
			}
			a.mu.Unlock()
		}
	}
	finishUpstreamCacheGuardAttempt(ctx, evidence, success && ctx.Err() == nil, reason, time.Now())
}

func FinishGatewayUpstreamCacheGuardAttempt(ctx context.Context, result *ForwardResult, err error) {
	var evidence *UpstreamCacheUsageEvidence
	reason := ""
	success := err == nil && result != nil && !result.ClientDisconnect
	if result != nil {
		evidence = result.CacheUsageEvidence
		if evidence == nil {
			evidence = result.Usage.CacheUsageEvidence
		}
		if result.ImageCount > 0 || result.AudioUsage != nil {
			success = false
			reason = "non_text_output"
		}
		if result.ClientDisconnect && reason == "" {
			reason = "client_disconnected"
		}
	}
	finishUpstreamCacheGuardAttempt(ctx, evidence, success && ctx.Err() == nil, reason, time.Now())
}

func cacheUsageWithStreamCompletion(evidence *UpstreamCacheUsageEvidence, completed bool) *UpstreamCacheUsageEvidence {
	if evidence == nil {
		return nil
	}
	out := *evidence
	out.StreamIncomplete = !completed
	return &out
}
