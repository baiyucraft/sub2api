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
	const requestBody = `{"model":"gpt-5.1","stream":true,"input":[{"type":"message","role":"user","content":"Continue the task"},{"type":"agent_message","author":"/root/worker","recipient":"/root","content":[{"type":"encrypted_content","encrypted_content":"opaque-test-ciphertext"}]}]}`
	const firstCreated = `data: {"type":"response.created","response":{"id":"resp_first_account","object":"response","model":"gpt-5.1","status":"in_progress","output":[]}}` + "\n\n"
	const outputBeforeFailure = `data: {"type":"response.output_text.delta","output_index":0,"content_index":0,"delta":"answer from first account"}` + "\n\n"
	const ordinaryInvalidRequest = `data: {"type":"response.failed","response":{"id":"resp_failed","status":"failed","error":{"type":"invalid_request_error","code":"invalid_request","message":"Invalid request"}}}` + "\n\n"
	endpoint := fixedRetryHTTPEndpoint{path: "/v1/responses", body: requestBody}

	for _, tc := range []struct {
		name          string
		firstStream   string
		secondStream  string
		passthrough   bool
		repeatSession bool
		oneAccount    bool
		previousID    string
		wantStatus    int
		wantAttempts  []int64
		wantCode      string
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
			name: "second encrypted error ends the request", firstStream: encryptedContentFailedResponse,
			secondStream: encryptedContentFailedResponse, wantAttempts: []int64{1, 2}, wantStatus: http.StatusBadRequest, wantCode: "invalid_encrypted_content",
		},
		{
			name: "no alternate preserves the structured error", firstStream: encryptedContentFailedResponse,
			oneAccount: true, wantAttempts: []int64{1}, wantStatus: http.StatusBadRequest, wantCode: "invalid_encrypted_content",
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
	} {
		t.Run(tc.name, func(t *testing.T) {
			accounts := fixedRetryHTTPAccounts()
			if tc.oneAccount {
				accounts = accounts[:1]
			}
			for i := range accounts {
				accounts[i].Extra["openai_passthrough"] = tc.passthrough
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
					response = firstCreated + tc.firstStream
				}
				return preContentSSEResponse(io.NopCloser(strings.NewReader(response)))
			}}
			handler := newFixedRetryAdmissionHandler(t, upstream, accounts, cache, cache, 10)
			request := endpoint
			if tc.previousID != "" {
				body, err := sjson.Set(requestBody, "previous_response_id", tc.previousID)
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
			}
			attempts := upstream.snapshot()
			accountIDs := make([]int64, 0, len(attempts))
			for _, attempt := range attempts {
				accountIDs = append(accountIDs, attempt.accountID)
				require.Equal(t, "opaque-test-ciphertext", gjson.Get(attempt.body, "input.1.content.0.encrypted_content").String(), attempt.body)
				if tc.previousID != "" {
					require.Equal(t, tc.previousID, gjson.Get(attempt.body, "previous_response_id").String())
				}
			}
			require.Equal(t, tc.wantAttempts, accountIDs)
		})
	}
}
