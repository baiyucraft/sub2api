package service

import (
	"bytes"
	"context"
	"fmt"
	"regexp"
	"strings"

	"github.com/gin-gonic/gin"
	"github.com/tidwall/gjson"
)

// A transport failure may start a new Forward call on the same request.
// Remember a consumed recovery without changing the sticky binding policy.
const openAIEncryptedRecoveryKey = "openai_encrypted_history_recovered"

func openAIEncryptedRecoveryTried(ctx context.Context, c *gin.Context) bool {
	return openAIEncryptedContentRetry(ctx) || (c != nil && c.GetBool(openAIEncryptedRecoveryKey))
}

func markOpenAIEncryptedRecovery(c *gin.Context) {
	if c != nil {
		c.Set(openAIEncryptedRecoveryKey, true)
	}
}

var (
	openAIEncryptedErrorItemIDPattern = regexp.MustCompile(`\b(?:rs|cmp|amsg|msg|fc|fco|ctc|ctco|call)_[A-Za-z0-9_\-]+\b`)
	openAIEncryptedToolErrorPattern   = regexp.MustCompile(`(?:function|tool)[\s_-]*(?:call[\s_-]*)?(?:output|result|arg)`)
)

// HasOpenAIEncryptedConversationHistory reports whether a Responses request
// contains encrypted conversation material that must stay attached to its
// producing account or provider.
//
// The scan is intentionally limited to the request input. Arbitrary metadata
// fields are ignored so ordinary requests do not enter the recovery path.
func HasOpenAIEncryptedConversationHistory(body []byte) bool {
	if !bytes.Contains(body, []byte("encrypted_")) && !JSONMayEscapePlainASCII(body) {
		return false
	}
	input := gjson.Get(openAIWSPayloadStringView(body), "input")
	return hasOpenAIEncryptedHistoryValue(input) && gjson.ValidBytes(body)
}

// Only descend through history fields, never arbitrary metadata or text.
func hasOpenAIEncryptedHistoryValue(value gjson.Result) bool {
	if !value.IsArray() && !value.IsObject() {
		return false
	}
	var found bool
	value.ForEach(func(key, child gjson.Result) bool {
		switch key.Str {
		case "encrypted_content":
			found = child.Type == gjson.String && strings.TrimSpace(child.Str) != ""
		case "encrypted_function_args":
			found = child.IsArray() && child.Get("0").Exists()
		case "content", "output", "summary":
			found = hasOpenAIEncryptedHistoryValue(child)
		default:
			if key.Type == gjson.Number { // Array element.
				found = hasOpenAIEncryptedHistoryValue(child)
			}
		}
		return !found
	})
	return found
}

// Mirror the raw history scan for requests already decoded for recovery.
func hasOpenAIEncryptedHistoryChildren(item map[string]any) bool {
	args, _ := item["encrypted_function_args"].([]any)
	return len(args) > 0 || hasOpenAIEncryptedConversationValue(item["content"]) ||
		hasOpenAIEncryptedConversationValue(item["output"]) || hasOpenAIEncryptedConversationValue(item["summary"])
}

func hasOpenAIEncryptedConversationValue(value any) bool {
	switch current := value.(type) {
	case []any:
		for _, item := range current {
			if hasOpenAIEncryptedConversationValue(item) {
				return true
			}
		}
	case map[string]any:
		return nonEmptyEncryptedContent(current["encrypted_content"]) || hasOpenAIEncryptedHistoryChildren(current)
	}
	return false
}

func nonEmptyEncryptedContent(value any) bool {
	text, ok := value.(string)
	return ok && strings.TrimSpace(text) != ""
}

// recoverOpenAIEncryptedHistory removes only a redundant encrypted reasoning
// field when the same item contains a non-empty textual summary. It preserves
// agent messages, tool calls, tool outputs, compaction items, item references,
// signatures and every item whose portable replacement cannot be established.
//
// The input byte slice is never modified. When no safe recovery exists, the
// original slice is returned byte-for-byte.
func recoverOpenAIEncryptedHistory(body []byte, upstreamMsg string) (next []byte, changed bool, err error) {
	next, digests, err := recoverOpenAIEncryptedHistoryWithDigests(body, upstreamMsg)
	return next, len(digests) > 0, err
}

// recoverOpenAIEncryptedHistoryWithDigests returns digests only for reasoning
// items whose redundant encrypted field was actually removed. Callers can use
// these exact digests for lineage without marking unrelated ciphertext.
func recoverOpenAIEncryptedHistoryWithDigests(body []byte, upstreamMsg string) (next []byte, digests []string, err error) {
	if len(body) == 0 || !shouldRecoverOpenAIEncryptedHistory(upstreamMsg) {
		return body, nil, nil
	}
	var request map[string]any
	if err := decodeOpenAIJSONUseNumber(body, &request); err != nil {
		return body, nil, fmt.Errorf("decode encrypted conversation history: %w", err)
	}
	item := recoverableOpenAIEncryptedHistoryItem(request["input"], upstreamMsg)
	if item == nil {
		return body, nil, nil
	}
	digest := openAIEncryptedContentDigest(stringValue(item["encrypted_content"]))
	delete(item, "encrypted_content")
	rebuilt, err := marshalOpenAIUpstreamJSON(request)
	if err != nil {
		return body, nil, fmt.Errorf("serialize encrypted conversation history: %w", err)
	}
	return rebuilt, []string{digest}, nil
}

func shouldRecoverOpenAIEncryptedHistory(upstreamMsg string) bool {
	message := strings.ToLower(strings.TrimSpace(upstreamMsg))
	if message == "" {
		return false
	}
	// A function-output error must not cause unrelated reasoning history to be
	// removed. Tool output and its call relationship remain authoritative.
	if openAIEncryptedToolErrorPattern.MatchString(message) {
		return false
	}
	return strings.Contains(message, "invalid_encrypted_content") ||
		strings.Contains(message, "encrypted content") ||
		strings.Contains(message, "encrypted reasoning") ||
		strings.Contains(message, "could not be decrypted") ||
		strings.Contains(message, "could not be decoded") ||
		strings.Contains(message, "hydration failed")
}

func recoverableOpenAIEncryptedHistoryItem(input any, upstreamMsg string) map[string]any {
	var itemID string
	for _, id := range openAIEncryptedErrorItemIDPattern.FindAllString(upstreamMsg, -1) {
		if itemID != "" && itemID != id {
			return nil
		}
		itemID = id
	}
	items, ok := input.([]any)
	if !ok {
		items = []any{input}
	}
	var candidate map[string]any
	for _, item := range items {
		object, ok := item.(map[string]any)
		if !ok || (itemID != "" && stringValue(object["id"]) != itemID) {
			continue
		}
		// Without an explicit ID, even a nested encrypted tool result makes
		// attribution ambiguous. An explicit ID must identify one item only.
		if itemID == "" && !hasOpenAIEncryptedConversationValue(object) {
			continue
		}
		if candidate != nil || !canStripOpenAIEncryptedReasoning(object) {
			return nil
		}
		candidate = object
	}
	return candidate
}

func canStripOpenAIEncryptedReasoning(item map[string]any) bool {
	return strings.TrimSpace(stringValue(item["type"])) == "reasoning" &&
		nonEmptyEncryptedContent(item["encrypted_content"]) &&
		hasPortableOpenAIReasoningSummary(item["summary"]) &&
		!hasOpenAIEncryptedHistoryChildren(item)
}

func hasPortableOpenAIReasoningSummary(value any) bool {
	switch summary := value.(type) {
	case []any:
		for _, entry := range summary {
			if hasPortableOpenAIReasoningSummary(entry) {
				return true
			}
		}
	case []map[string]any:
		for _, entry := range summary {
			if hasPortableOpenAIReasoningSummary(entry) {
				return true
			}
		}
	case map[string]any:
		for _, key := range []string{"text", "summary_text"} {
			if strings.TrimSpace(stringValue(summary[key])) != "" {
				return true
			}
		}
	case string:
		return strings.TrimSpace(summary) != ""
	}
	return false
}
