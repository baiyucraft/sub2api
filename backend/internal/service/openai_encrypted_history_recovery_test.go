package service

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
)

func TestHasOpenAIEncryptedConversationHistory(t *testing.T) {
	t.Parallel()

	tests := []struct {
		name string
		body string
		want bool
	}{
		{
			name: "ordinary request",
			body: `{"model":"gpt-5","input":[{"type":"input_text","text":"hello"}]}`,
			want: false,
		},
		{
			name: "agent message encrypted content",
			body: `{"input":[{"type":"agent_message","id":"amsg_1","encrypted_content":"cipher"}]}`,
			want: true,
		},
		{
			name: "compaction encrypted content",
			body: `{"input":[{"type":"compaction","id":"cmp_1","encrypted_content":"cipher"}]}`,
			want: true,
		},
		{
			name: "empty encrypted content",
			body: `{"input":[{"type":"reasoning","encrypted_content":""}]}`,
			want: false,
		},
		{
			name: "sealed function arguments",
			body: `{"input":[{"type":"function_call","encrypted_function_args":["message"]}]}`,
			want: true,
		},
		{
			name: "explicit plaintext function arguments",
			body: `{"input":[{"type":"function_call","encrypted_function_args":[]}]}`,
			want: false,
		},
		{
			name: "outside input ignored",
			body: `{"metadata":{"encrypted_content":"cipher"},"input":[{"type":"input_text","text":"hello"}]}`,
			want: false,
		},
		{
			name: "escaped input and nested tool output keys",
			body: `{"\u0069nput":{"type":"function_call_output","outp\u0075t":[{"content":[{"\u0065ncrypted_content":"cipher"}]}]}}`,
			want: true,
		},
		{
			name: "sealed arguments in nested output",
			body: `{"input":[{"output":{"\u0065ncrypted_function_args":["arg"]}}]}`,
			want: true,
		},
		{
			name: "summary after plaintext",
			body: `{"input":[{"content":"plain"},{"summary":[{"encrypted_content":"cipher"}]}]}`,
			want: true,
		},
		{
			name: "wrong types null and whitespace",
			body: `{"input":[{"encrypted_content":"  \n","encrypted_function_args":null},{"encrypted_content":42,"encrypted_function_args":"bad"}]}`,
		},
		{
			name: "metadata and quoted text within input ignored",
			body: `{"input":[{"metadata":{"encrypted_content":"cipher"},"output":"{\"encrypted_content\":\"cipher\"}"}]}`,
		},
		{
			name: "malformed request with valid encrypted prefix",
			body: `{"input":[{"encrypted_content":"cipher"}]} {}`,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			require.Equal(t, tt.want, HasOpenAIEncryptedConversationHistory([]byte(tt.body)))
		})
	}
}

func BenchmarkHasOpenAIEncryptedConversationHistory(b *testing.B) {
	for _, tc := range []struct {
		name, item string
		want       bool
	}{
		{"plain", `{"type":"input_text","text":"hello"}`, false},
		{"encrypted", `{"type":"function_call_output","output":[{"encrypted_content":"cipher"}]}`, true},
	} {
		body := []byte(`{"input":[` + strings.Repeat(`{"type":"message","content":"hello"},`, 256) + tc.item + `]}`)
		b.Run(tc.name, func(b *testing.B) {
			b.ReportAllocs()
			for b.Loop() {
				if HasOpenAIEncryptedConversationHistory(body) != tc.want {
					b.Fatal("unexpected history detection")
				}
			}
		})
	}
}

func TestRecoverOpenAIEncryptedHistory(t *testing.T) {
	t.Parallel()

	t.Run("reasoning summary is portable and original is untouched", func(t *testing.T) {
		body := []byte(`{"model":"gpt-5","input":[
			{"type":"reasoning","id":"rs_1","encrypted_content":"stale","summary":[{"text":"portable summary"}]},
			{"type":"input_text","text":"hello"}
		]}`)
		original := append([]byte(nil), body...)

		recovered, changed, err := recoverOpenAIEncryptedHistory(body, "invalid_encrypted_content")
		require.NoError(t, err)
		require.True(t, changed)
		require.Equal(t, original, body)

		var request map[string]any
		require.NoError(t, json.Unmarshal(recovered, &request))
		input := request["input"].([]any)
		reasoning := input[0].(map[string]any)
		_, ok := reasoning["encrypted_content"]
		require.False(t, ok)
		require.Equal(t, "portable summary", reasoning["summary"].([]any)[0].(map[string]any)["text"])
	})

	t.Run("reasoning without summary is retained", func(t *testing.T) {
		body := []byte(`{"input":[{"type":"reasoning","id":"rs_1","encrypted_content":"cipher"}]}`)
		recovered, changed, err := recoverOpenAIEncryptedHistory(body, "invalid_encrypted_content")
		require.NoError(t, err)
		require.False(t, changed)
		require.Equal(t, body, recovered)
	})

	t.Run("agent message compaction tool items and ids are retained", func(t *testing.T) {
		body := []byte(`{"input":[
			{"type":"reasoning","id":"rs_1","encrypted_content":"stale","summary":[{"text":"portable"}]},
			{"type":"agent_message","id":"amsg_1","encrypted_content":"agent-cipher"},
			{"type":"compaction","id":"cmp_1","encrypted_content":"compact-cipher"},
			{"type":"function_call","call_id":"call_1","name":"lookup","arguments":"{}"},
			{"type":"function_call_output","call_id":"call_1","output":"result"}
		]}`)
		for _, message := range []string{"invalid_encrypted_content", "invalid_encrypted_content for cmp_1", "invalid_encrypted_content for amsg_1", "invalid_encrypted_content for rs_unknown"} {
			recovered, changed, err := recoverOpenAIEncryptedHistory(body, message)
			require.NoError(t, err)
			require.False(t, changed, message)
			require.Equal(t, body, recovered)
			require.Empty(t, collectOpenAIEncryptedContentDigestsForError(body, message))
		}
		message := "invalid_encrypted_content for rs_1"
		recovered, changed, err := recoverOpenAIEncryptedHistory(body, message)
		require.NoError(t, err)
		require.True(t, changed)
		require.Equal(t, []string{openAIEncryptedContentDigest("stale")}, collectOpenAIEncryptedContentDigestsForError(body, message))
		var request map[string]any
		require.NoError(t, json.Unmarshal(recovered, &request))
		input := request["input"].([]any)
		require.Len(t, input, 5)
		require.Equal(t, "amsg_1", input[1].(map[string]any)["id"])
		require.Equal(t, "agent-cipher", input[1].(map[string]any)["encrypted_content"])
		require.Equal(t, "cmp_1", input[2].(map[string]any)["id"])
		require.Equal(t, "compact-cipher", input[2].(map[string]any)["encrypted_content"])
		require.Equal(t, "call_1", input[3].(map[string]any)["call_id"])
		require.Equal(t, "call_1", input[4].(map[string]any)["call_id"])
	})

	t.Run("tool errors never strip or mark reasoning", func(t *testing.T) {
		body := []byte(`{"input":[{"type":"reasoning","id":"rs_1","encrypted_content":"cipher","summary":[{"text":"portable"}]}]}`)
		for _, message := range []string{
			"Encrypted function output content could not be decrypted or decoded",
			"invalid_encrypted_content for rs_1 in function_call_output",
			"invalid_encrypted_content for custom_tool_call_output",
			"invalid_encrypted_content in encrypted_function_args",
			"Function call arguments could not be decoded",
			"Function call output could not be decrypted",
			"Encrypted tool result hydration failed",
			"invalid_encrypted_content in TOOL_CALL_OUTPUT",
		} {
			require.False(t, shouldRecoverOpenAIEncryptedHistory(message), message)
			recovered, digests, err := recoverOpenAIEncryptedHistoryWithDigests(body, message)
			require.NoError(t, err)
			require.Empty(t, digests, message)
			require.Same(t, &body[0], &recovered[0], message)
			require.Empty(t, collectOpenAIEncryptedContentDigestsForError(body, message), message)
		}
	})

	t.Run("only one identified portable field may be removed", func(t *testing.T) {
		body := []byte(`{"previous_response_id":"resp_1","input":[
			{"type":"reasoning","id":"rs_1","encrypted_content":"cipher","summary":[{"text":"portable"}],"signature":"keep"},
			{"type":"function_call_output","call_id":"call_1","output":[{"content":{"encrypted_content":"result"}}]}
		]}`)
		require.True(t, hasOpenAIEncryptedHistoryValue(gjson.GetBytes(body, "input.1")))
		for _, message := range []string{"invalid_encrypted_content", "invalid_encrypted_content for call_1", "invalid_encrypted_content for msg_unknown"} {
			next, digests, err := recoverOpenAIEncryptedHistoryWithDigests(body, message)
			require.NoError(t, err)
			require.Empty(t, digests, message)
			require.Equal(t, body, next, message)
			require.Empty(t, collectOpenAIEncryptedContentDigestsForError(body, message), message)
		}
		next, digests, err := recoverOpenAIEncryptedHistoryWithDigests(body, "invalid_encrypted_content for rs_1")
		require.NoError(t, err)
		require.Equal(t, []string{openAIEncryptedContentDigest("cipher")}, digests)
		require.JSONEq(t, strings.Replace(string(body), `"encrypted_content":"cipher",`, "", 1), string(next))
	})

	t.Run("duplicate id or unusable summary leaves body unchanged", func(t *testing.T) {
		for _, input := range []string{
			`[{"type":"reasoning","id":"rs_1","encrypted_content":"a","summary":"ok"},{"type":"reasoning","id":"rs_1","encrypted_content":"b","summary":"ok"}]`,
			`[{"type":"reasoning","id":"rs_1","encrypted_content":"a","summary":"ok"},{"type":"message","id":"rs_1"}]`,
			`{"type":"reasoning","id":"rs_1","encrypted_content":"a","summary":[{"text":"   "},{"text":42}]}`,
			`{"type":"reasoning","id":"rs_1","encrypted_content":"a","summary":[{"text":"ok","encrypted_content":"b"}]}`,
		} {
			body := []byte(`{"input":` + input + `}`)
			const message = "invalid_encrypted_content for rs_1"
			next, digests, err := recoverOpenAIEncryptedHistoryWithDigests(body, message)
			require.NoError(t, err)
			require.Empty(t, digests, input)
			require.Equal(t, body, next, input)
			require.Empty(t, collectOpenAIEncryptedContentDigestsForError(body, message), input)
		}
	})

	t.Run("unrelated error does not trigger recovery", func(t *testing.T) {
		body := []byte(`{"input":[{"type":"reasoning","id":"rs_1","encrypted_content":"cipher","summary":[{"text":"portable"}]}]}`)
		recovered, changed, err := recoverOpenAIEncryptedHistory(body, "upstream overloaded")
		require.NoError(t, err)
		require.False(t, changed)
		require.Equal(t, body, recovered)
	})

	t.Run("malformed request returns error without changing body", func(t *testing.T) {
		body := []byte(`{"input":[`)
		recovered, changed, err := recoverOpenAIEncryptedHistory(body, "invalid_encrypted_content")
		require.Error(t, err)
		require.False(t, changed)
		require.Equal(t, body, recovered)
	})
}
