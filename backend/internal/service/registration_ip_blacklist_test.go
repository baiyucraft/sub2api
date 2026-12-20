//go:build unit

package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/config"
	infraerrors "github.com/Wei-Shaw/sub2api/internal/pkg/errors"
	"github.com/Wei-Shaw/sub2api/internal/pkg/ip"
	"github.com/stretchr/testify/require"
)

type registrationIPRepo struct {
	*settingRepoStub
	writes   int
	conflict bool
}

func (r *registrationIPRepo) CompareAndSwapRegistrationIPBlacklist(_ context.Context, previous, next string) (bool, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.conflict || r.values[SettingKeyRegistrationIPBlacklist] != previous {
		return false, nil
	}
	r.values[SettingKeyRegistrationIPBlacklist] = next
	r.writes++
	return true, nil
}

func TestRegistrationIPImportAndUnblock(t *testing.T) {
	ctx := context.Background()
	repo := &registrationIPRepo{settingRepoStub: &settingRepoStub{values: map[string]string{}}}
	settings := NewSettingService(repo, &config.Config{})
	auth := &AuthService{settingService: NewSettingService(repo, &config.Config{})}
	check := func(addr string) error { return auth.checkRegistrationIP(WithRegistrationIP(ctx, addr)) }
	require.NoError(t, check(""))
	input := "\ufeff 192.0.2.1 \r\n::ffff:192.0.2.1\n192.0.2.1/32\n2001:0DB8:0001::/48\n\n198.51.100.44/24\r::ffff:198.51.100.0/120\n::ffff:0:0/95\n2001:db8::1/128\n2001:db8::1\ninvalid\n192.0.2.1:443\nfe80::1%zone\n192.0.2.1/34\n" + strings.Repeat("x", 65)
	result, err := settings.ImportRegistrationIPs(ctx, input)
	require.NoError(t, err)
	require.Equal(t, []string{"192.0.2.1", "2001:db8:1::/48", "198.51.100.0/24", "2001:db8::1"}, result.Entries)
	require.Equal(t, 4, result.Added)
	require.Equal(t, 3, result.Duplicates)
	require.Equal(t, 7, result.Invalid)
	require.Equal(t, []RegistrationIPIssue{{2, "duplicate"}, {3, "duplicate"}, {6, "host_bits"}, {8, "mapped_prefix"}, {10, "duplicate"}, {11, "invalid_ip"}, {12, "invalid_ip"}, {13, "zone"}, {14, "invalid_cidr"}, {15, "too_long"}}, result.Issues)
	for _, addr := range []string{"192.0.2.1", "::ffff:c000:201", "2001:db8:1:1234::9", "198.51.100.0", "::ffff:198.51.100.255", "2001:db8::1"} {
		require.ErrorIs(t, check(addr), ErrRegistrationIPBlocked, addr)
	}
	for _, addr := range []string{"192.0.2.2", "2001:db8:2::1", "198.51.101.0", "2001:db8::2"} {
		require.NoError(t, check(addr), addr)
	}
	require.ErrorIs(t, check(""), ErrServiceUnavailable)
	again, err := settings.ImportRegistrationIPs(ctx, input)
	require.NoError(t, err)
	require.Zero(t, again.Added)
	require.Equal(t, 7, again.Duplicates)
	require.Equal(t, 1, repo.writes)
	_, err = settings.RemoveRegistrationIP(ctx, "198.51.100.55/24")
	require.Error(t, err)
	require.ErrorIs(t, check("198.51.100.25"), ErrRegistrationIPBlocked)
	_, err = settings.RemoveRegistrationIP(ctx, "198.51.100.0/24")
	require.NoError(t, err)
	require.NoError(t, check("198.51.100.25"))
	require.ErrorIs(t, check("192.0.2.1"), ErrRegistrationIPBlocked)
	_, err = settings.ImportRegistrationIPs(ctx, "203.0.113.88")
	require.NoError(t, err)
	require.ErrorIs(t, check("203.0.113.88"), ErrRegistrationIPBlocked)
	require.ErrorIs(t, check("192.0.2.1"), ErrRegistrationIPBlocked)
}

func TestRegistrationIPBulkLimitsAndAtomicity(t *testing.T) {
	ctx := context.Background()
	repo := &registrationIPRepo{settingRepoStub: &settingRepoStub{values: map[string]string{SettingKeyRegistrationIPBlacklist: `["192.0.2.1"]`}}}
	settings := NewSettingService(repo, &config.Config{})
	var batch strings.Builder
	for i := 1; i < MaxRegistrationIPRules; i++ {
		fmt.Fprintf(&batch, "2001:db8::%x\n", i)
	}
	result, err := settings.ImportRegistrationIPs(ctx, batch.String())
	require.NoError(t, err)
	require.Equal(t, MaxRegistrationIPRules-1, result.Added)
	require.Len(t, result.Entries, MaxRegistrationIPRules)
	result, err = settings.ImportRegistrationIPs(ctx, batch.String())
	require.NoError(t, err)
	require.Equal(t, MaxRegistrationIPRules-1, result.Duplicates)
	for _, input := range []string{"  \n", strings.Repeat("x", MaxRegistrationIPImportBytes+1), strings.Repeat("x\n", MaxRegistrationIPRules+1), "203.0.113.1\n203.0.113.2"} {
		_, err = settings.ImportRegistrationIPs(ctx, input)
		require.True(t, infraerrors.IsBadRequest(err))
	}
	result, err = settings.ImportRegistrationIPs(ctx, "bad\n192.0.2.33/24")
	require.NoError(t, err)
	require.Equal(t, 2, result.Invalid)
	require.Equal(t, 1, repo.writes)
	repo.conflict = true
	_, err = settings.RemoveRegistrationIP(ctx, "192.0.2.1")
	require.True(t, infraerrors.IsConflict(err))
	list, err := settings.GetRegistrationIPBlacklist(ctx)
	require.NoError(t, err)
	require.Len(t, list.Entries, MaxRegistrationIPRules)
	require.Equal(t, "192.0.2.1", list.Entries[0])
}

func TestRegistrationIPReadFailureDoesNotClearList(t *testing.T) {
	ctx := WithRegistrationIP(context.Background(), "192.0.2.1")
	repo := &registrationIPRepo{settingRepoStub: &settingRepoStub{values: map[string]string{}}}
	auth := &AuthService{settingService: NewSettingService(repo, &config.Config{})}
	for _, raw := range []string{"", "null", "bad", `["192.0.2.1/24"]`} {
		repo.values[SettingKeyRegistrationIPBlacklist] = raw
		require.ErrorIs(t, auth.checkRegistrationIP(ctx), ErrServiceUnavailable)
		_, err := auth.settingService.ImportRegistrationIPs(ctx, "192.0.2.1")
		require.ErrorIs(t, err, ErrServiceUnavailable)
	}
	repo.err = errors.New("unavailable")
	require.ErrorIs(t, auth.checkRegistrationIP(ctx), ErrServiceUnavailable)
	require.Zero(t, repo.writes)
}

func TestRegistrationIPBlocksOnlyNewAccountsAndSignupCodes(t *testing.T) {
	const email = "new@example.com"
	ctx := WithRegistrationIP(context.Background(), "192.0.2.25")
	values := map[string]string{SettingKeyRegistrationEnabled: "true", SettingKeyEmailVerifyEnabled: "true", SettingKeyRegistrationIPBlacklist: `["192.0.2.0/24"]`}
	repo := &userRepoStub{nextID: 41}
	auth := newAuthService(repo, values, nil, nil)
	auth.refreshTokenCache = &refreshTokenCacheStub{}
	// No workers or mail transport. Check the actual queue boundary.
	queue := make(chan EmailTask, 4)
	auth.emailQueueService = &EmailQueueService{taskChan: queue}
	allowed := WithRegistrationIP(ctx, "198.51.100.1")
	_, err := auth.SendVerifyCodeAsync(allowed, email)
	require.NoError(t, err)
	require.Len(t, queue, 1)
	require.Equal(t, TaskTypeVerifyCode, (<-queue).TaskType)
	require.ErrorIs(t, auth.SendVerifyCode(ctx, email), ErrRegistrationIPBlocked)
	for range 2 {
		_, err := auth.SendVerifyCodeAsync(ctx, email)
		require.ErrorIs(t, err, ErrRegistrationIPBlocked)
		_, err = auth.SendPendingOAuthVerifyCode(ctx, email)
		require.ErrorIs(t, err, ErrRegistrationIPBlocked)
	}
	require.Empty(t, queue)
	_, _, err = auth.RegisterWithVerification(ctx, email, "password", "123456", "promo", "invite", "referrer")
	require.ErrorIs(t, err, ErrRegistrationIPBlocked)
	_, _, err = auth.RegisterOAuthEmailAccount(ctx, email, "password", "123456", "", "wechat")
	require.ErrorIs(t, err, ErrRegistrationIPBlocked)
	_, _, err = auth.RegisterVerifiedOAuthEmailAccount(ctx, email, "password", "", "google")
	require.ErrorIs(t, err, ErrRegistrationIPBlocked)
	_, _, err = auth.LoginOrRegisterOAuth(ctx, email, "new")
	require.ErrorIs(t, err, ErrRegistrationIPBlocked)
	_, _, err = auth.LoginOrRegisterOAuthWithTokenPair(ctx, email, "new", "", "", "linuxdo")
	require.ErrorIs(t, err, ErrRegistrationIPBlocked)
	require.Empty(t, repo.created)
	require.Zero(t, repo.guardedCreates)
	require.NoError(t, auth.validateRegistrationEmailPolicy(ctx, email))
	values[SettingKeyEmailVerifyEnabled] = "false"
	_, existing, err := auth.Register(allowed, email, "password")
	require.NoError(t, err)
	repo.user = existing
	token, user, err := auth.Login(ctx, email, "password")
	require.NoError(t, err)
	require.Equal(t, existing.ID, user.ID)
	claims, err := auth.ValidateToken(token)
	require.NoError(t, err)
	require.Equal(t, existing.ID, claims.UserID)
	_, user, err = auth.LoginOrRegisterOAuthWithTokenPair(ctx, email, "new", "", "", "linuxdo")
	require.NoError(t, err)
	require.Equal(t, existing.ID, user.ID)
	require.Len(t, repo.created, 1)
	values[SettingKeyEmailVerifyEnabled] = "true"
	values[SettingKeyPasswordResetEnabled] = "true"
	require.NoError(t, auth.RequestPasswordResetAsync(ctx, email, "https://example.com"))
	require.Len(t, queue, 1)
	require.Equal(t, TaskTypePasswordReset, (<-queue).TaskType)
	public, err := auth.settingService.GetPublicSettings(ctx)
	require.NoError(t, err)
	data, err := json.Marshal(public)
	require.NoError(t, err)
	require.NotContains(t, string(data), SettingKeyRegistrationIPBlacklist)
	require.NotContains(t, string(data), "192.0.2.")
}

func TestRegistrationIPDoesNotAffectAdminUserCreationOrKeyACL(t *testing.T) {
	ctx := WithRegistrationIP(t.Context(), "192.0.2.7")
	repo := &userRepoStub{nextID: 7}
	auth := newAuthService(repo, map[string]string{SettingKeyRegistrationIPBlacklist: `["192.0.2.0/24"]`}, nil, nil)
	require.ErrorIs(t, auth.checkRegistrationIP(ctx), ErrRegistrationIPBlocked)
	administrator := &adminServiceImpl{userRepo: repo, settingService: auth.settingService}
	user, err := administrator.CreateUser(ctx, &CreateUserInput{Email: "managed@example.com", Password: "strong-pass"})
	require.NoError(t, err)
	keys, cache := newCreateLimitStubs()
	svc := newCreateLimitService(keys, cache, 0, 0)
	key, err := svc.Create(ctx, user.ID, CreateAPIKeyRequest{Name: "test", IPBlacklist: []string{"203.0.113.9"}})
	require.NoError(t, err)
	allowed, _ := ip.CheckIPRestrictionWithCompiledRules("192.0.2.7", key.CompiledIPWhitelist, key.CompiledIPBlacklist)
	require.True(t, allowed)
	allowed, _ = ip.CheckIPRestrictionWithCompiledRules("203.0.113.9", key.CompiledIPWhitelist, key.CompiledIPBlacklist)
	require.False(t, allowed)
}
