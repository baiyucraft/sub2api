package service

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestCollectOpenAIEncryptedContentDigestsForError(t *testing.T) {
	t.Parallel()

	body := []byte(`{"input":[
		{"type":"reasoning","id":"rs_a","encrypted_content":"cipher-a","summary":[{"text":"portable"}]},
		{"type":"reasoning","id":"rs_b","encrypted_content":"cipher-b"},
		{"type":"compaction","id":"cmp_1","encrypted_content":"cipher-c"},
		{"type":"message","id":"msg_1","encrypted_content":"cipher-d"}
	]}`)
	require.Equal(t, []string{openAIEncryptedContentDigest("cipher-a")},
		collectOpenAIEncryptedContentDigestsForError(body, "invalid_encrypted_content for rs_a"))
	for _, message := range []string{
		"invalid_encrypted_content", "invalid_encrypted_content for rs_b", "invalid_encrypted_content for cmp_1",
		"invalid_encrypted_content for msg_1", "invalid_encrypted_content for rs_a and rs_b",
	} {
		require.Empty(t, collectOpenAIEncryptedContentDigestsForError(body, message), message)
	}
}

func TestStripOpenAIInvalidEncryptedContentItems(t *testing.T) {
	t.Parallel()

	invalid := map[string]struct{}{
		openAIEncryptedContentDigest("stale-cipher"): {},
	}

	t.Run("only_strips_matching_items", func(t *testing.T) {
		t.Parallel()
		reqBody := map[string]any{
			"input": []any{
				map[string]any{"type": "reasoning", "id": "rs_1", "encrypted_content": "stale-cipher", "summary": []any{map[string]any{"text": "portable summary"}}},
				map[string]any{"type": "reasoning", "id": "rs_2", "encrypted_content": "fresh-cipher"},
				map[string]any{"type": "input_text", "text": "hello"},
			},
		}
		stripped := stripOpenAIInvalidEncryptedContentItems(reqBody, invalid)
		require.Equal(t, 1, stripped)
		input, ok := reqBody["input"].([]any)
		require.True(t, ok)
		require.Len(t, input, 3)
		first, ok := input[0].(map[string]any)
		require.True(t, ok)
		_, hasEncrypted := first["encrypted_content"]
		require.False(t, hasEncrypted, "命中项应剥离 encrypted_content")
		require.Equal(t, "rs_1", first["id"], "reasoning 骨架应保留")
		second, ok := input[1].(map[string]any)
		require.True(t, ok)
		require.Equal(t, "fresh-cipher", second["encrypted_content"], "新密文不得误删")
	})

	t.Run("compaction_is_preserved", func(t *testing.T) {
		t.Parallel()
		reqBody := map[string]any{
			"input": []any{
				map[string]any{"type": "compaction", "encrypted_content": "stale-cipher"},
				map[string]any{"type": "input_text", "text": "hello"},
			},
		}
		stripped := stripOpenAIInvalidEncryptedContentItems(reqBody, invalid)
		require.Zero(t, stripped)
		input, ok := reqBody["input"].([]any)
		require.True(t, ok)
		require.Len(t, input, 2)
		survivor, ok := input[0].(map[string]any)
		require.True(t, ok)
		require.Equal(t, "compaction", survivor["type"])
	})

	t.Run("typed_map_slice_input", func(t *testing.T) {
		t.Parallel()
		reqBody := map[string]any{
			"input": []map[string]any{
				{"type": "reasoning", "id": "rs_bad", "encrypted_content": "stale-cipher", "summary": "plan"},
				{"type": "compaction", "id": "cmp_bad", "encrypted_content": "stale-cipher"},
				{"type": "compaction", "id": "cmp_good", "encrypted_content": "fresh-cipher"},
			},
		}
		stripped := stripOpenAIInvalidEncryptedContentItems(reqBody, invalid)
		require.Equal(t, 1, stripped)
		input, ok := reqBody["input"].([]map[string]any)
		require.True(t, ok)
		require.Len(t, input, 3)
		require.NotContains(t, input[0], "encrypted_content")
		require.Equal(t, "plan", input[0]["summary"])
		require.Equal(t, "stale-cipher", input[1]["encrypted_content"])
		require.Equal(t, "cmp_good", input[2]["id"])
	})

	t.Run("no_hit_no_change", func(t *testing.T) {
		t.Parallel()
		reqBody := map[string]any{
			"input": []any{
				map[string]any{"type": "reasoning", "encrypted_content": "fresh-cipher"},
			},
		}
		require.Zero(t, stripOpenAIInvalidEncryptedContentItems(reqBody, invalid))
	})
}

func TestStripOpenAIInvalidEncryptedContentFromReplayItems(t *testing.T) {
	t.Parallel()

	invalid := map[string]struct{}{
		openAIEncryptedContentDigest("stale-cipher"): {},
	}

	t.Run("rewrites_hit_items_and_shares_the_rest", func(t *testing.T) {
		t.Parallel()
		original := json.RawMessage(`{"type":"reasoning","id":"rs_1","encrypted_content":"stale-cipher","summary":[{"text":"portable summary"}]}`)
		clean := json.RawMessage(`{"type":"input_text","text":"hello"}`)
		compaction := json.RawMessage(`{"type":"compaction","encrypted_content":"stale-cipher"}`)
		items := []json.RawMessage{original, clean, compaction}

		next, stripped := stripOpenAIInvalidEncryptedContentFromReplayItems(items, invalid)
		require.Equal(t, 1, stripped)
		require.Len(t, next, 3, "compaction 命中项应保留")
		var rewritten map[string]any
		require.NoError(t, json.Unmarshal(next[0], &rewritten))
		require.Equal(t, "rs_1", rewritten["id"])
		_, hasEncrypted := rewritten["encrypted_content"]
		require.False(t, hasEncrypted)
		// 未命中项正文共享；原命中项正文不被修改（整体替换语义）。
		require.Same(t, &clean[0], &next[1][0])
		require.Contains(t, string(original), "stale-cipher")
		require.Contains(t, string(next[2]), "stale-cipher")
	})

	t.Run("miss_returns_original_header", func(t *testing.T) {
		t.Parallel()
		items := []json.RawMessage{json.RawMessage(`{"type":"reasoning","encrypted_content":"fresh-cipher"}`)}
		next, stripped := stripOpenAIInvalidEncryptedContentFromReplayItems(items, invalid)
		require.Zero(t, stripped)
		require.Same(t, &items[0][0], &next[0][0])
	})
}

func TestStripOpenAIInvalidEncryptedContentRaw(t *testing.T) {
	t.Parallel()

	invalid := map[string]struct{}{
		openAIEncryptedContentDigest("stale-cipher"): {},
	}
	payload := []byte(`{"model":"gpt-5","input":[
		{"type":"reasoning","id":"rs_1","encrypted_content":"stale-cipher","summary":[{"text":"portable summary"}]},
		{"type":"reasoning","id":"rs_2","encrypted_content":"fresh-cipher"},
		{"type":"input_text","text":"hello"}
	],"stream":true}`)

	stripped, count, err := stripOpenAIInvalidEncryptedContentRaw(payload, invalid)
	require.NoError(t, err)
	require.Equal(t, 1, count)
	var decoded map[string]any
	require.NoError(t, json.Unmarshal(stripped, &decoded))
	require.Equal(t, "gpt-5", decoded["model"])
	input, ok := decoded["input"].([]any)
	require.True(t, ok)
	require.Len(t, input, 3)
	first, ok := input[0].(map[string]any)
	require.True(t, ok)
	_, hasEncrypted := first["encrypted_content"]
	require.False(t, hasEncrypted)
	second, ok := input[1].(map[string]any)
	require.True(t, ok)
	require.Equal(t, "fresh-cipher", second["encrypted_content"])

	t.Run("miss_fast_path_returns_original", func(t *testing.T) {
		t.Parallel()
		cleanPayload := []byte(`{"input":[{"type":"reasoning","encrypted_content":"fresh-cipher"}]}`)
		unchanged, count, err := stripOpenAIInvalidEncryptedContentRaw(cleanPayload, invalid)
		require.NoError(t, err)
		require.Zero(t, count)
		require.Same(t, &cleanPayload[0], &unchanged[0], "未命中时应原样返回，不重编码")
	})
}

func TestOpenAIEncryptedContentLineageRechecksSummaryOnReplay(t *testing.T) {
	t.Parallel()
	first := []byte(`{"input":{"type":"reasoning","id":"rs_old","encrypted_content":"stale","summary":"portable"}}`)
	digests := collectOpenAIEncryptedContentDigestsForError(first, "invalid_encrypted_content for rs_old")
	require.Len(t, digests, 1)
	invalid := map[string]struct{}{digests[0]: {}}

	const sealed = `{"type":"reasoning","id":"rs_sealed","encrypted_content":"stale"}`
	const blank = `{"type":"reasoning","id":"rs_blank","encrypted_content":"stale","summary":[{"text":" "}]}`
	const portable = `{"type":"reasoning","id":"rs_ok","encrypted_content":"stale","summary":[{"summary_text":"keep"}]}`
	const expected = `{"type":"reasoning","id":"rs_ok","summary":[{"summary_text":"keep"}]}`

	// The same digest may occur in both portable and sealed history items.
	body := []byte(`{"input":[` + sealed + "," + portable + "," + blank + `]}`)
	next, stripped, err := stripOpenAIInvalidEncryptedContentRaw(body, invalid)
	require.NoError(t, err)
	require.Equal(t, 1, stripped)
	require.JSONEq(t, `{"input":[`+sealed+","+expected+","+blank+`]}`, string(next))

	items := []json.RawMessage{json.RawMessage(sealed), json.RawMessage(portable), json.RawMessage(blank)}
	replay, stripped := stripOpenAIInvalidEncryptedContentFromReplayItems(items, invalid)
	require.Equal(t, 1, stripped)
	require.Same(t, &items[0][0], &replay[0][0])
	require.JSONEq(t, expected, string(replay[1]))
	require.Equal(t, portable, string(items[1]))
	require.Same(t, &items[2][0], &replay[2][0])

	sealedOnly := []byte(`{"input":` + sealed + `}`)
	next, stripped, err = stripOpenAIInvalidEncryptedContentRaw(sealedOnly, invalid)
	require.NoError(t, err)
	require.Zero(t, stripped)
	require.Same(t, &sealedOnly[0], &next[0])
}

func TestOpenAIWSStateStoreInvalidEncryptedContentLineage(t *testing.T) {
	t.Parallel()

	t.Run("mark_get_roundtrip_with_merge", func(t *testing.T) {
		t.Parallel()
		store := NewOpenAIWSStateStore(nil)
		require.False(t, store.HasAnySessionInvalidEncryptedContent())
		require.Nil(t, store.GetSessionInvalidEncryptedContentDigests(1, "session-a"))

		store.MarkSessionInvalidEncryptedContent(1, "session-a", []string{"d1", "d2"}, time.Minute)
		store.MarkSessionInvalidEncryptedContent(1, "session-a", []string{"d2", "d3"}, time.Minute)
		require.True(t, store.HasAnySessionInvalidEncryptedContent())

		digests := store.GetSessionInvalidEncryptedContentDigests(1, "session-a")
		require.Len(t, digests, 3)
		for _, digest := range []string{"d1", "d2", "d3"} {
			require.Contains(t, digests, digest)
		}
		// 组隔离：另一组同名会话不可见。
		require.Nil(t, store.GetSessionInvalidEncryptedContentDigests(2, "session-a"))
		// 返回值是拷贝，调用方修改不得影响存储。
		digests["d4"] = struct{}{}
		require.Len(t, store.GetSessionInvalidEncryptedContentDigests(1, "session-a"), 3)
	})

	t.Run("expired_binding_not_returned", func(t *testing.T) {
		t.Parallel()
		raw := NewOpenAIWSStateStore(nil)
		raw.MarkSessionInvalidEncryptedContent(1, "session-b", []string{"d1"}, time.Minute)
		store, ok := raw.(*defaultOpenAIWSStateStore)
		require.True(t, ok)
		store.sessionInvalidEncryptedMu.Lock()
		binding := store.sessionInvalidEncrypted["1:session-b"]
		binding.expiresAt = time.Now().Add(-time.Second)
		store.sessionInvalidEncrypted["1:session-b"] = binding
		store.sessionInvalidEncryptedMu.Unlock()
		require.Nil(t, store.GetSessionInvalidEncryptedContentDigests(1, "session-b"))
	})

	t.Run("per_session_capacity_degrades_gracefully", func(t *testing.T) {
		t.Parallel()
		store := NewOpenAIWSStateStore(nil)
		oversized := make([]string, 0, openAIWSInvalidEncryptedDigestsPerSession+10)
		for i := range openAIWSInvalidEncryptedDigestsPerSession + 10 {
			oversized = append(oversized, openAIEncryptedContentDigest(fmt.Sprintf("cipher-%d", i)))
		}
		store.MarkSessionInvalidEncryptedContent(1, "session-c", oversized, time.Minute)
		digests := store.GetSessionInvalidEncryptedContentDigests(1, "session-c")
		require.Len(t, digests, openAIWSInvalidEncryptedDigestsPerSession)
	})

	t.Run("per_digest_expiry_reclaim_and_cleanup", func(t *testing.T) {
		t.Parallel()
		raw := NewOpenAIWSStateStore(nil)
		full := make([]string, 0, openAIWSInvalidEncryptedDigestsPerSession)
		for i := range openAIWSInvalidEncryptedDigestsPerSession {
			full = append(full, openAIEncryptedContentDigest(fmt.Sprintf("fill-%d", i)))
		}
		raw.MarkSessionInvalidEncryptedContent(1, "acct:21:601", full, time.Minute)
		store, ok := raw.(*defaultOpenAIWSStateStore)
		require.True(t, ok)

		// 纯溢出不延长桶过期时间。
		store.sessionInvalidEncryptedMu.RLock()
		beforeExp := store.sessionInvalidEncrypted["1:acct:21:601"].expiresAt
		store.sessionInvalidEncryptedMu.RUnlock()

		raw.MarkSessionInvalidEncryptedContent(1, "acct:21:601", []string{"overflow-new"}, 2*time.Hour)
		store.sessionInvalidEncryptedMu.RLock()
		afterExp := store.sessionInvalidEncrypted["1:acct:21:601"].expiresAt
		store.sessionInvalidEncryptedMu.RUnlock()
		require.Equal(t, beforeExp, afterExp)
		require.NotContains(t, raw.GetSessionInvalidEncryptedContentDigests(1, "acct:21:601"), "overflow-new")

		// 过期摘要在写入批量新摘要时可回收槽位。
		store.sessionInvalidEncryptedMu.Lock()
		binding := store.sessionInvalidEncrypted["1:acct:21:601"]
		for i := range 5 {
			binding.digests[full[i]] = time.Now().Add(-time.Second)
		}
		store.sessionInvalidEncrypted["1:acct:21:601"] = binding
		store.sessionInvalidEncryptedMu.Unlock()

		batch := []string{"reclaimed-0", "reclaimed-1", "reclaimed-2"}
		raw.MarkSessionInvalidEncryptedContent(1, "acct:21:601", batch, time.Minute)
		got := raw.GetSessionInvalidEncryptedContentDigests(1, "acct:21:601")
		require.NotContains(t, got, full[0])
		for _, d := range batch {
			require.Contains(t, got, d)
		}

		// 定期清理会移除活跃桶内的已过期摘要。
		store.sessionInvalidEncryptedMu.Lock()
		binding = store.sessionInvalidEncrypted["1:acct:21:601"]
		binding.digests["reclaimed-0"] = time.Now().Add(-time.Second)
		store.sessionInvalidEncrypted["1:acct:21:601"] = binding
		cleanupExpiredInvalidEncryptedBindings(store.sessionInvalidEncrypted, time.Now(), 100)
		_, stillInMap := store.sessionInvalidEncrypted["1:acct:21:601"].digests["reclaimed-0"]
		store.sessionInvalidEncryptedMu.Unlock()
		require.False(t, stillInMap)

		raw.MarkSessionInvalidEncryptedContent(1, "acct:21:blank", []string{" ", "\t"}, time.Minute)
		require.Nil(t, raw.GetSessionInvalidEncryptedContentDigests(1, "acct:21:blank"))
	})
}

func TestExtractOpenAIInvalidEncryptedItemIDs(t *testing.T) {
	t.Parallel()

	cases := []struct {
		name string
		msg  string
		want []string
	}{
		{
			name: "compaction_item_with_reason",
			msg:  "The encrypted content for item cmp_abc123 could not be verified. Reason: Encrypted content item_id did not match the target item id.",
			want: []string{"cmp_abc123"},
		},
		{
			name: "reasoning_item_with_period",
			msg:  "The encrypted content for item rs_0123-def.",
			want: []string{"rs_0123-def"},
		},
		{
			name: "quoted_item_id",
			msg:  `The encrypted content for item "rs_double" could not be verified`,
			want: []string{"rs_double"},
		},
		{
			name: "item_id_separator",
			msg:  "The encrypted content for item_id: cmp_colon could not be verified",
			want: []string{"cmp_colon"},
		},
		{
			name: "generic_without_item",
			msg:  "The encrypted content could not be verified",
			want: nil,
		},
		{
			name: "reason_only_without_for_item",
			msg:  "Reason: Encrypted content item_id did not match the target item id.",
			want: nil,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			require.Equal(t, tc.want, extractOpenAIInvalidEncryptedItemIDs(tc.msg))
		})
	}
}

func TestCollectOpenAIEncryptedContentDigestsForErrorRaw(t *testing.T) {
	t.Parallel()

	multiPayload := []byte(`{"input":[
		{"type":"compaction","id":"cmp_bad","encrypted_content":"enc-cmp-bad"},
		{"type":"compaction","id":"cmp_good","encrypted_content":"enc-cmp-good"},
		{"type":"reasoning","id":"rs_1","encrypted_content":"enc-rs-1","summary":[{"type":"summary_text","text":"s1"}]},
		{"type":"message","role":"user","content":"continue"}
	]}`)

	cases := []struct {
		name         string
		payload      []byte
		errMsg       string
		wantTargeted bool
		wantDigests  []string
	}{
		{
			name:         "named_compaction",
			payload:      multiPayload,
			errMsg:       "The encrypted content for item cmp_bad could not be verified. Reason: Encrypted content item_id did not match the target item id.",
			wantTargeted: false,
		},
		{
			name:         "named_reasoning",
			payload:      multiPayload,
			errMsg:       "The encrypted content for item rs_1 could not be verified.",
			wantTargeted: true,
			wantDigests:  []string{openAIEncryptedContentDigest("enc-rs-1")},
		},
		{
			name:    "unmatched_item_does_not_mark_other_entries",
			payload: multiPayload,
			errMsg:  "The encrypted content for item cmp_other could not be verified.",
		},
		{
			name:        "generic_portable_single_item_stays_in_session",
			payload:     []byte(`{"input":[{"type":"reasoning","id":"rs_only","encrypted_content":"enc-only","summary":"plan"}]}`),
			errMsg:      "The encrypted content could not be verified",
			wantDigests: []string{openAIEncryptedContentDigest("enc-only")},
		},
		{
			name:         "generic_compaction_is_opaque",
			payload:      []byte(`{"input":[{"type":"compaction","id":"cmp_only","encrypted_content":"enc-only"},{"type":"message","role":"user","content":"continue"}]}`),
			errMsg:       "The encrypted content could not be verified",
			wantTargeted: false,
		},
		{
			name:         "previous_response_id_disables_single_item_targeting",
			payload:      []byte(`{"previous_response_id":"resp_prev","input":[{"type":"reasoning","id":"rs_delta","encrypted_content":"enc-delta","summary":"saved"}]}`),
			errMsg:       "The encrypted content could not be verified",
			wantTargeted: false,
			wantDigests:  []string{openAIEncryptedContentDigest("enc-delta")},
		},
		{
			name:         "unmatched_id_on_single_item_is_not_recorded",
			payload:      []byte(`{"input":[{"type":"reasoning","id":"rs_local","encrypted_content":"enc-local"}]}`),
			errMsg:       "The encrypted content for item cmp_other could not be verified.",
			wantTargeted: false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			digests, targeted := collectOpenAIEncryptedContentDigestsForErrorRaw(tc.payload, tc.errMsg)
			require.Equal(t, tc.wantTargeted, targeted)
			require.Equal(t, tc.wantDigests, digests)
		})
	}
}

func TestOpenAIInvalidEncryptedContentAccountLineageIsolation(t *testing.T) {
	t.Parallel()

	svc := &OpenAIGatewayService{
		openaiWSStateStore: NewOpenAIWSStateStore(nil),
	}
	badDigest := openAIEncryptedContentDigest("enc-bad")
	ambiguousDigest := openAIEncryptedContentDigest("enc-ambiguous")

	svc.markOpenAIWSInvalidEncryptedContentLineageForAccount(9, "scope-a", 21, 501, []string{badDigest}, true)
	svc.markOpenAIWSInvalidEncryptedContentLineageForAccount(9, "scope-a", 21, 501, []string{ambiguousDigest}, false)

	// 同分组、同 API Key、同账号的其他线程仅能看到精准记录。
	otherThread := svc.invalidEncryptedContentDigestsForAccount(9, "scope-b", 21, 501)
	require.Contains(t, otherThread, badDigest)
	require.NotContains(t, otherThread, ambiguousDigest)

	// 同线程在同账号下可同时看到精准和会话级记录。
	sameThread := svc.invalidEncryptedContentDigestsForAccount(9, "scope-a", 21, 501)
	require.Contains(t, sameThread, badDigest)
	require.Contains(t, sameThread, ambiguousDigest)

	// 不同账号、不同 API Key、不同分组以及 apiKeyID=0 均隔离。
	require.Empty(t, svc.invalidEncryptedContentDigestsForAccount(9, "scope-a", 21, 502))
	require.Empty(t, svc.invalidEncryptedContentDigestsForAccount(9, "scope-b", 21, 502))
	require.Empty(t, svc.invalidEncryptedContentDigestsForAccount(9, "scope-b", 22, 501))
	require.Empty(t, svc.invalidEncryptedContentDigestsForAccount(10, "scope-b", 21, 501))
	require.Empty(t, svc.invalidEncryptedContentDigestsForAccount(9, "scope-b", 0, 501))
}

func TestOpenAIEncryptedHistoryTargetsAreConsistent(t *testing.T) {
	const portable = `{"type":"reasoning","id":"rs_local","summary":"saved","encrypted_content":"opaque"}`
	for _, tc := range []struct {
		name, item, rejection string
		want                  bool
	}{
		{"new prefix mismatch", portable, "for item vendor_other", false},
		{"new prefix match", strings.Replace(portable, "rs_local", "vendor_2", 1), "for item vendor_2", true},
		{"two ids", portable, "for item vendor_other and rs_local", false},
		{"legacy id", portable, "for rs_local", true},
		{"no summary", strings.Replace(portable, "saved", " ", 1), "for item rs_local", false},
		{"tool output", portable, "for item rs_local in function_call_output", false},
		{"nested ciphertext", portable[:len(portable)-1] + `,"content":[{"encrypted_content":"tool"}]}`, "for item rs_local", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := []byte(`{"input":[` + tc.item + `]}`)
			msg := "invalid_encrypted_content " + tc.rejection
			next, changed, err := recoverOpenAIEncryptedHistory(body, msg)
			require.NoError(t, err)
			require.Equal(t, tc.want, changed)
			digests, targeted := collectOpenAIEncryptedContentDigestsForErrorRaw(body, msg)
			require.Equal(t, tc.want, targeted)
			if tc.want {
				require.Equal(t, []string{openAIEncryptedContentDigest("opaque")}, digests)
				require.NotContains(t, string(next), "opaque")
			} else {
				require.Empty(t, digests)
				require.Equal(t, body, next)
			}
		})
	}
}

func TestOpenAIEncryptedPendingAttributionFollowsTerminal(t *testing.T) {
	const body = `{"input":[{"type":"reasoning","id":"rs_1","summary":"saved","encrypted_content":"one"},{"type":"reasoning","id":"rs_2","summary":"saved","encrypted_content":"two"}]}`
	svc := &OpenAIGatewayService{openaiWSStateStore: NewOpenAIWSStateStore(nil)}
	newTracker := func() *openAIWSInvalidEncryptedTurnTracker {
		return &openAIWSInvalidEncryptedTurnTracker{svc: svc, groupID: 1, accountID: 2, apiKeyID: 3, sessionHash: "thread", payload: []byte(body)}
	}
	success := newTracker()
	success.observeBareError("encrypted content for item rs_1")
	success.clearPending()
	success.flush()
	require.Empty(t, svc.invalidEncryptedContentDigestsForAccount(1, "thread", 3, 2))
	mismatch := newTracker()
	mismatch.payload = []byte(`{"input":[{"type":"reasoning","id":"rs_1","summary":"saved","encrypted_content":"one"}]}`)
	mismatch.record("encrypted content")
	require.NotEmpty(t, mismatch.pendingUntargeted)
	mismatch.record("encrypted content for item vendor_other")
	mismatch.flush()
	require.Empty(t, svc.invalidEncryptedContentDigestsForAccount(1, "thread", 3, 2))
	failure := newTracker()
	failure.observeBareError("encrypted content for item rs_1")
	failure.record("encrypted content")
	failure.flush()
	got := svc.invalidEncryptedContentDigestsForAccount(1, "sibling", 3, 2)
	require.Len(t, got, 1)
	require.Contains(t, got, openAIEncryptedContentDigest("one"))
	require.Empty(t, svc.invalidEncryptedContentDigestsForAccount(1, "sibling", 3, 4))
	require.Empty(t, svc.invalidEncryptedContentDigestsForAccount(1, "sibling", 5, 2))
}
