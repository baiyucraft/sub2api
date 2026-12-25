package service

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"slices"
	"strings"

	"github.com/gin-gonic/gin"
	"github.com/tidwall/gjson"
)

// invalid_encrypted_content 失效密文 lineage。
//
// 上游判定某轮请求中的加密 reasoning 项不可解后，同一失效密文会随
// 客户端维护的会话历史在后续每一轮重新出现，重复触发"整包被拒→剥离→重试/
// 重连"。这里按会话记录已被上游拒绝过的 encrypted_content 摘要
// （OpenAIWSStateStore，带 TTL 与容量自保护）；后续请求进场时仅剥离摘要命中
// 的项，新生成的密文摘要不同，不会被误删。

const openAIWSFallbackReasonInvalidEncryptedContent = "invalid_encrypted_content"

// openAIWSIngressSessionHashContextKey 在 gin context 中携带 ingress 会话哈希，
// 供 HTTP bridge turn 内的 lineage 记录复用同一会话键。
const openAIWSIngressSessionHashContextKey = "openai_ws_ingress_session_hash"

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
	items, ok := reqBody["input"].([]any)
	if !ok {
		items = []any{reqBody["input"]}
	}
	stripped := 0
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

// markOpenAIWSInvalidEncryptedContentLineage 把本次被上游拒绝的密文摘要写入
// 会话 lineage。digests 须在剥离前收集。
func (s *OpenAIGatewayService) markOpenAIWSInvalidEncryptedContentLineage(groupID int64, sessionHash string, digests []string) {
	if s == nil || len(digests) == 0 || strings.TrimSpace(sessionHash) == "" {
		return
	}
	stateStore := s.getOpenAIWSStateStore()
	if stateStore == nil {
		return
	}
	stateStore.MarkSessionInvalidEncryptedContent(groupID, sessionHash, digests, s.openAIWSSessionStickyTTL())
}

// sessionInvalidEncryptedContentDigests 返回会话已知失效密文摘要；全局无记录
// 时（常态）零成本返回 nil。
func (s *OpenAIGatewayService) sessionInvalidEncryptedContentDigests(groupID int64, sessionHash string) map[string]struct{} {
	if s == nil || strings.TrimSpace(sessionHash) == "" {
		return nil
	}
	stateStore := s.getOpenAIWSStateStore()
	if stateStore == nil || !stateStore.HasAnySessionInvalidEncryptedContent() {
		return nil
	}
	return stateStore.GetSessionInvalidEncryptedContentDigests(groupID, sessionHash)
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

// markOpenAIWSInvalidEncryptedContentLineageFromPayload 在上游以
// invalid_encrypted_content 拒绝 payload 时记录其密文摘要并输出观测日志。
func (s *OpenAIGatewayService) markOpenAIWSInvalidEncryptedContentLineageFromPayload(
	c *gin.Context,
	payload []byte,
	upstreamMsg string,
	logKey string,
	accountID int64,
	turn int,
) {
	digests := collectOpenAIEncryptedContentDigestsForError(payload, upstreamMsg)
	if len(digests) == 0 {
		return
	}
	s.markOpenAIWSInvalidEncryptedContentLineage(
		getOpenAIGroupIDFromContext(c),
		s.openAIWSLineageSessionHashFromContext(c, payload),
		digests,
	)
	logOpenAIWSModeInfo("%s account_id=%d turn=%d digests=%d", logKey, accountID, turn, len(digests))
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
