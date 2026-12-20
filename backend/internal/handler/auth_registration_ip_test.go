package handler

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/ip"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

func TestRegistrationIPUsesTrustedProxyBeforeVerification(t *testing.T) {
	const email = "held@example.com"
	codes := &oauthPendingFlowEmailCacheStub{verificationCodes: map[string]*service.VerificationCodeData{
		email: {Code: "123456", CreatedAt: time.Now()},
	}}
	h, client := newOAuthPendingFlowTestHandlerWithDependencies(t, oauthPendingFlowTestHandlerOptions{
		emailVerifyEnabled: true, emailCache: codes,
		settingValues: map[string]string{service.SettingKeyRegistrationIPBlacklist: `["192.0.2.0/24"]`},
	})
	router := gin.New()
	require.NoError(t, router.SetTrustedProxies([]string{"10.0.0.1"}))
	router.Use(func(c *gin.Context) {
		ip.SetForwardedIPSettings(c, true, []string{"X-Real-IP"})
	})
	router.POST("/register", h.Register)
	router.POST("/send-verify-code", h.SendVerifyCode)
	post := func(path, remote, forwarded string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(`{"email":"held@example.com","password":"password","verify_code":"123456"}`))
		req.RemoteAddr = remote
		req.Header.Set("X-Forwarded-For", forwarded)
		req.Header.Set("X-Real-IP", "203.0.113.1")
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		router.ServeHTTP(rec, req)
		return rec
	}
	for _, path := range []string{"/send-verify-code", "/send-verify-code", "/register"} {
		for _, rec := range []*httptest.ResponseRecorder{
			post(path, "192.0.2.9:2222", "198.51.100.1"),
			post(path, "10.0.0.1:2222", "203.0.113.7, ::ffff:192.0.2.9"),
		} {
			require.Equal(t, http.StatusForbidden, rec.Code, rec.Body.String())
			require.Contains(t, rec.Body.String(), "REGISTRATION_IP_BLOCKED")
			require.NotContains(t, rec.Body.String(), "192.0.2.")
		}
	}
	require.Equal(t, "123456", codes.verificationCodes[email].Code)
	require.Zero(t, client.User.Query().CountX(t.Context()))
	// A spoofed forwarding header on a direct connection cannot trigger a block.
	rec := post("/register", "198.51.100.9:1234", "192.0.2.9")
	require.Equal(t, http.StatusOK, rec.Code, rec.Body.String())
	require.Equal(t, 1, client.User.Query().CountX(t.Context()))
}
