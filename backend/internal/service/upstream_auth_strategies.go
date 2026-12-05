package service

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"time"
)

type upstreamAuthContextKey struct{}

func withUpstreamAuthHandle(ctx context.Context, handle *UpstreamAuthHandle) context.Context {
	return context.WithValue(ctx, upstreamAuthContextKey{}, handle)
}

func upstreamAuthHandleFromContext(ctx context.Context) (*UpstreamAuthHandle, bool) {
	handle, ok := ctx.Value(upstreamAuthContextKey{}).(*UpstreamAuthHandle)
	return handle, ok && handle != nil
}

type newAPIAuthValue struct {
	Session     *newAPISession
	Cookie      string
	AccessToken string
	UserID      int64
}

type newAPIAuthStrategy struct{ adapter newAPIUpstreamProviderAdapter }

func (newAPIAuthStrategy) DurableAuthLifecycle() bool { return true }

func upstreamAuthStrategyFor(cfg *UpstreamConfig, svc *UpstreamConfigService) UpstreamAuthStrategy {
	if cfg == nil {
		return nil
	}
	switch normalizeUpstreamProvider(cfg.Provider) {
	case UpstreamProviderNewAPI:
		return newAPIAuthStrategy{adapter: newAPIUpstreamProviderAdapter{}}
	case UpstreamProviderSub2API:
		return sub2APIAuthStrategy{service: &Sub2APIUpstreamRateSyncService{upstreamConfigRepo: svc.repo}}
	case UpstreamProviderKedaya:
		strategy := sub2APIAuthStrategy{
			service:        &Sub2APIUpstreamRateSyncService{upstreamConfigRepo: svc.repo},
			kedayaPassword: svc.kedayaPassword,
		}
		// Preserve the bearer session when an existing channel changes provider.
		if cfg.AuthMode != UpstreamAuthModeManualJWT {
			strategy.sessionProvider = UpstreamProviderKedaya
		}
		return strategy
	default:
		return nil
	}
}

func (s newAPIAuthStrategy) Fingerprint(cfg *UpstreamConfig) string {
	return UpstreamAuthCredentialFingerprint(cfg)
}
func (s newAPIAuthStrategy) CanLogin(cfg *UpstreamConfig) bool {
	return cfg != nil && cfg.AuthMode != UpstreamAuthModeCookie && cfg.AuthMode != UpstreamAuthModeAccessToken
}
func (s newAPIAuthStrategy) Seed(ctx context.Context, cfg *UpstreamConfig, proxy string) (*UpstreamAuthHandle, error) {
	if s.CanLogin(cfg) {
		return nil, nil
	}
	session, err := s.adapter.login(ctx, cfg, proxy)
	if err != nil {
		return nil, err
	}
	return newAPIHandle(session), nil
}
func (s newAPIAuthStrategy) Restore(ctx context.Context, cfg *UpstreamConfig, proxy string, secret *UpstreamAuthSessionSecret) (*UpstreamAuthHandle, error) {
	if secret == nil || secret.Provider != UpstreamProviderNewAPI {
		return nil, errors.New("invalid newapi session secret")
	}
	cookie, _ := secret.Data["cookie"].(string)
	if secret.Data["cookies"] != nil {
		// Structured cookies are authoritative, including explicit deletion.
		cookie = ""
	}
	savedCookies := secret.Data["cookies"]
	token, _ := secret.Data["access_token"].(string)
	userID := int64FromAny(secret.Data["user_id"])
	configuredToken := ""
	if cfg != nil {
		configuredToken = stringCredential(cfg.Credentials, AccountCredentialNewAPIAccessToken)
	}
	if cfg != nil && cfg.AuthMode == UpstreamAuthModeAccessToken && isNewAPIPersonalAccessToken(configuredToken) {
		// PAT identity comes from Authorization. A persisted legacy user ID is
		// intentionally ignored so it cannot reintroduce New-Api-User.
		userID = 0
		cookie = ""
		savedCookies = nil
	} else if userID <= 0 {
		return nil, errors.New("newapi session has no user id")
	}
	session, err := newAPIAuthSession(ctx, cfg, proxy, userID, cookie, token)
	if err != nil {
		return nil, err
	}
	if err := restoreNewAPICookies(session, savedCookies); err != nil {
		return nil, err
	}
	if expires := int64FromAny(secret.Data["access_expires_at"]); expires > 0 {
		value := time.Unix(expires, 0).UTC()
		session.expiresAt = &value
	}
	if sid, ok := secret.Data["session_id"].(string); ok && len(sid) <= 128 {
		session.sessionID = sid
	}
	return newAPIHandle(session), nil
}
func (s newAPIAuthStrategy) Login(ctx context.Context, cfg *UpstreamConfig, proxy string) (*UpstreamAuthHandle, error) {
	session, err := s.adapter.login(ctx, cfg, proxy)
	if err != nil {
		return nil, err
	}
	handle := newAPIHandle(session)
	handle.Authenticated = true
	return handle, nil
}
func (s newAPIAuthStrategy) Refresh(ctx context.Context, _ *UpstreamConfig, _ string, handle *UpstreamAuthHandle) (*UpstreamAuthHandle, error) {
	value, ok := handle.Value.(newAPIAuthValue)
	if !ok || value.Session == nil {
		return nil, errors.New("invalid newapi auth handle")
	}
	if err := s.adapter.refreshSession(ctx, value.Session); err != nil {
		return nil, err
	}
	refreshed := newAPIHandle(value.Session)
	refreshed.Refreshed = true
	return refreshed, nil
}

func (s newAPIAuthStrategy) CanLoginAfterRefreshError(err error) bool {
	if errors.Is(err, errNewAPIRefreshUnsupported) {
		return true
	}
	var upstream *newAPIHTTPError
	return errors.As(err, &upstream) && (upstream.Status == http.StatusUnauthorized || upstream.Status == http.StatusNotFound || upstream.Status == http.StatusMethodNotAllowed || upstream.Status == http.StatusNotImplemented)
}
func (s newAPIAuthStrategy) Serialize(handle *UpstreamAuthHandle) (*UpstreamAuthSessionSecret, error) {
	value, ok := handle.Value.(newAPIAuthValue)
	if !ok || value.Session == nil {
		return nil, errors.New("invalid newapi auth handle")
	}
	latest := newAPIHandle(value.Session).Value.(newAPIAuthValue)
	data := map[string]any{"cookie": latest.Cookie, "access_token": latest.AccessToken, "user_id": latest.UserID, "session_id": value.Session.sessionID}
	if jar, ok := value.Session.client.Jar.(*newAPISessionCookieJar); ok {
		data["cookies"] = jar.snapshot()
	}
	if value.Session.expiresAt != nil {
		data["access_expires_at"] = value.Session.expiresAt.Unix()
	}
	return &UpstreamAuthSessionSecret{Provider: UpstreamProviderNewAPI, Data: data}, nil
}
func (s newAPIAuthStrategy) ClassifyAuthError(err error) UpstreamAuthErrorCategory {
	if errors.Is(err, errUpstreamAuthHandleExpired) {
		return UpstreamAuthErrorExpired
	}
	var upstream *newAPIHTTPError
	if errors.As(err, &upstream) {
		if upstream.Code == "ACCESS_TOKEN_SCOPE_DENIED" {
			return UpstreamAuthErrorUnknown
		}
		switch {
		case upstream.Status == http.StatusUnauthorized:
			return UpstreamAuthErrorUnauthorized
		case upstream.Status == http.StatusConflict && (upstream.Path == newAPILoginPath || upstream.Path == newAPIRefreshPath):
			return UpstreamAuthErrorConflict
		case upstream.Status == http.StatusForbidden:
			return UpstreamAuthErrorPermanent
		default:
			return UpstreamAuthErrorUnknown
		}
	}
	if err != nil {
		var urlErr *url.Error
		if errors.As(err, &urlErr) || errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) {
			return UpstreamAuthErrorTransport
		}
	}
	return classifyHTTPAuthError(err)
}

func newAPIHandle(session *newAPISession) *UpstreamAuthHandle {
	if session == nil {
		return nil
	}
	cookie, token := "", ""
	if session.client != nil && session.client.Jar != nil {
		if u, err := url.Parse(session.rootURL); err == nil {
			parts := make([]string, 0, len(session.client.Jar.Cookies(u)))
			for _, item := range session.client.Jar.Cookies(u) {
				parts = append(parts, item.Name+"="+item.Value)
			}
			cookie = strings.Join(parts, "; ")
		}
	}
	if session.client != nil {
		if transport, ok := session.client.Transport.(newAPIAuthTransport); ok {
			if cookie == "" {
				cookie = strings.TrimSpace(transport.cookie)
			}
			token = transport.accessToken
		}
	}
	return &UpstreamAuthHandle{Value: newAPIAuthValue{Session: session, Cookie: cookie, AccessToken: token, UserID: session.userID}, ExpiresAt: session.expiresAt}
}

func newAPIAuthSession(_ context.Context, cfg *UpstreamConfig, proxy string, userID int64, cookie, token string) (*newAPISession, error) {
	rootURL, err := normalizeSub2APIBaseURL(cfg.SiteURL)
	if err != nil {
		return nil, err
	}
	normalizedProxyURL, err := normalizeSub2APIProxyURL(proxy)
	if err != nil {
		return nil, err
	}
	sharedClient, err := sub2APIHTTPClient(normalizedProxyURL)
	if err != nil {
		return nil, err
	}
	// httpclient.GetClient returns a process-wide pooled client. NewAPI sessions
	// attach provider-specific cookies and bearer tokens, so mutate a shallow
	// copy instead of contaminating the shared client used by Sub2API.
	clientCopy := *sharedClient
	client := &clientCopy
	restrictNewAPIAuthRedirects(client, rootURL)
	base := client.Transport
	if base == nil {
		base = http.DefaultTransport
	}
	jar, jarErr := newAPICookieJar(rootURL)
	if jarErr != nil {
		return nil, jarErr
	}
	client.Jar = jar
	if cookie != "" {
		parsed, parseErr := url.Parse(rootURL)
		if parseErr != nil {
			return nil, parseErr
		}
		refreshURL, err := buildSub2APIURL(rootURL, newAPIRefreshPath)
		if err != nil {
			return nil, err
		}
		refreshEndpoint, err := url.Parse(refreshURL)
		if err != nil {
			return nil, err
		}
		cookieRequest := &http.Request{Header: http.Header{"Cookie": []string{cookie}}}
		for _, item := range cookieRequest.Cookies() {
			item.Path = "/"
			if item.Name == newAPIRefreshCookieName {
				item.Path = refreshEndpoint.Path[:strings.LastIndex(refreshEndpoint.Path, "/")]
			}
			client.Jar.SetCookies(parsed, []*http.Cookie{item})
		}
	}
	if token != "" {
		client.Transport = newAPIAuthTransport{base: base, accessToken: newAPIBearerAuthorization(token)}
	}
	session := &newAPISession{rootURL: rootURL, userID: userID, client: client}
	setNewAPIAuthMetadata(session, newAPILoginData{AccessToken: token})
	return session, nil
}

type sub2APIAuthValue struct {
	Session      *sub2APIUserLoginSession
	AccessToken  string
	RefreshToken string
}
type sub2APIAuthStrategy struct {
	service         *Sub2APIUpstreamRateSyncService
	kedayaPassword  func(*UpstreamConfig) (string, error)
	sessionProvider string
}

func (s sub2APIAuthStrategy) provider() string {
	if s.sessionProvider != "" {
		return s.sessionProvider
	}
	return UpstreamProviderSub2API
}

func (s sub2APIAuthStrategy) DurableAuthLifecycle() bool {
	return s.kedayaPassword != nil
}

func (s sub2APIAuthStrategy) Fingerprint(cfg *UpstreamConfig) string {
	return UpstreamAuthCredentialFingerprint(cfg)
}
func (s sub2APIAuthStrategy) CanLogin(cfg *UpstreamConfig) bool {
	return cfg != nil && cfg.AuthMode != UpstreamAuthModeManualJWT
}
func (s sub2APIAuthStrategy) Seed(ctx context.Context, cfg *UpstreamConfig, proxy string) (*UpstreamAuthHandle, error) {
	if s.CanLogin(cfg) {
		return nil, nil
	}
	target, err := s.target(ctx, cfg, proxy)
	if err != nil {
		return nil, err
	}
	client, err := target.managementClient()
	if err != nil {
		return nil, err
	}
	var refreshedTokens *sub2APIRefreshData
	if target.accessToken == "" && target.refreshToken != "" {
		refreshed, refreshErr := s.service.refreshSub2APIToken(ctx, client, target)
		if refreshErr != nil {
			return nil, refreshErr
		}
		refreshedTokens = refreshed
		target.accessToken, target.refreshToken, target.tokenExpiresAt = refreshed.AccessToken, refreshed.RefreshToken, refreshed.ExpiresAt
	}
	if target.accessToken == "" {
		return nil, errors.New("sub2api access token unavailable")
	}
	if target.kedaya {
		// The session manager must checkpoint rotated tokens before listing keys.
		return &UpstreamAuthHandle{Value: sub2APIAuthValue{AccessToken: target.accessToken, RefreshToken: target.refreshToken}, ExpiresAt: target.tokenExpiresAt, Refreshed: refreshedTokens != nil}, nil
	}
	session, err := s.service.fetchSessionWithToken(ctx, client, target.rootURL, target.accessToken)
	if errors.Is(err, errSub2APIAccessTokenMayBeStale) && target.refreshToken != "" && refreshedTokens == nil {
		refreshed, refreshErr := s.service.refreshSub2APIToken(ctx, client, target)
		if refreshErr != nil {
			return nil, fmt.Errorf("refresh sub2api token failed: %w", refreshErr)
		}
		refreshedTokens = refreshed
		target.accessToken, target.refreshToken, target.tokenExpiresAt = refreshed.AccessToken, refreshed.RefreshToken, refreshed.ExpiresAt
		session, err = s.service.fetchSessionWithToken(ctx, client, target.rootURL, target.accessToken)
	}
	if err != nil {
		return nil, err
	}
	return &UpstreamAuthHandle{Value: sub2APIAuthValue{Session: session, AccessToken: target.accessToken, RefreshToken: target.refreshToken}, ExpiresAt: target.tokenExpiresAt, Refreshed: refreshedTokens != nil}, nil
}
func (s sub2APIAuthStrategy) target(ctx context.Context, cfg *UpstreamConfig, proxy string) (sub2APISyncTarget, error) {
	account := newSub2APIConfigSyncAccount(cfg)
	if s.kedayaPassword != nil {
		return newSub2APISyncTarget(account, proxy)
	}
	return s.service.newSub2APISyncTarget(ctx, account, proxy)
}
func (s sub2APIAuthStrategy) Restore(ctx context.Context, cfg *UpstreamConfig, proxy string, secret *UpstreamAuthSessionSecret) (*UpstreamAuthHandle, error) {
	if secret == nil || secret.Provider != s.provider() {
		return nil, errors.New("invalid sub2api session secret")
	}
	token, _ := secret.Data["access_token"].(string)
	refresh, _ := secret.Data["refresh_token"].(string)
	target, err := s.target(ctx, cfg, proxy)
	if err != nil {
		return nil, err
	}
	// Prefer non-empty persisted tokens, but do not let an older partial session
	// erase a usable token that is still present in the current configuration.
	if persisted := strings.TrimSpace(token); persisted != "" {
		if target.kedaya && persisted != target.accessToken {
			target.tokenExpiresAt = sub2APIJWTExpiresAt(persisted)
		}
		target.accessToken = persisted
	}
	if persisted := strings.TrimSpace(refresh); persisted != "" {
		target.refreshToken = persisted
	}
	token, refresh = target.accessToken, target.refreshToken
	if target.kedaya {
		if token == "" && refresh == "" {
			return nil, errSub2APIAccessTokenMayBeStale
		}
		return &UpstreamAuthHandle{Value: sub2APIAuthValue{AccessToken: token, RefreshToken: refresh}, ExpiresAt: target.tokenExpiresAt, Authenticated: true}, nil
	}
	client, err := target.managementClient()
	if err != nil {
		return nil, err
	}
	session, err := s.service.fetchSessionWithToken(ctx, client, target.rootURL, token)
	refreshed := false
	if errors.Is(err, errSub2APIAccessTokenMayBeStale) && strings.TrimSpace(refresh) != "" {
		refreshedTokens, refreshErr := s.service.refreshSub2APIToken(ctx, client, target)
		if refreshErr != nil {
			return nil, fmt.Errorf("refresh sub2api token failed: %w", refreshErr)
		}
		token, refresh = refreshedTokens.AccessToken, refreshedTokens.RefreshToken
		target.tokenExpiresAt = refreshedTokens.ExpiresAt
		session, err = s.service.fetchSessionWithToken(ctx, client, target.rootURL, token)
		refreshed = true
	}
	if err != nil {
		return nil, err
	}
	handle := &UpstreamAuthHandle{Value: sub2APIAuthValue{Session: session, AccessToken: token, RefreshToken: refresh}, ExpiresAt: target.tokenExpiresAt, Refreshed: refreshed}
	handle.Authenticated = true
	return handle, nil
}
func (s sub2APIAuthStrategy) Login(ctx context.Context, cfg *UpstreamConfig, proxy string) (*UpstreamAuthHandle, error) {
	target, err := s.target(ctx, cfg, proxy)
	if err != nil {
		return nil, err
	}
	if target.kedaya {
		if !s.CanLogin(cfg) || s.kedayaPassword == nil {
			return nil, errors.New("kedaya password login unavailable in this authentication mode")
		}
		target.password, err = s.kedayaPassword(cfg)
		if err != nil || target.password == "" {
			return nil, errors.New("kedaya channel password unavailable")
		}
	}
	client, err := target.managementClient()
	if err != nil {
		return nil, err
	}
	loginData, err := s.service.loginSub2APIUserTokens(ctx, client, target)
	if err != nil {
		return nil, err
	}
	if target.kedaya {
		return &UpstreamAuthHandle{Value: sub2APIAuthValue{AccessToken: loginData.AccessToken, RefreshToken: loginData.RefreshToken}, ExpiresAt: loginData.ExpiresAt, Authenticated: true}, nil
	}
	session, err := s.service.fetchSessionWithToken(ctx, client, target.rootURL, loginData.AccessToken)
	if err != nil {
		return nil, err
	}
	return &UpstreamAuthHandle{Value: sub2APIAuthValue{Session: session, AccessToken: loginData.AccessToken, RefreshToken: loginData.RefreshToken}, ExpiresAt: loginData.ExpiresAt, Authenticated: true}, nil
}
func (s sub2APIAuthStrategy) Refresh(ctx context.Context, cfg *UpstreamConfig, proxy string, handle *UpstreamAuthHandle) (*UpstreamAuthHandle, error) {
	value, ok := handle.Value.(sub2APIAuthValue)
	if !ok {
		return nil, errors.New("invalid sub2api auth handle")
	}
	target, err := s.target(ctx, cfg, proxy)
	if err != nil {
		return nil, err
	}
	if value.RefreshToken == "" {
		return nil, errors.New("sub2api refresh token unavailable")
	}
	// For restored user-login sessions the current upstream config stores only
	// email/password; the usable refresh token lives in the encrypted session
	// handle. Pass that token into the refresh request target explicitly.
	target.accessToken = strings.TrimSpace(value.AccessToken)
	target.refreshToken = strings.TrimSpace(value.RefreshToken)
	client, err := target.managementClient()
	if err != nil {
		return nil, err
	}
	refreshed, err := s.service.refreshSub2APIToken(ctx, client, target)
	if err != nil {
		return nil, err
	}
	if target.kedaya {
		return &UpstreamAuthHandle{Value: sub2APIAuthValue{AccessToken: refreshed.AccessToken, RefreshToken: refreshed.RefreshToken}, ExpiresAt: refreshed.ExpiresAt, Refreshed: true}, nil
	}
	session, err := s.service.fetchSessionWithToken(ctx, client, target.rootURL, refreshed.AccessToken)
	if err != nil {
		return nil, err
	}
	return &UpstreamAuthHandle{Value: sub2APIAuthValue{Session: session, AccessToken: refreshed.AccessToken, RefreshToken: refreshed.RefreshToken}, ExpiresAt: refreshed.ExpiresAt, Refreshed: true}, nil
}
func (s sub2APIAuthStrategy) Serialize(handle *UpstreamAuthHandle) (*UpstreamAuthSessionSecret, error) {
	value, ok := handle.Value.(sub2APIAuthValue)
	if !ok {
		return nil, errors.New("invalid sub2api auth handle")
	}
	return &UpstreamAuthSessionSecret{Provider: s.provider(), Data: map[string]any{"access_token": value.AccessToken, "refresh_token": value.RefreshToken}}, nil
}
func (s sub2APIAuthStrategy) ClassifyAuthError(err error) UpstreamAuthErrorCategory {
	return classifyHTTPAuthError(err)
}

func classifyHTTPAuthError(err error) UpstreamAuthErrorCategory {
	if err == nil {
		return UpstreamAuthErrorUnknown
	}
	text := strings.ToLower(err.Error())
	switch {
	case strings.Contains(text, "409") || strings.Contains(text, "session limit"):
		return UpstreamAuthErrorConflict
	case strings.Contains(text, "401") || strings.Contains(text, "unauthorized") || strings.Contains(text, "rejected") || strings.Contains(text, "expired") || strings.Contains(text, "stale"):
		return UpstreamAuthErrorUnauthorized
	case strings.Contains(text, "timeout") || strings.Contains(text, "connection"):
		return UpstreamAuthErrorTransport
	default:
		return UpstreamAuthErrorUnknown
	}
}

func int64FromAny(value any) int64 {
	switch v := value.(type) {
	case int64:
		return v
	case int:
		return int64(v)
	case float64:
		return int64(v)
	case string:
		var n int64
		_, _ = fmt.Sscan(v, &n)
		return n
	default:
		return 0
	}
}
