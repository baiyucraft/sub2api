package service

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

const (
	kedayaFixturePassword  = "  browser fixture password \U0001F680  "
	kedayaFixturePlaintext = "sk-SyntheticFixture_0-9"
	kedayaFixtureSealJSON  = `{"version":1,"kdf":{"algo":"PBKDF2-SHA256","iterations":310000,"salt":"MDEyMzQ1Njc4OUFCQ0RFRg=="},"sealed":"MDEyMzQ1Njc4OUFC/GboTthDSGPyFpobgXCpoRnmT7XIptGitS1fnXzbQ8nSsALNJdXc"}`
)

func TestOpenKedayaKeySeal(t *testing.T) {
	// Independent synthetic vector from Node's PBKDF2-SHA256 and AES-256-GCM.
	var seal kedayaKeySeal
	require.NoError(t, json.Unmarshal([]byte(kedayaFixtureSealJSON), &seal))
	value, err := openKedayaKeySeal(seal, kedayaFixturePassword)
	require.NoError(t, err)
	require.Equal(t, kedayaFixturePlaintext, value)

	value, err = openKedayaKeySeal(seal, "wrong password")
	require.ErrorIs(t, err, errKedayaKeySealDecrypt)
	require.Empty(t, value)

	ciphertext, err := base64.StdEncoding.DecodeString(seal.Sealed)
	require.NoError(t, err)
	ciphertext[len(ciphertext)-1] ^= 1
	tampered := seal
	tampered.Sealed = base64.StdEncoding.EncodeToString(ciphertext)
	_, err = openKedayaKeySeal(tampered, kedayaFixturePassword)
	require.ErrorIs(t, err, errKedayaKeySealDecrypt)

	invalid := seal
	invalid.KDF.Iterations--
	_, err = openKedayaKeySeal(invalid, kedayaFixturePassword)
	require.ErrorIs(t, err, errKedayaKeySealFormat)

	oversized := seal
	oversized.Sealed = base64.StdEncoding.EncodeToString(make([]byte, kedayaKeySealIVBytes+kedayaKeyMaxBytes+kedayaKeySealTagBytes+1))
	_, err = openKedayaKeySeal(oversized, kedayaFixturePassword)
	require.ErrorIs(t, err, errKedayaKeySealFormat)
}

func TestFetchKedayaKeySealRequiresOfficialPasswordGrant(t *testing.T) {
	const path = "/api/v1/user/api-keys/19"
	const token = "synthetic-session-token"
	grant := base64.RawURLEncoding.EncodeToString(make([]byte, 32))
	calls := 0
	client := &http.Client{Transport: kedayaSealRoundTripFunc(func(req *http.Request) (*http.Response, error) {
		calls++
		require.Equal(t, kedayaKeySealOrigin+req.URL.Path, req.URL.String())
		require.Equal(t, "Bearer "+token, req.Header.Get("Authorization"))
		switch calls {
		case 1:
			require.Equal(t, http.MethodGet, req.Method)
			require.Equal(t, path+"/secret-seal", req.URL.Path)
			require.Empty(t, req.Header.Get("X-Reveal-Grant"))
			return kedayaSealReply(http.StatusForbidden, `{"code":403,"reason":"REVEAL_GRANT_REQUIRED"}`), nil
		case 2:
			require.Equal(t, http.MethodPost, req.Method)
			require.Equal(t, path+"/reveal-authorize", req.URL.Path)
			require.Empty(t, req.Header.Get("X-Reveal-Grant"))
			raw, err := io.ReadAll(req.Body)
			require.NoError(t, err)
			require.JSONEq(t, `{"method":"password","password":"fixture-verification-password"}`, string(raw))
			return kedayaSealReply(http.StatusOK, `{"code":0,"data":{"grant":"`+grant+`","factor":"password","expires_in":300}}`), nil
		case 3:
			require.Equal(t, http.MethodGet, req.Method)
			require.Equal(t, path+"/secret-seal", req.URL.Path)
			require.Equal(t, grant, req.Header.Get("X-Reveal-Grant"))
			return kedayaSealReply(http.StatusOK, `{"code":0,"data":`+kedayaFixtureSealJSON+`}`), nil
		default:
			t.Fatal("unexpected additional upstream call")
			return nil, nil
		}
	})}

	svc := &Sub2APIUpstreamRateSyncService{}
	seal, err := svc.fetchKedayaKeySeal(context.Background(), client, kedayaKeySealOrigin+"/", token, 19, "password", "fixture-verification-password")
	require.NoError(t, err)
	require.Equal(t, 3, calls)
	value, err := openKedayaKeySeal(seal, kedayaFixturePassword)
	require.NoError(t, err)
	require.Equal(t, kedayaFixturePlaintext, value)
}

func TestFetchKedayaKeySealStopsBeforeUnsupportedAuthorization(t *testing.T) {
	for _, tt := range []struct {
		name, factor, password, body string
		status                       int
		want                         error
	}{
		{
			name: "legacy sealed key", status: http.StatusOK,
			body: `{"code":0,"data":` + kedayaFixtureSealJSON + `}`,
		},
		{
			name: "TOTP needs user", factor: "totp", password: "unused", status: http.StatusForbidden,
			body: `{"code":403,"reason":"REVEAL_GRANT_REQUIRED"}`, want: errKedayaKeySealUnsupported,
		},
		{
			name: "passkey needs user", factor: "passkey", password: "unused", status: http.StatusForbidden,
			body: `{"code":403,"reason":"REVEAL_GRANT_REQUIRED"}`, want: errKedayaKeySealUnsupported,
		},
		{
			name: "unknown factor", factor: "unknown", password: "unused", status: http.StatusForbidden,
			body: `{"code":403,"reason":"REVEAL_GRANT_REQUIRED"}`, want: errKedayaKeySealUnsupported,
		},
		{
			name: "without verification password", factor: "password", status: http.StatusForbidden,
			body: `{"code":403,"reason":"REVEAL_GRANT_REQUIRED"}`, want: errKedayaKeySealUnauthorized,
		},
		{
			name: "other permission denial", factor: "password", password: "unused", status: http.StatusForbidden,
			body: `{"code":403,"reason":"STEP_UP_REQUIRED"}`, want: errKedayaKeySealUnauthorized,
		},
		{
			name: "no stored seal", status: http.StatusNotFound,
			body: `{"code":404,"reason":"API_KEY_SECRET_NOT_FOUND"}`, want: errKedayaKeySealNotFound,
		},
		{
			name: "foreign or missing key", status: http.StatusNotFound,
			body: `{"code":404,"reason":"API_KEY_NOT_FOUND"}`, want: errKedayaKeySealUnauthorized,
		},
		{
			name: "unsupported endpoint", status: http.StatusNotFound,
			body: "Not Found", want: errKedayaKeySealUnsupported,
		},
		{
			name: "upstream limits", status: http.StatusTooManyRequests,
			body: "Too many requests", want: errKedayaKeySealPaused,
		},
		{
			name: "body exceeds limit", status: http.StatusOK,
			body: strings.Repeat(" ", kedayaKeyReplyMaxBytes+1), want: errKedayaKeySealFetch,
		},
	} {
		t.Run(tt.name, func(t *testing.T) {
			calls := 0
			client := &http.Client{Transport: kedayaSealRoundTripFunc(func(req *http.Request) (*http.Response, error) {
				calls++
				require.Equal(t, http.MethodGet, req.Method)
				return kedayaSealReply(tt.status, tt.body), nil
			})}
			svc := &Sub2APIUpstreamRateSyncService{}
			seal, err := svc.fetchKedayaKeySeal(context.Background(), client, kedayaKeySealOrigin, "fixture-token", 19, tt.factor, tt.password)
			require.Equal(t, 1, calls)
			require.ErrorIs(t, err, tt.want)
			if tt.want == nil {
				require.Equal(t, 1, seal.Version)
			} else {
				require.Empty(t, seal.Sealed)
			}
		})
	}
}

func TestFetchKedayaKeySealRestrictsOriginAndRedirect(t *testing.T) {
	calls := 0
	client := &http.Client{
		CheckRedirect: func(*http.Request, []*http.Request) error {
			t.Fatal("invoked unsafe original redirect policy")
			return nil
		},
		Transport: kedayaSealRoundTripFunc(func(req *http.Request) (*http.Response, error) {
			calls++
			require.Equal(t, kedayaKeySealOrigin+"/api/v1/user/api-keys/19/secret-seal", req.URL.String())
			response := kedayaSealReply(http.StatusTemporaryRedirect, "")
			response.Header.Set("Location", "https://other.example")
			return response, nil
		}),
	}
	svc := &Sub2APIUpstreamRateSyncService{}
	for _, origin := range []string{"http://kedaya.ai", "https://kedaya.ai:443", "https://kedaya.ai/v1", "https://kedaya.ai@other.example", "https://kedaya.ai.other.example", "https://kedaya.ai?query=1", "https://kedaya.ai#fragment"} {
		_, err := svc.fetchKedayaKeySeal(context.Background(), client, origin, "fixture-token", 19, "password", "fixture-password")
		require.ErrorIs(t, err, errKedayaKeySealUnsupported)
	}
	require.Zero(t, calls)
	_, err := svc.fetchKedayaKeySeal(context.Background(), client, kedayaKeySealOrigin, "fixture-token", 19, "password", "fixture-password")
	require.ErrorIs(t, err, errKedayaKeySealFetch)
	require.Equal(t, 1, calls)
}

func TestFetchKedayaKeyDetailChecksRemoteIdentity(t *testing.T) {
	svc := &Sub2APIUpstreamRateSyncService{}
	client := &http.Client{Transport: kedayaSealRoundTripFunc(func(req *http.Request) (*http.Response, error) {
		require.Equal(t, http.MethodGet, req.Method)
		require.Equal(t, "Bearer fixture-token", req.Header.Get("Authorization"))
		switch req.URL.String() {
		case kedayaKeySealOrigin + "/api/v1/keys/19":
			return kedayaSealReply(http.StatusOK, `{"code":0,"data":{"id":19,"name":"fixture","key_prefix":"sk-a1b2c"}}`), nil
		case kedayaKeySealOrigin + "/api/v1/keys/20":
			return kedayaSealReply(http.StatusOK, `{"code":0,"data":{"id":19}}`), nil
		default:
			return nil, errors.New("transport error echoing fixture-token")
		}
	})}
	key, err := svc.fetchKedayaKeyDetail(context.Background(), client, kedayaKeySealOrigin, "fixture-token", 19)
	require.NoError(t, err)
	require.EqualValues(t, 19, key.ID)
	require.Equal(t, "sk-a1b2c", key.KeyPrefix)
	_, err = svc.fetchKedayaKeyDetail(context.Background(), client, kedayaKeySealOrigin, "fixture-token", 20)
	require.ErrorIs(t, err, errKedayaKeySealFetch)
	_, err = svc.fetchKedayaKeyDetail(context.Background(), client, kedayaKeySealOrigin, "fixture-token", 21)
	require.ErrorIs(t, err, errKedayaKeySealFetch)
	require.NotContains(t, err.Error(), "fixture-token")
}

type kedayaSealRoundTripFunc func(*http.Request) (*http.Response, error)

func (f kedayaSealRoundTripFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return f(req)
}

func kedayaSealReply(status int, body string) *http.Response {
	return &http.Response{
		StatusCode: status,
		Header:     make(http.Header),
		Body:       io.NopCloser(strings.NewReader(body)),
	}
}
