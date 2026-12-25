//go:build unit

package handler

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	middleware2 "github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
	"github.com/tidwall/sjson"
)

const encryptedContentFailedResponse = `data: {"type":"response.failed","response":{"id":"resp_failed","status":"failed","error":{"type":"invalid_request_error","code":"invalid_encrypted_content","message":"Encrypted function output content could not be decrypted or decoded."}}}` + "\n\n"

type encryptedContentStickyCache struct {
	service.GatewayCache
	concurrencyCacheMock
	accountsBySession map[string]int64
}

func (c *encryptedContentStickyCache) GetSessionAccountID(_ context.Context, _ int64, session string) (int64, error) {
	if id, ok := c.accountsBySession[session]; ok {
		return id, nil
	}
	return 0, service.ErrStickySessionNotFound
}

func (c *encryptedContentStickyCache) SetSessionAccountID(_ context.Context, _ int64, session string, id int64, _ time.Duration) error {
	c.accountsBySession[session] = id
	return nil
}

func (c *encryptedContentStickyCache) RefreshSessionTTL(context.Context, int64, string, time.Duration) error {
	return nil
}

func (c *encryptedContentStickyCache) DeleteSessionAccountID(_ context.Context, _ int64, session string) error {
	delete(c.accountsBySession, session)
	return nil
}

func (c *encryptedContentStickyCache) RebindSessionAccountIDIfMatch(
	_ context.Context, _ int64, session string, expectedAccountID, nextAccountID int64, _ time.Duration,
) (bool, error) {
	current := c.accountsBySession[session]
	if current != expectedAccountID && current != 0 {
		return false, nil
	}
	c.accountsBySession[session] = nextAccountID
	return true, nil
}

func TestOpenAIGatewayHandlerResponses_InvalidEncryptedContentFailover(t *testing.T) {
	gin.SetMode(gin.TestMode)
	const history = `[
		{"type":"compaction","encrypted_content":"opaque-compact"},
		{"type":"message","role":"user","content":"Continue the task"},
		{"type":"reasoning","id":"rs_history","summary":[{"type":"summary_text","text":"previous plan"}],"encrypted_content":"opaque-reasoning"},
		{"type":"function_call","call_id":"fc_a","namespace":"collaboration","name":"send_message","arguments":"{\"message\":\"task\"}","encrypted_function_args":["message"],"encrypted_content":"opaque-call"},
		{"type":"function_call_output","call_id":"fc_a","output":"task accepted","encrypted_content":"opaque-tool-output"},
		{"type":"function_call_output","namespace":"agent","name":"terminal_info","output":"opaque-context","encrypted_content":"opaque-ambient-output"},
		{"type":"agent_message","author":"/root/worker","recipient":"/root","content":[{"type":"encrypted_content","encrypted_content":"opaque-test-ciphertext"}]}
	]`
	const requestBody = `{"model":"gpt-5.1","stream":true,
		"tools":[{"type":"namespace","name":"collaboration","tools":[{"type":"function","name":"send_message","parameters":{"type":"object"}}]}],
		"input":` + history + `}`
	const functionOutputError = `{"error":{"type":"invalid_request_error","message":"Encrypted function output content could not be decrypted or decoded."}}`
	const bareError = `data: {"type":"error","message":"Encrypted function output content could not be decrypted or decoded."}` + "\n\n"
	const completed = `data: {"type":"response.completed","response":{"id":"resp_first_account","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"completed here"}]}],"usage":{"input_tokens":3,"output_tokens":5}}}` + "\n\n"
	const reasoningFailure = `data: {"type":"response.failed","response":{"status":"failed","error":{"code":"invalid_encrypted_content","message":"The encrypted content for rs_history could not be verified."}}}` + "\n\n"
	const firstCreated = `data: {"type":"response.created","response":{"id":"resp_first_account","object":"response","model":"gpt-5.1","status":"in_progress","output":[]}}` + "\n\n"
	const outputBeforeFailure = `data: {"type":"response.output_text.delta","output_index":0,"content_index":0,"delta":"answer from first account"}` + "\n\n"
	const toolBeforeFailure = `data: {"type":"response.output_item.done","output_index":0,"item":{"type":"function_call","name":"send_message","namespace":"collaboration","arguments":"{}","call_id":"fc_delivered","encrypted_function_args":[]}}` + "\n\n"
	const ordinaryInvalidRequest = `data: {"type":"response.failed","response":{"id":"resp_failed","status":"failed","error":{"type":"invalid_request_error","code":"invalid_request","message":"Invalid request"}}}` + "\n\n"
	endpoint := fixedRetryHTTPEndpoint{path: "/v1/responses", body: requestBody}

	for _, tc := range []struct {
		name                string
		firstStream         string
		firstHTTP400        bool
		crossMode           bool
		buffered            bool
		recoverSummary      bool
		switchAfterRecovery bool
		secondStream        string
		passthrough         bool
		repeatSession       bool
		oneAccount          bool
		chatOnlyAlternates  bool
		previousID          string
		wantStatus          int
		wantAttempts        []int64
		wantCode            string
	}{
		{
			name: "alternate succeeds and owns the next turn", firstStream: encryptedContentFailedResponse,
			secondStream: preContentHandlerSuccess, repeatSession: true, wantAttempts: []int64{1, 2, 2},
		},
		{
			name: "passthrough alternate succeeds and owns the next turn", firstStream: encryptedContentFailedResponse,
			secondStream: preContentHandlerSuccess, passthrough: true, repeatSession: true, wantAttempts: []int64{1, 2, 2},
		},
		{
			name: "passthrough to standard retains encrypted history", firstHTTP400: true, crossMode: true,
			secondStream: preContentHandlerSuccess, repeatSession: true, wantAttempts: []int64{1, 2, 2},
		},
		{
			name: "HTTP 400 without code keeps the tool history", firstHTTP400: true,
			secondStream: preContentHandlerSuccess, repeatSession: true, wantAttempts: []int64{1, 2, 2},
		},
		{
			name: "passthrough HTTP 400 without code keeps the tool history", firstHTTP400: true, passthrough: true,
			secondStream: preContentHandlerSuccess, repeatSession: true, wantAttempts: []int64{1, 2, 2},
		},
		{
			name: "bare error without code keeps the tool history", firstStream: bareError,
			secondStream: preContentHandlerSuccess, repeatSession: true, wantAttempts: []int64{1, 2, 2},
		},
		{
			name: "passthrough bare error without code keeps the tool history", firstStream: bareError, passthrough: true,
			secondStream: preContentHandlerSuccess, repeatSession: true, wantAttempts: []int64{1, 2, 2},
		},
		{
			name: "buffered SSE failure keeps tool history", firstStream: encryptedContentFailedResponse, buffered: true,
			secondStream: preContentHandlerSuccess, repeatSession: true, wantAttempts: []int64{1, 2, 2},
		},
		{
			name: "passthrough buffered SSE failure keeps tool history", firstStream: encryptedContentFailedResponse, buffered: true, passthrough: true,
			secondStream: preContentHandlerSuccess, repeatSession: true, wantAttempts: []int64{1, 2, 2},
		},
		{
			name: "successful terminal supersedes bare error", firstStream: bareError + completed, wantAttempts: []int64{1},
		},
		{
			name: "passthrough successful terminal supersedes bare error", firstStream: bareError + completed, passthrough: true, wantAttempts: []int64{1},
		},
		{
			name: "ordinary failure supersedes bare encrypted error", firstStream: bareError + ordinaryInvalidRequest, wantAttempts: []int64{1},
		},
		{
			name: "passthrough ordinary failure supersedes bare encrypted error", firstStream: bareError + ordinaryInvalidRequest, passthrough: true, wantAttempts: []int64{1},
		},
		{
			name: "buffered ordinary failure supersedes bare encrypted error", firstStream: bareError + ordinaryInvalidRequest, buffered: true, wantAttempts: []int64{1},
		},
		{
			name: "bare error after tool call ends the stream", firstStream: toolBeforeFailure + bareError, wantAttempts: []int64{1},
		},
		{
			name: "passthrough bare error after tool call ends the stream", firstStream: toolBeforeFailure + bareError, passthrough: true, wantAttempts: []int64{1},
		},
		{
			name: "failed recovery consumes the retry budget", firstStream: reasoningFailure, recoverSummary: true,
			wantAttempts: []int64{1, 1}, wantStatus: http.StatusBadRequest, wantCode: "invalid_encrypted_content",
		},
		{
			name: "passthrough failed recovery consumes the retry budget", firstStream: reasoningFailure, recoverSummary: true, passthrough: true,
			wantAttempts: []int64{1, 1}, wantStatus: http.StatusBadRequest, wantCode: "invalid_encrypted_content",
		},
		{
			name: "pool retry after recovery cannot reset its budget", firstStream: reasoningFailure,
			recoverSummary: true, secondStream: reasoningFailure, wantAttempts: []int64{1, 1, 1}, wantCode: "invalid_encrypted_content",
		},
		{
			name: "ordinary failover after recovery cannot reset its budget", firstStream: reasoningFailure, switchAfterRecovery: true,
			recoverSummary: true, secondStream: reasoningFailure, wantAttempts: []int64{1, 1, 2}, wantCode: "invalid_encrypted_content",
		},
		{
			name: "alternate cannot also retry by stripping reasoning", firstStream: encryptedContentFailedResponse, secondStream: reasoningFailure,
			wantAttempts: []int64{1, 2}, wantStatus: http.StatusBadRequest, wantCode: "invalid_encrypted_content",
		},
		{
			name: "second encrypted error ends the request", firstStream: encryptedContentFailedResponse,
			secondStream: encryptedContentFailedResponse, wantAttempts: []int64{1, 2}, wantStatus: http.StatusBadRequest, wantCode: "invalid_encrypted_content",
		},
		{
			name: "no alternate preserves the structured error", firstStream: encryptedContentFailedResponse,
			oneAccount: true, wantAttempts: []int64{1}, wantStatus: http.StatusBadRequest, wantCode: "invalid_encrypted_content",
		},
		{
			name: "encrypted history never falls back to a chat-only account", firstStream: encryptedContentFailedResponse,
			chatOnlyAlternates: true, wantAttempts: []int64{1}, wantStatus: http.StatusBadRequest, wantCode: "invalid_encrypted_content",
		},
		{
			name: "upstream response reference stays with its original account", firstStream: encryptedContentFailedResponse,
			previousID: "resp_prior", wantAttempts: []int64{1}, wantStatus: http.StatusBadRequest, wantCode: "invalid_encrypted_content",
		},
		{
			name: "retryable alternate error does not reach a third account", firstStream: encryptedContentFailedResponse,
			secondStream: preContentHandlerFailed, wantAttempts: []int64{1, 2}, wantStatus: http.StatusBadGateway,
		},
		{
			name: "ordinary invalid request keeps its behavior", firstStream: ordinaryInvalidRequest,
			secondStream: preContentHandlerSuccess, wantAttempts: []int64{1},
		},
		{
			name: "client already received output", firstStream: outputBeforeFailure + encryptedContentFailedResponse,
			secondStream: preContentHandlerSuccess, wantAttempts: []int64{1},
		},
		{
			name: "delivered tool call must not replay", firstStream: toolBeforeFailure + encryptedContentFailedResponse,
			secondStream: preContentHandlerSuccess, wantAttempts: []int64{1},
		},
		{
			name: "passthrough delivered tool call must not replay", firstStream: toolBeforeFailure + encryptedContentFailedResponse,
			secondStream: preContentHandlerSuccess, passthrough: true, wantAttempts: []int64{1},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			accounts := fixedRetryHTTPAccounts()
			if tc.switchAfterRecovery {
				accounts[0].Credentials["pool_mode_retry_count"] = 0
			}
			if tc.oneAccount {
				accounts = accounts[:1]
			}
			for i := range accounts {
				accounts[i].Extra["openai_passthrough"] = tc.passthrough || (tc.crossMode && i == 0)
				if tc.chatOnlyAlternates && i > 0 {
					accounts[i].Extra["openai_responses_supported"] = false
				}
			}
			cache := &encryptedContentStickyCache{
				concurrencyCacheMock: concurrencyCacheMock{
					acquireUserSlotFn:    func(context.Context, int64, int, string) (bool, error) { return true, nil },
					acquireAccountSlotFn: func(context.Context, int64, int, string) (bool, error) { return true, nil },
				},
				accountsBySession: make(map[string]int64),
			}
			upstream := &pluginAdmissionHandlerUpstream{respond: func(attempt pluginAdmissionHandlerAttempt) *http.Response {
				response := tc.secondStream
				if attempt.accountID == accounts[0].ID {
					if tc.firstHTTP400 {
						return &http.Response{
							StatusCode: http.StatusBadRequest,
							Header:     http.Header{"Content-Type": {"application/json"}},
							Body:       io.NopCloser(strings.NewReader(functionOutputError)),
						}
					}
					response = firstCreated + tc.firstStream
					if tc.recoverSummary && tc.secondStream != "" && !gjson.Get(attempt.body, "input.2.encrypted_content").Exists() {
						response = firstCreated + preContentHandlerFailed
					}
				}
				return preContentSSEResponse(io.NopCloser(strings.NewReader(response)))
			}}
			handler := newFixedRetryAdmissionHandler(t, upstream, accounts, cache, cache, 10)
			request := endpoint
			if tc.buffered {
				body, err := sjson.Set(request.body, "stream", false)
				require.NoError(t, err)
				request.body = body
			}
			if tc.previousID != "" {
				body, err := sjson.Set(request.body, "previous_response_id", tc.previousID)
				require.NoError(t, err)
				request.body = body
			}
			turns := 1
			if tc.repeatSession {
				turns++
			}
			for turn := range turns {
				c, rec := fixedRetryHTTPContext(request)
				c.Request.Header.Set("Session_id", "codex-test-session")
				c.Request.Header.Set("User-Agent", "codex_cli_rs/0.171.0-alpha.13")
				c.Request.Header.Set("Originator", "codex_chatgpt_desktop")
				stickyKey := "openai:" + handler.gatewayService.GenerateSessionHash(c, nil)
				if turn == 0 {
					cache.accountsBySession[stickyKey] = accounts[0].ID
				}
				if tc.previousID != "" {
					apiKey, ok := middleware2.GetAPIKeyFromContext(c)
					require.True(t, ok)
					require.NoError(t, handler.gatewayService.BindOpenAIHTTPResponseOwner(
						c.Request.Context(), *apiKey.GroupID, tc.previousID, apiKey.User.ID, apiKey.ID,
					))
				}
				handler.Responses(c)
				if tc.firstStream == bareError+ordinaryInvalidRequest {
					require.Contains(t, rec.Body.String(), "Invalid request")
					require.NotContains(t, rec.Body.String(), "could not be decrypted")
				}
				if strings.HasSuffix(tc.firstStream, completed) {
					require.Contains(t, rec.Body.String(), "completed here")
					require.NotContains(t, rec.Body.String(), "could not be decrypted")
					require.NotContains(t, rec.Body.String(), `"type":"response.failed"`)
				}
				if tc.repeatSession {
					require.Equal(t, http.StatusOK, rec.Code, rec.Body.String())
					require.Contains(t, rec.Body.String(), "answer from second account")
					require.NotContains(t, rec.Body.String(), "resp_first_account")
					require.NotContains(t, rec.Body.String(), `"type":"response.failed"`)
					require.Equal(t, int64(2), cache.accountsBySession[stickyKey])
				}
				if tc.wantStatus != 0 {
					require.Equal(t, tc.wantStatus, rec.Code, rec.Body.String())
					require.Equal(t, int64(1), cache.accountsBySession[stickyKey], "a failed alternate must not own future turns")
				}
				if tc.wantCode != "" {
					require.Equal(t, tc.wantCode, gjson.GetBytes(rec.Body.Bytes(), "error.code").String(), rec.Body.String())
				}
				if strings.HasPrefix(tc.firstStream, outputBeforeFailure) {
					require.Contains(t, rec.Body.String(), "answer from first account")
					require.Equal(t, 1, strings.Count(rec.Body.String(), `"type":"response.failed"`))
				}
				if strings.HasPrefix(tc.firstStream, toolBeforeFailure) {
					require.Equal(t, 1, strings.Count(rec.Body.String(), "fc_delivered"), rec.Body.String())
					require.Equal(t, 1, strings.Count(rec.Body.String(), `"type":"response.failed"`))
				}
			}
			attempts := upstream.snapshot()
			accountIDs := make([]int64, 0, len(attempts))
			for i, attempt := range attempts {
				accountIDs = append(accountIDs, attempt.accountID)
				wantHistory := history
				if tc.recoverSummary && i == 1 {
					var err error
					wantHistory, err = sjson.Delete(history, "2.encrypted_content")
					require.NoError(t, err)
				}
				require.JSONEq(t, wantHistory, gjson.Get(attempt.body, "input").Raw, "account %d must receive the complete input", attempt.accountID)
				if tc.previousID != "" {
					require.Equal(t, tc.previousID, gjson.Get(attempt.body, "previous_response_id").String())
				}
			}
			require.Equal(t, tc.wantAttempts, accountIDs)
		})
	}
}
