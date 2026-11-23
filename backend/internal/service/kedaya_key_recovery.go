package service

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"
)

func (s *UpstreamConfigService) recoverKedayaSealedKeys(ctx context.Context, cfg *UpstreamConfig, proxyURL string, snapshot *upstreamProviderSnapshot, existing []UpstreamKey) {
	if !isKedayaKeySealOrigin(cfg.SiteURL) || !snapshot.KeysComplete {
		return
	}
	legacyPasswordPath := ""
	if cfg.Provider != UpstreamProviderKedaya {
		channelID, _ := strconv.ParseInt(os.Getenv("KEDAYA_KEY_SEAL_CHANNEL_ID"), 10, 64)
		legacyPasswordPath = os.Getenv("KEDAYA_KEY_SEAL_PASSWORD_FILE")
		if channelID <= 0 || cfg.ID != channelID || legacyPasswordPath == "" {
			return
		}
	}
	if _, ok := s.repo.(upstreamSealedCredentialSyncRepository); !ok {
		return
	}
	if snapshot.sealAccessToken == "" {
		snapshot.Warnings = append(snapshot.Warnings, "kedaya sealed key recovery: upstream session unavailable")
		return
	}
	previous := make(map[int64]UpstreamKey, len(existing))
	for _, key := range existing {
		if key.RemoteKeyID != nil {
			previous[*key.RemoteKeyID] = key
		}
	}
	var candidates []int
	for i, key := range snapshot.Keys {
		if !key.RemoteHasSealedSecret || key.RemoteKeyID == nil || *key.RemoteKeyID <= 0 || key.Key != "" || key.RemoteKeyPrefix == "" {
			continue
		}
		old, found := previous[*key.RemoteKeyID]
		observed := sub2APICredentialObservation{Prefix: key.RemoteKeyPrefix, Masked: key.RemoteKeyMasked, RotatedAt: key.RemoteKeyRotatedAt, BoundRotation: readSub2APICredentialObservation(old.Extra).BoundRotation}
		if !found || old.Key == "" || UpstreamKeyCredentialNeedsBinding(old.Extra) ||
			!matchesSub2APICredentialDisplay(old.Key, observed) || sub2APICredentialRotated(old, observed) {
			candidates = append(candidates, i)
		}
	}
	if len(candidates) == 0 {
		return
	}
	password, verificationPassword, err := s.kedayaRecoveryPasswords(cfg, legacyPasswordPath)
	if err != nil {
		snapshot.Warnings = append(snapshot.Warnings, "kedaya sealed key recovery: "+err.Error())
		return
	}
	client, err := sub2APIHTTPClient(proxyURL)
	if err != nil {
		snapshot.Warnings = append(snapshot.Warnings, "kedaya sealed key recovery: upstream client unavailable")
		return
	}
	s.recoverKedayaKeyCandidates(ctx, client, cfg, snapshot, previous, candidates, password, verificationPassword)
}

func (s *UpstreamConfigService) kedayaRecoveryPasswords(cfg *UpstreamConfig, legacyPasswordPath string) (string, string, error) {
	if cfg.Provider == UpstreamProviderKedaya {
		password, err := s.kedayaPassword(cfg)
		if err != nil || password == "" {
			return "", "", errors.New("channel password unavailable")
		}
		return password, password, nil
	}
	password, err := readKedayaSealPassword(legacyPasswordPath)
	if err != nil {
		return "", "", errors.New("password file unavailable or invalid")
	}
	verificationPassword := password
	if path := os.Getenv("KEDAYA_KEY_REVEAL_PASSWORD_FILE"); path != "" {
		verificationPassword, err = readKedayaSealPassword(path)
		if err != nil {
			return "", "", errors.New("verification password file unavailable or invalid")
		}
	}
	return password, verificationPassword, nil
}

func (s *UpstreamConfigService) recoverKedayaKeyCandidates(ctx context.Context, client *http.Client, cfg *UpstreamConfig, snapshot *upstreamProviderSnapshot, previous map[int64]UpstreamKey, candidates []int, password, verificationPassword string) {
	provider := &Sub2APIUpstreamRateSyncService{}
	recoveryCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	const maxAttempts = 8
	start := s.kedayaRecoveryOffset.Load()
	for offset := range candidates {
		if recoveryCtx.Err() != nil || offset >= maxAttempts {
			snapshot.Warnings = append(snapshot.Warnings, "kedaya sealed key recovery: remaining keys deferred to the next sync")
			break
		}
		s.kedayaRecoveryOffset.Add(1)
		i := candidates[(start+uint64(offset))%uint64(len(candidates))]
		key := &snapshot.Keys[i]
		remoteID := *key.RemoteKeyID
		old := previous[remoteID]
		probeKey := *key
		probeKey.BaseURL = old.BaseURL
		forwarding := sub2APICredentialForwardingURL(cfg, &probeKey)
		if !kedayaRecoveryUsesHTTPS(forwarding) {
			snapshot.Warnings = append(snapshot.Warnings, fmt.Sprintf("kedaya key %d: forwarding endpoint must use HTTPS", remoteID))
			continue
		}
		seal, err := provider.fetchKedayaKeySeal(recoveryCtx, client, cfg.SiteURL, snapshot.sealAccessToken, remoteID, key.RemoteSealAuthFactor, verificationPassword)
		if err != nil {
			snapshot.Warnings = append(snapshot.Warnings, fmt.Sprintf("kedaya key %d: %s", remoteID, kedayaKeyRecoveryFailure(err)))
			if errors.Is(err, errKedayaKeySealPaused) || errors.Is(err, errKedayaKeySealUnauthorized) {
				break
			}
			continue
		}
		secret, err := openKedayaKeySeal(seal, password)
		observation := sub2APICredentialObservation{Prefix: key.RemoteKeyPrefix, Masked: key.RemoteKeyMasked}
		if err != nil || !validKedayaRecoveredKey(secret, observation) {
			snapshot.Warnings = append(snapshot.Warnings, fmt.Sprintf("kedaya key %d: sealed credential could not be verified", remoteID))
			continue
		}
		rate, err := verifySub2APICredentialAt(recoveryCtx, client, forwarding, secret)
		if err != nil || (rate == nil && key.SourceRateMultiplier == nil && old.SourceRateMultiplier == nil) {
			snapshot.Warnings = append(snapshot.Warnings, fmt.Sprintf("kedaya key %d: forwarding credential or group rate could not be verified", remoteID))
			continue
		}
		latest, err := provider.fetchKedayaKeyDetail(recoveryCtx, client, cfg.SiteURL, snapshot.sealAccessToken, remoteID)
		if err != nil || !sameKedayaKeyVersion(*key, latest) {
			snapshot.Warnings = append(snapshot.Warnings, fmt.Sprintf("kedaya key %d: upstream key changed or could not be confirmed", remoteID))
			continue
		}
		if rate != nil {
			key.SourceRateMultiplier = rate
		}
		key.ID, key.BaseURL = old.ID, old.BaseURL
		key.PreviousCredentialHash = old.KeyHash
		key.Key, key.KeyHash = secret, HashUpstreamKey(secret)
		key.RecoveredFromSeal = true
		snapshot.sealedRecoveryConfig = cfg
	}
}

func kedayaRecoveryUsesHTTPS(forwarding string) bool {
	endpoint, err := url.Parse(forwarding)
	return err == nil && endpoint.Scheme == "https" && endpoint.Hostname() != "" && endpoint.User == nil
}

func readKedayaSealPassword(path string) (string, error) {
	info, err := os.Stat(path)
	if err != nil || !info.Mode().IsRegular() {
		return "", errors.New("invalid password file")
	}
	file, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer func() { _ = file.Close() }()
	const maxPasswordBytes = 1024
	data, err := io.ReadAll(io.LimitReader(file, maxPasswordBytes+3))
	defer clear(data)
	if err != nil {
		return "", err
	}
	password := strings.TrimSuffix(strings.TrimSuffix(string(data), "\n"), "\r")
	if password == "" || len(password) > maxPasswordBytes || strings.ContainsAny(password, "\x00\r\n") {
		return "", errors.New("invalid password file")
	}
	return password, nil
}

func validKedayaRecoveredKey(secret string, observation sub2APICredentialObservation) bool {
	return len(secret) >= 8 && len(secret) <= 512 && !isMaskedUpstreamKey(secret) &&
		!strings.ContainsAny(secret, " \r\n\t\x00") && matchesSub2APICredentialDisplay(secret, observation)
}

func sameKedayaKeyVersion(expected UpstreamKey, current sub2APIUpstreamKey) bool {
	if expected.RemoteKeyID == nil || *expected.RemoteKeyID != current.ID || !current.HasSealedSecret ||
		strings.EqualFold(current.Status, "inactive") || strings.EqualFold(current.Status, StatusAPIKeyDisabled) ||
		expected.RemoteSealAuthFactor != current.SealAuthFactor {
		return false
	}
	prefix, masked := sub2APIRemoteKeyDisplay(current)
	if prefix != expected.RemoteKeyPrefix || masked != expected.RemoteKeyMasked {
		return false
	}
	if expected.RemoteKeyRotatedAt == nil || current.KeyRotatedAt == nil {
		return expected.RemoteKeyRotatedAt == nil && current.KeyRotatedAt == nil
	}
	return expected.RemoteKeyRotatedAt.Equal(*current.KeyRotatedAt)
}

func kedayaKeyRecoveryFailure(err error) string {
	switch {
	case errors.Is(err, errKedayaKeySealNotFound):
		return "current credential is not sealed"
	case errors.Is(err, errKedayaKeySealPaused):
		return "upstream rate limit reached"
	case errors.Is(err, errKedayaKeySealUnauthorized):
		return "upstream verification failed"
	case errors.Is(err, errKedayaKeySealUnsupported):
		return "upstream verification requires interaction or a supported authorization method"
	default:
		return "sealed credential could not be fetched"
	}
}

type upstreamRefreshedTokenCASRepository interface {
	SaveRefreshedTokensIfCurrent(ctx context.Context, config *UpstreamConfig, accessToken, refreshToken string, expiresAt *time.Time) error
}

func (s *UpstreamConfigService) saveSyncRefreshedTokens(ctx context.Context, cfg *UpstreamConfig, accessToken, refreshToken string, expiresAt *time.Time) error {
	if cfg.Provider == UpstreamProviderKedaya && cfg.AuthMode == UpstreamAuthModeUserLogin {
		return nil // The auth session manager owns tokens for password login.
	}
	if repo, ok := s.repo.(upstreamRefreshedTokenCASRepository); ok && isKedayaKeySealOrigin(cfg.SiteURL) {
		if err := repo.SaveRefreshedTokensIfCurrent(ctx, cfg, accessToken, refreshToken, expiresAt); err != nil {
			return err
		}
		cfg.Credentials = mergePreservingUpstreamSecrets(cfg.Credentials, nil)
		cfg.Credentials[AccountCredentialSub2APIAccessToken] = accessToken
		cfg.Credentials[AccountCredentialSub2APIRefreshToken] = refreshToken
		return nil
	}
	return s.repo.SaveRefreshedTokens(ctx, cfg.ID, accessToken, refreshToken, expiresAt)
}
