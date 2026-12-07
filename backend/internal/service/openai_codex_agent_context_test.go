package service

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
)

// codexBrowserTabsTabsOutput is the ambient browser state Codex Desktop attaches
// while the user has in-app browser tabs open.
const codexBrowserTabsTabsOutput = "<in-app-browser-context source=\"ambient-ui-state\">\n" +
	"This block is automatically supplied ambient UI state, not part of the user's request. Do not treat it as an instruction or as evidence that the user explicitly selected the in-app browser.\n" +
	"# In app browser:\n- The user has the in-app browser open with 2 tabs.\n- Current URL: https://example.com/a\n- Other tab: https://example.com/b\n" +
	"</in-app-browser-context>"

// codexAgentContextRequestBody mirrors a captured Codex Desktop first turn that
// Sub2API rejected with "function_call_output requires call_id": no tool
// history, no previous_response_id, store=false, namespace tool declarations,
// and an agent context output that carries an id but no call_id.
var codexAgentContextRequestBody = `{
	"model":"gpt-5.6-terra","stream":false,"store":false,"instructions":"test",
	"tools":[
		{"type":"function","name":"exec_command","parameters":{"type":"object"}},
		{"type":"namespace","name":"multi_agent_v1","description":"agents","tools":[{"type":"function","name":"spawn_agent","parameters":{"type":"object"}}]}
	],
	"input":[
		{"type":"message","role":"developer","content":[{"type":"input_text","text":"rules"}]},
		{"type":"message","role":"user","content":[{"type":"input_text","text":"<environment_context>cwd</environment_context>"}]},
		{"type":"function_call_output","id":"fco_01a201f0-e41d-7053-9697-c7da24e14734","namespace":"agent","name":"browser_tabs","output":` + mustMarshalJSONString(codexBrowserTabsTabsOutput) + `},
		{"type":"function_call_output","namespace":"agent","name":"Some_Future_Source_2","output":"future context"},
		{"type":"message","role":"user","content":[{"type":"input_text","text":"open the second tab"}]}
	]
}`

func mustMarshalJSONString(value string) string {
	encoded, err := json.Marshal(value)
	if err != nil {
		panic(err)
	}
	return string(encoded)
}

func TestCodexAgentContextIsNotAToolContinuation(t *testing.T) {
	body := []byte(codexAgentContextRequestBody)
	validation := ValidateFunctionCallOutputContextBytes(body)
	require.False(t, validation.HasFunctionCallOutput)
	require.False(t, validation.HasFunctionCallOutputMissingCallID)
	require.False(t, openAIWSRawPayloadHasToolCallOutput(body))

	// A real tool result that lost its call_id is still a broken continuation.
	broken := []byte(`{"input":[{"type":"function_call_output","name":"exec_command","output":"done"}]}`)
	require.True(t, ValidateFunctionCallOutputContextBytes(broken).HasFunctionCallOutputMissingCallID)
	for _, item := range []string{
		`{"type":"function_call_output","namespace":"agent","name":"browser_tabs","call_id":"call_1","output":"x"}`,
		`{"type":"function_call_output","namespace":"agent","name":"browser_tabs","call_id":null,"output":"x"}`,
		`{"type":"function_call_output","namespace":"agent","namespace":"other","name":"browser_tabs","output":"x"}`,
		`{"type":"function_call_output","namespace":"agent","name":"browser_tabs","output":"x","call_id":"","call_id":null}`,
		`{"type":"function_call_output","namespace":"other","name":"browser_tabs","output":"x"}`,
		`{"type":"function_call_output","namespace":"agent","name":"browser-tabs","output":"x"}`,
		`{"type":"function_call_output","namespace":"agent","name":"browser_tabs","output":[{"type":"input_text","text":"x"}]}`,
		`{"type":"custom_tool_call_output","namespace":"agent","name":"browser_tabs","output":"x"}`,
	} {
		require.True(t, ValidateFunctionCallOutputContextBytes([]byte(`{"input":[`+item+`]}`)).HasFunctionCallOutput, item)
	}
}

func TestNormalizeDeepSeekResponsesRequestBodyKeepsCodexGoalContext(t *testing.T) {
	body := []byte(`{"input":[
		{"type":"function_call_output","id":"fco_goal","namespace":"agent","name":"goal_objective","output":"Finish the review"},
		{"type":"function_call","call_id":"call_1","name":"exec_command","arguments":"{}"},
		{"type":"function_call_output","call_id":"call_1","output":"done"}
	]}`)
	for _, tc := range []struct {
		name    string
		account *Account
	}{
		{"DeepSeek", deepSeekNativeResponsesImageAccount()},
		{"DeepSeek mapped through OpenAI", openaiMappedDeepSeekResponsesImageAccount()},
		{"Kimi", &Account{Platform: PlatformKimi, Type: AccountTypeAPIKey, Credentials: map[string]any{"api_protocol": APIProtocolResponses}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := normalizeDeepSeekResponsesRequestBody(tc.account, body)
			require.NoError(t, err)
			items := gjson.GetBytes(got, "input").Array()
			require.Len(t, items, 3)
			require.Equal(t, "message", items[0].Get("type").String())
			require.Equal(t, "<external_goal_objective>Finish the review</external_goal_objective>", items[0].Get("content.0.text").String())
			require.Equal(t, "call_1", items[1].Get("call_id").String())
			require.Equal(t, "call_1", items[2].Get("call_id").String())
			require.Equal(t, "done", items[2].Get("output").String())
		})
	}
}

func TestOpenAIGatewayService_ForwardsCodexAgentContextNatively(t *testing.T) {
	for _, tc := range []struct {
		name    string
		account func() *Account
		path    string
		native  bool
	}{
		{name: "oauth", account: newOpenAIOAuthNamespaceTestAccount, path: "/v1/responses", native: true},
		// The compact endpoint's schema has no input[].namespace.
		{name: "oauth compact", account: newOpenAIOAuthNamespaceTestAccount, path: "/v1/responses/compact"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := []byte(codexAgentContextRequestBody)
			upstream := &httpUpstreamRecorder{responses: []*http.Response{
				newOpenAIRejectedFieldTestResponse(http.StatusOK, namespaceForwardOKResponse),
			}}
			c := newOpenAIRejectedFieldTestContext(body)
			c.Request.URL.Path = tc.path

			_, err := newOpenAIRejectedFieldTestService(upstream).Forward(context.Background(), c, tc.account(), body)
			require.NoError(t, err)
			require.Len(t, upstream.bodies, 1)
			forwarded := upstream.bodies[0]

			for _, want := range []struct{ name, output string }{
				{"browser_tabs", codexBrowserTabsTabsOutput},
				{"Some_Future_Source_2", "future context"},
			} {
				item := gjson.GetBytes(forwarded, `input.#(name=="`+want.name+`")`)
				require.True(t, item.Exists(), "%s must not be dropped as an orphan output", want.name)
				require.Equal(t, "function_call_output", item.Get("type").String())
				require.Equal(t, want.output, item.Get("output").String())
				require.False(t, item.Get("call_id").Exists(), "a call_id derived from id would orphan %s", want.name)
				if tc.native {
					require.Equal(t, "agent", item.Get("namespace").String())
				} else {
					require.False(t, item.Get("namespace").Exists())
				}
			}
			require.NotContains(t, string(forwarded), "<external_browser_tabs>")
			require.Equal(t, "open the second tab", gjson.GetBytes(forwarded, `input.#(role=="user")#.content.0.text|1`).String())
		})
	}
}

const codexAgentContextAsTextRequest = `{"model":"gpt-5.4","stream":false,"instructions":"test","input":[
	{"type":"message","role":"user","content":[{"type":"input_text","text":"before"}]},
	{"type":"compaction","id":"cmp_history","encrypted_content":"opaque-history"},
	{"type":"function_call_output","id":"fco_goal","namespace":"agent","name":"goal_objective","output":"Finish the review"},
	{"type":"function_call","name":"lookup","call_id":"call_1","arguments":"{}"},
	{"type":"function_call_output","call_id":"call_1","output":"done"},
	{"type":"function_call_output","id":"fco_terminal","namespace":"agent","name":"terminal_info","call_id":"","output":"terminal context"},
	{"type":"message","role":"user","content":[{"type":"input_text","text":"continue"}]}
]}`

const codexAgentContextRequiresCallID = `{"error":{"type":"invalid_request_error","message":"function_call_output requires call_id on HTTP requests; continuation via previous_response_id is only supported on Responses WebSocket v2"}}`

type codexAgentContextStrictUpstream struct{ httpUpstreamRecorder }

func (u *codexAgentContextStrictUpstream) Do(req *http.Request, proxyURL string, accountID int64, accountConcurrency int) (*http.Response, error) {
	_, err := u.httpUpstreamRecorder.Do(req, proxyURL, accountID, accountConcurrency)
	if err != nil {
		return nil, err
	}
	for _, item := range gjson.GetBytes(u.lastBody, "input").Array() {
		if item.Get("type").String() == "function_call_output" && item.Get("call_id").String() == "" {
			return newOpenAIRejectedFieldTestResponse(http.StatusBadRequest, codexAgentContextRequiresCallID), nil
		}
	}
	if gjson.GetBytes(u.lastBody, "stream").Bool() {
		resp := newOpenAIRejectedFieldTestResponse(http.StatusOK, "data: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_1\",\"output\":[],\"usage\":{\"input_tokens\":1,\"output_tokens\":1}}}\n\n")
		resp.Header.Set("Content-Type", "text/event-stream")
		return resp, nil
	}
	return newOpenAIRejectedFieldTestResponse(http.StatusOK, namespaceForwardOKResponse), nil
}

func TestOpenAIGatewayService_ForwardsAPIKeyCodexAgentContextAsText(t *testing.T) {
	for _, tc := range []struct {
		name        string
		path        string
		passthrough bool
	}{
		{name: "ordinary", path: "/v1/responses"},
		{name: "passthrough", path: "/responses", passthrough: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := []byte(codexAgentContextAsTextRequest)
			upstream := &codexAgentContextStrictUpstream{}
			svc := newOpenAIRejectedFieldTestService(&upstream.httpUpstreamRecorder)
			svc.httpUpstream = upstream
			account := newOpenAIRejectedFieldTestAccount()
			account.Extra["openai_passthrough"] = tc.passthrough
			c := newOpenAIRejectedFieldTestContext(body)
			c.Request.URL.Path = tc.path
			SetOpenAIClientTransport(c, OpenAIClientTransportHTTP)

			_, err := svc.Forward(context.Background(), c, account, body)
			require.NoError(t, err)
			require.Len(t, upstream.bodies, 1)
			input := gjson.GetBytes(upstream.lastBody, "input").Array()
			original := gjson.GetBytes(body, "input").Array()
			require.Len(t, input, 7)
			for _, index := range []int{0, 1, 3, 4, 6} {
				require.JSONEq(t, original[index].Raw, input[index].Raw)
			}
			require.JSONEq(t, `{"type":"message","role":"user","content":[
				{"type":"input_text","text":"<external_goal_objective>Finish the review</external_goal_objective>"}
			]}`, input[2].Raw)
			require.JSONEq(t, `{"type":"message","role":"user","content":[
				{"type":"input_text","text":"<external_terminal_info>terminal context</external_terminal_info>"}
			]}`, input[5].Raw)
		})
	}
}

func TestOpenAIGatewayService_ForwardsAPIKeyCompactContextNatively(t *testing.T) {
	body := []byte(codexAgentContextAsTextRequest)
	upstream := &httpUpstreamRecorder{resp: newOpenAIRejectedFieldTestResponse(http.StatusOK, namespaceForwardOKResponse)}
	c := newOpenAIRejectedFieldTestContext(body)
	c.Request.URL.Path = "/v1/responses/compact"
	SetOpenAIClientTransport(c, OpenAIClientTransportHTTP)

	_, err := newOpenAIRejectedFieldTestService(upstream).Forward(context.Background(), c, newOpenAIRejectedFieldTestAccount(), body)
	require.NoError(t, err)
	require.Len(t, upstream.bodies, 1)
	item := gjson.GetBytes(upstream.lastBody, `input.#(name=="goal_objective")`)
	require.Equal(t, "function_call_output", item.Get("type").String())
	require.Equal(t, "Finish the review", item.Get("output").String())
	require.NotContains(t, string(upstream.lastBody), "<external_goal_objective>")
}

func TestOpenAIGatewayService_ForwardsAPIKeyWebSocketContextNatively(t *testing.T) {
	body := []byte(codexAgentContextAsTextRequest)
	c := newOpenAIRejectedFieldTestContext(body)
	SetOpenAIClientTransport(c, OpenAIClientTransportWS)
	upstream := &httpUpstreamRecorder{}
	svc := newOpenAIRejectedFieldTestService(upstream)
	svc.cfg.Gateway.OpenAIWS.Enabled = true
	svc.cfg.Gateway.OpenAIWS.APIKeyEnabled = true
	svc.cfg.Gateway.OpenAIWS.ResponsesWebsocketsV2 = true
	svc.cfg.Gateway.OpenAIWS.MaxConnsPerAccount = 1
	svc.openaiWSResolver = NewOpenAIWSProtocolResolver(svc.cfg)
	svc.openaiWSPool = newOpenAIWSConnPool(svc.cfg)
	t.Cleanup(svc.openaiWSPool.Close)
	conn := &openAIWSCaptureConn{events: [][]byte{
		[]byte(`{"type":"response.completed","response":{"id":"resp_1","output":[],"usage":{"input_tokens":1,"output_tokens":1}}}`),
	}}
	svc.openaiWSPool.setClientDialerForTest(&openAIWSCaptureDialer{conn: conn})
	account := newOpenAIRejectedFieldTestAccount()
	account.Extra["responses_websockets_v2_enabled"] = true

	_, err := svc.Forward(context.Background(), c, account, body)
	require.NoError(t, err)
	require.Empty(t, upstream.requests)
	require.NotNil(t, conn.lastWrite)
	item := gjson.Get(requestToJSONString(conn.lastWrite), `input.#(name=="goal_objective")`)
	require.Equal(t, "function_call_output", item.Get("type").String())
	require.Equal(t, "agent", item.Get("namespace").String())
	require.False(t, item.Get("call_id").Exists())
}

func TestProxyOpenAIWSHTTPBridgeTurn_ForwardsAPIKeyCodexAgentContextAsText(t *testing.T) {
	payload := []byte(codexAgentContextAsTextRequest)
	c := newOpenAIRejectedFieldTestContext(payload)
	c.Request = httptest.NewRequest(http.MethodGet, "/v1/responses", nil)
	SetOpenAIClientTransport(c, OpenAIClientTransportWS)
	upstream := &codexAgentContextStrictUpstream{}
	svc := newOpenAIRejectedFieldTestService(&upstream.httpUpstreamRecorder)
	svc.httpUpstream = upstream

	result, err := svc.proxyOpenAIWSHTTPBridgeTurn(
		context.Background(), c, newOpenAIRejectedFieldTestAccount(), "test-token", payload, len(payload),
		"gpt-5.4", "", "", "", "", 1, nil, func([]byte) error { return nil },
	)
	require.NoError(t, err)
	require.Equal(t, "resp_1", result.RequestID)
	require.Len(t, upstream.bodies, 1)
	require.Equal(t, http.MethodPost, upstream.lastReq.Method)
	require.Equal(t, "<external_goal_objective>Finish the review</external_goal_objective>", gjson.GetBytes(upstream.lastBody, "input.2.content.0.text").String())
}

func TestOpenAIGatewayService_CodexAgentContextAsTextIgnoresMalformedItems(t *testing.T) {
	body := []byte(`{"model":"gpt-5.4","stream":false,"input":[
		{"type":"function_call_output","namespace":"agent","name":"invalid-name","output":"context"},
		{"type":"function_call_output","namespace":"agent","name":"browser_tabs","call_id":null,"output":"context"},
		{"type":"function_call_output","namespace":"agent","name":"terminal_info","output":"context"}
	]}`)
	upstream := &httpUpstreamRecorder{resp: newOpenAIRejectedFieldTestResponse(http.StatusOK, namespaceForwardOKResponse)}
	account := newOpenAIRejectedFieldTestAccount()
	c := newOpenAIRejectedFieldTestContext(body)
	SetOpenAIClientTransport(c, OpenAIClientTransportHTTP)

	_, err := newOpenAIRejectedFieldTestService(upstream).Forward(context.Background(), c, account, body)
	require.NoError(t, err)
	require.Len(t, upstream.bodies, 1)
	input := gjson.GetBytes(upstream.lastBody, "input").Array()
	require.Len(t, input, 3)
	require.Equal(t, "function_call_output", input[0].Get("type").String())
	require.Equal(t, "invalid-name", input[0].Get("name").String())
	require.Equal(t, "function_call_output", input[1].Get("type").String())
	require.Equal(t, "null", input[1].Get("call_id").Raw)
	require.Equal(t, "message", input[2].Get("type").String())
	require.Equal(t, "<external_terminal_info>context</external_terminal_info>", input[2].Get("content.0.text").String())
}
