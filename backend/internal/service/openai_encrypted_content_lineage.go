package service

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"regexp"
	"slices"
	"strings"

	"github.com/gin-gonic/gin"
	"github.com/tidwall/gjson"
)

// invalid_encrypted_content 失效密文 lineage。
//
// 上游判定某轮请求中的加密 reasoning 项不可解后，同一失效密文会随
// 客户端维护的会话历史在后续每一轮重新出现，重复触发"整包被拒→剥离→重试/
// 重连"。这里在 OpenAIWSStateStore 中记录已被上游拒绝过的 encrypted_content 摘要
// （带 TTL 与容量自保护）：精准定位到条目的记录按账号共享给同 API Key 的其他线程，
// 未定位到条目的记录按账号+会话隔离在当前线程内；后续请求进场时仅剥离摘要命中
// 的项，新生成的密文摘要不同，不会被误删。

const openAIWSFallbackReasonInvalidEncryptedContent = "invalid_encrypted_content"

// openAIWSIngressSessionHashContextKey 在 gin context 中携带 ingress 会话哈希，
// 供 HTTP bridge turn 内的 lineage 记录复用同一会话键。
const openAIWSIngressSessionHashContextKey = "openai_ws_ingress_session_hash"

// openAIInvalidEncryptedItemIDPattern 匹配上游 invalid_encrypted_content 报错中点名的
// 具体条目 ID，例如：
//
//	"The encrypted content for item cmp_123 could not be verified."
//	"The encrypted content for item 'rs_456' could not be verified."
//
// Combine named IDs (including new upstream prefixes) with legacy bare IDs.
// Both recovery and lineage must resolve exactly the same target.
var openAIInvalidEncryptedItemIDPattern = regexp.MustCompile(`(?i:\bfor\s+item(?:(?:_id|\s+id)\b)?(?:\s*[:=]\s*|\s+)["']?([a-zA-Z0-9][a-zA-Z0-9_-]*)["']?)|\b(?:rs|cmp|amsg|msg|fc|fco|ctc|ctco|call)_[A-Za-z0-9_-]+\b`)

func extractOpenAIInvalidEncryptedItemIDs(errMessage string) []string {
	matches := openAIInvalidEncryptedItemIDPattern.FindAllStringSubmatch(errMessage, -1)
	if len(matches) == 0 {
		return nil
	}
	ids := make([]string, 0, len(matches))
	seen := make(map[string]struct{}, len(matches))
	for _, match := range matches {
		id := match[1]
		if id == "" {
			id = match[0]
		}
		if _, dup := seen[id]; dup {
			continue
		}
		seen[id] = struct{}{}
		ids = append(ids, id)
	}
	return ids
}

func openAIWSSessionInvalidEncryptedLineageKey(sessionHash string, accountID int64) string {
	sessionHash = strings.TrimSpace(sessionHash)
	if sessionHash == "" {
		return ""
	}
	if accountID > 0 {
		return fmt.Sprintf("sess:%d:%s", accountID, sessionHash)
	}
	return sessionHash
}

func openAIWSAccountInvalidEncryptedLineageKey(apiKeyID, accountID int64) string {
	if apiKeyID <= 0 || accountID <= 0 {
		return ""
	}
	return fmt.Sprintf("acct:%d:%d", apiKeyID, accountID)
}

func parseOpenAIWSResponseFailedErrorFields(raw []byte) (code, errType, message string) {
	if len(raw) == 0 {
		return "", "", ""
	}
	errObj := gjson.Get(openAIWSPayloadStringView(raw), "response.error")
	if !errObj.Exists() || !errObj.IsObject() {
		return "", "", ""
	}
	return strings.TrimSpace(errObj.Get("code").String()),
		strings.TrimSpace(errObj.Get("type").String()),
		strings.TrimSpace(errObj.Get("message").String())
}

func openAIEncryptedContentDigest(encrypted string) string {
	sum := sha256.Sum256([]byte(encrypted))
	return hex.EncodeToString(sum[:])
}

// collectOpenAIEncryptedContentDigestsForError narrows lineage marking to
// errors that can be recovered by stripping portable reasoning ciphertext.
// Function-output and sealed-function-argument failures belong to the tool
// exchange and must not mark unrelated reasoning items in the same request.
func collectOpenAIEncryptedContentDigestsForError(payload []byte, upstreamMsg string) []string {
	if !shouldRecoverOpenAIEncryptedHistory(upstreamMsg) {
		return nil
	}
	var request map[string]any
	if err := decodeOpenAIJSONUseNumber(payload, &request); err != nil {
		return nil
	}
	item := recoverableOpenAIEncryptedHistoryItem(request["input"], upstreamMsg)
	if item == nil {
		return nil
	}
	return []string{openAIEncryptedContentDigest(stringValue(item["encrypted_content"]))}
}

// Only the reasoning item accepted by the portable-summary recovery policy may
// enter lineage. Cross-thread sharing also requires an explicit item ID.
func collectOpenAIEncryptedContentDigestsForErrorRaw(payload []byte, errMessage string) ([]string, bool) {
	digests := collectOpenAIEncryptedContentDigestsForError(payload, openAIWSFallbackReasonInvalidEncryptedContent+" "+errMessage)
	return digests, len(digests) > 0 && len(extractOpenAIInvalidEncryptedItemIDs(errMessage)) == 1
}

// 同一失效密文在后续轮次可能没有可读摘要，每次剥离前都要复核当前项。
func stripOpenAIInvalidEncryptedContentItem(item map[string]any, invalid map[string]struct{}) bool {
	if !canStripOpenAIEncryptedReasoning(item) {
		return false
	}
	if _, hit := invalid[openAIEncryptedContentDigest(stringValue(item["encrypted_content"]))]; !hit {
		return false
	}
	delete(item, "encrypted_content")
	return true
}

func stripOpenAIInvalidEncryptedContentItems(reqBody map[string]any, invalid map[string]struct{}) int {
	if len(invalid) == 0 {
		return 0
	}
	stripped := 0
	if items, ok := reqBody["input"].([]map[string]any); ok {
		for _, item := range items {
			if stripOpenAIInvalidEncryptedContentItem(item, invalid) {
				stripped++
			}
		}
		return stripped
	}
	items, ok := reqBody["input"].([]any)
	if !ok {
		items = []any{reqBody["input"]}
	}
	for _, item := range items {
		if object, ok := item.(map[string]any); ok && stripOpenAIInvalidEncryptedContentItem(object, invalid) {
			stripped++
		}
	}
	return stripped
}

func matchesOpenAIInvalidEncryptedContent(item gjson.Result, invalid map[string]struct{}) bool {
	encrypted := item.Get("encrypted_content")
	if encrypted.Type != gjson.String || encrypted.Str == "" ||
		strings.TrimSpace(item.Get("type").Str) != "reasoning" || !item.Get("summary").Exists() {
		return false
	}
	_, hit := invalid[openAIEncryptedContentDigest(encrypted.Str)]
	return hit
}

// openAIRawPayloadHasInvalidEncryptedContent 探测 raw payload 是否携带命中
// invalid 摘要的密文项；零命中的常态路径不做任何改写。payload 须遵守 replay
// 所有权不变式（零拷贝视图解析）。
func openAIRawPayloadHasInvalidEncryptedContent(payload []byte, invalid map[string]struct{}) bool {
	if len(payload) == 0 || len(invalid) == 0 {
		return false
	}
	input := gjson.Get(openAIWSPayloadStringView(payload), "input")
	if input.IsObject() {
		return matchesOpenAIInvalidEncryptedContent(input, invalid)
	}
	var hit bool
	if input.IsArray() {
		input.ForEach(func(_, item gjson.Result) bool {
			hit = matchesOpenAIInvalidEncryptedContent(item, invalid)
			return !hit
		})
	}
	return hit
}

// stripOpenAIInvalidEncryptedContentFromReplayItems 对 replay 历史序列做同款
// 剥离。有改动时返回新头数组，命中项以重写后的新正文整体替换（遵守 replay
// 所有权不变式，原正文不被修改）；未命中时原样返回。
func stripOpenAIInvalidEncryptedContentFromReplayItems(items []json.RawMessage, invalid map[string]struct{}) ([]json.RawMessage, int) {
	if len(items) == 0 || len(invalid) == 0 {
		return items, 0
	}
	var next []json.RawMessage
	stripped := 0
	for i, item := range items {
		if !matchesOpenAIInvalidEncryptedContent(gjson.Parse(openAIWSPayloadStringView(item)), invalid) {
			continue
		}
		var decoded map[string]any
		if err := decodeOpenAIJSONUseNumber(item, &decoded); err != nil || !stripOpenAIInvalidEncryptedContentItem(decoded, invalid) {
			continue
		}
		rebuilt, err := marshalOpenAIUpstreamJSON(decoded)
		if err != nil {
			continue
		}
		if next == nil {
			next = slices.Clone(items)
		}
		next[i] = rebuilt
		stripped++
	}
	if stripped == 0 {
		return items, 0
	}
	return next, stripped
}

// stripOpenAIInvalidEncryptedContentRaw 是 raw JSON 版剥离：先零成本探测，命中
// 才解码改写重编码。返回改写后的 payload 与剥离项数；未命中时原样返回。
func stripOpenAIInvalidEncryptedContentRaw(payload []byte, invalid map[string]struct{}) ([]byte, int, error) {
	if !openAIRawPayloadHasInvalidEncryptedContent(payload, invalid) {
		return payload, 0, nil
	}
	var decoded map[string]any
	if err := decodeOpenAIJSONUseNumber(payload, &decoded); err != nil {
		return payload, 0, err
	}
	stripped := stripOpenAIInvalidEncryptedContentItems(decoded, invalid)
	if stripped == 0 {
		return payload, 0, nil
	}
	rebuilt, err := marshalOpenAIUpstreamJSON(decoded)
	if err != nil {
		return payload, 0, err
	}
	return rebuilt, stripped, nil
}

// markOpenAIWSInvalidEncryptedContentLineageForAccount 记录被上游拒绝的密文摘要。
// shareAcrossThreads 为 true 且具备 API Key 与账号标识时写入账号级 lineage，
// 让同账号下的自动审核、子智能体与主线程共享该记录；否则按账号+会话作用域写入，
// 避免未定位错误跨线程外溢，也避免路由回原账号时误剥离。
func (s *OpenAIGatewayService) markOpenAIWSInvalidEncryptedContentLineageForAccount(
	groupID int64,
	sessionHash string,
	apiKeyID int64,
	accountID int64,
	digests []string,
	shareAcrossThreads bool,
) {
	if s == nil || len(digests) == 0 {
		return
	}
	stateStore := s.getOpenAIWSStateStore()
	if stateStore == nil {
		return
	}
	ttl := s.openAIWSSessionStickyTTL()
	if shareAcrossThreads {
		if acctKey := openAIWSAccountInvalidEncryptedLineageKey(apiKeyID, accountID); acctKey != "" {
			stateStore.MarkSessionInvalidEncryptedContent(groupID, acctKey, digests, ttl)
			return
		}
	}
	if sessKey := openAIWSSessionInvalidEncryptedLineageKey(sessionHash, accountID); sessKey != "" {
		stateStore.MarkSessionInvalidEncryptedContent(groupID, sessKey, digests, ttl)
	}
}

// invalidEncryptedContentDigestsForAccount 返回当前账号下本会话及同 API Key 已知失效的
// 密文摘要并集；全局无记录时（常态）零成本返回 nil。
func (s *OpenAIGatewayService) invalidEncryptedContentDigestsForAccount(
	groupID int64,
	sessionHash string,
	apiKeyID int64,
	accountID int64,
) map[string]struct{} {
	if s == nil {
		return nil
	}
	stateStore := s.getOpenAIWSStateStore()
	if stateStore == nil || !stateStore.HasAnySessionInvalidEncryptedContent() {
		return nil
	}
	var sessionDigests map[string]struct{}
	if sessKey := openAIWSSessionInvalidEncryptedLineageKey(sessionHash, accountID); sessKey != "" {
		sessionDigests = stateStore.GetSessionInvalidEncryptedContentDigests(groupID, sessKey)
	}
	var accountDigests map[string]struct{}
	if acctKey := openAIWSAccountInvalidEncryptedLineageKey(apiKeyID, accountID); acctKey != "" {
		accountDigests = stateStore.GetSessionInvalidEncryptedContentDigests(groupID, acctKey)
	}
	if len(sessionDigests) == 0 {
		return accountDigests
	}
	if len(accountDigests) == 0 {
		return sessionDigests
	}
	for digest := range accountDigests {
		sessionDigests[digest] = struct{}{}
	}
	return sessionDigests
}

// openAIWSLineageSessionHashFromContext 取 lineage 会话键：优先 ingress 循环
// 写入的会话哈希（与读取侧同键），否则按请求体派生。
func (s *OpenAIGatewayService) openAIWSLineageSessionHashFromContext(c *gin.Context, body []byte) string {
	if c != nil {
		if fromCtx := strings.TrimSpace(c.GetString(openAIWSIngressSessionHashContextKey)); fromCtx != "" {
			return fromCtx
		}
	}
	return s.GenerateSessionHash(c, body)
}

// openAIWSInvalidEncryptedTurnTracker 跟踪单轮响应流里的 invalid_encrypted_content 报错。
// 命中具体条目时直接写入账号级 lineage；泛化报错先暂存，若后续 response.failed 点出具体条目
// 则只记该条目，否则在 turn 结束时通过 flush 回退写入会话级记录，避免把同请求里的其他正常密文写入会话级记录。
type openAIWSInvalidEncryptedTurnTracker struct {
	svc               *OpenAIGatewayService
	groupID           int64
	sessionHash       string
	apiKeyID          int64
	accountID         int64
	turn              int
	logKey            string
	payload           []byte
	pendingUntargeted []string
	pendingNamedError string
	markedTargeted    bool
}

// A bare error is provisional until the terminal confirms the same kind of
// rejection. Keep explicit IDs (including unmatched IDs), never the payload.
func (t *openAIWSInvalidEncryptedTurnTracker) observeBareError(msg string) {
	if len(extractOpenAIInvalidEncryptedItemIDs(msg)) > 0 || openAIEncryptedToolErrorPattern.MatchString(strings.ToLower(msg)) {
		t.pendingNamedError = msg
	}
}

func (t *openAIWSInvalidEncryptedTurnTracker) record(errMsg string) {
	if t == nil || t.markedTargeted {
		return
	}
	if t.pendingNamedError != "" && len(extractOpenAIInvalidEncryptedItemIDs(errMsg)) == 0 &&
		!openAIEncryptedToolErrorPattern.MatchString(strings.ToLower(errMsg)) {
		errMsg = t.pendingNamedError
	}
	t.pendingNamedError = ""
	digests, targeted := collectOpenAIEncryptedContentDigestsForErrorRaw(t.payload, errMsg)
	if len(digests) == 0 {
		// A more specific rejection invalidates any tentative attribution,
		// including an unmatched item ID or a tool output error.
		t.clearPending()
		return
	}
	if targeted {
		t.svc.markOpenAIWSInvalidEncryptedContentLineageForAccount(
			t.groupID, t.sessionHash, t.apiKeyID, t.accountID, digests, true,
		)
		t.markedTargeted = true
		t.pendingUntargeted = nil
		logOpenAIWSModeInfo("%s account_id=%d turn=%d digests=%d targeted=true", t.logKey, t.accountID, t.turn, len(digests))
	} else if len(t.pendingUntargeted) == 0 {
		t.pendingUntargeted = digests
	}
}

func (t *openAIWSInvalidEncryptedTurnTracker) clearPending() {
	if t != nil {
		t.pendingNamedError = ""
		t.pendingUntargeted = nil
	}
}

func (t *openAIWSInvalidEncryptedTurnTracker) flush() {
	if t == nil || t.markedTargeted || len(t.pendingUntargeted) == 0 {
		return
	}
	t.svc.markOpenAIWSInvalidEncryptedContentLineageForAccount(
		t.groupID, t.sessionHash, t.apiKeyID, t.accountID, t.pendingUntargeted, false,
	)
	logOpenAIWSModeInfo("%s account_id=%d turn=%d digests=%d targeted=false", t.logKey, t.accountID, t.turn, len(t.pendingUntargeted))
}

// markOpenAIWSInvalidEncryptedContentLineageFromPayload 在上游以
// invalid_encrypted_content 拒绝 payload 时记录其密文摘要并输出观测日志。
func (s *OpenAIGatewayService) markOpenAIWSInvalidEncryptedContentLineageFromPayload(
	c *gin.Context,
	payload []byte,
	errMessage string,
	logKey string,
	accountID int64,
	turn int,
) {
	digests, targeted := collectOpenAIEncryptedContentDigestsForErrorRaw(payload, errMessage)
	if len(digests) == 0 {
		return
	}
	s.markOpenAIWSInvalidEncryptedContentLineageForAccount(
		getOpenAIGroupIDFromContext(c),
		s.openAIWSLineageSessionHashFromContext(c, payload),
		getAPIKeyIDFromContext(c),
		accountID,
		digests,
		targeted,
	)
	logOpenAIWSModeInfo("%s account_id=%d turn=%d digests=%d targeted=%v", logKey, accountID, turn, len(digests), targeted)
}

// stripSessionInvalidEncryptedContentLogged 对 payload 执行会话失效密文剥离并
// 输出观测日志（logKey / logKey+"_skip"），返回（可能已替换的）payload 与剥离
// 项数；未命中或剥离失败时原样返回。
func (s *OpenAIGatewayService) stripSessionInvalidEncryptedContentLogged(
	payload []byte,
	invalid map[string]struct{},
	logKey string,
	accountID int64,
	turn int,
) ([]byte, int) {
	strippedPayload, strippedCount, stripErr := stripOpenAIInvalidEncryptedContentRaw(payload, invalid)
	if stripErr != nil {
		logOpenAIWSModeInfo(
			"%s_skip account_id=%d turn=%d reason=strip_error cause=%s",
			logKey,
			accountID,
			turn,
			truncateOpenAIWSLogValue(stripErr.Error(), openAIWSLogValueMaxLen),
		)
		return payload, 0
	}
	if strippedCount > 0 {
		logOpenAIWSModeInfo(
			"%s account_id=%d turn=%d stripped_items=%d",
			logKey,
			accountID,
			turn,
			strippedCount,
		)
	}
	return strippedPayload, strippedCount
}
