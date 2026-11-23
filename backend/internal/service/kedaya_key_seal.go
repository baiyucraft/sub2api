package service

import (
	"bytes"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/pbkdf2"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strconv"
	"strings"
)

const (
	kedayaKeySealOrigin     = "https://kedaya.ai"
	kedayaKeySealIterations = 310000
	kedayaKeySealSaltBytes  = 16
	kedayaKeySealIVBytes    = 12
	kedayaKeySealTagBytes   = 16
	kedayaKeyMaxBytes       = 128
	kedayaKeyReplyMaxBytes  = 16 * 1024
)

var (
	errKedayaKeySealNotFound     = errors.New("kedaya key seal not found")
	errKedayaKeySealPaused       = errors.New("kedaya key recovery temporarily unavailable")
	errKedayaKeySealUnauthorized = errors.New("kedaya key recovery not authorized")
	errKedayaKeySealUnsupported  = errors.New("kedaya key recovery protocol is unsupported")
	errKedayaKeySealFetch        = errors.New("kedaya key request failed")
	errKedayaKeySealFormat       = errors.New("invalid kedaya key seal format")
	errKedayaKeySealDecrypt      = errors.New("kedaya key seal could not be opened")
)

type kedayaKeySeal struct {
	Version int              `json:"version"`
	KDF     kedayaKeySealKDF `json:"kdf"`
	Sealed  string           `json:"sealed"`
}

type kedayaKeySealKDF struct {
	Algorithm  string `json:"algo"`
	Iterations int    `json:"iterations"`
	Salt       string `json:"salt"`
}

func openKedayaKeySeal(seal kedayaKeySeal, password string) (string, error) {
	if seal.Version != 1 || seal.KDF.Algorithm != "PBKDF2-SHA256" ||
		seal.KDF.Iterations != kedayaKeySealIterations ||
		len(seal.KDF.Salt) != base64.StdEncoding.EncodedLen(kedayaKeySealSaltBytes) ||
		len(seal.Sealed) > base64.StdEncoding.EncodedLen(kedayaKeySealIVBytes+kedayaKeyMaxBytes+kedayaKeySealTagBytes) {
		return "", errKedayaKeySealFormat
	}
	salt, err := base64.StdEncoding.Strict().DecodeString(seal.KDF.Salt)
	if err != nil || len(salt) != kedayaKeySealSaltBytes {
		return "", errKedayaKeySealFormat
	}
	sealed, err := base64.StdEncoding.Strict().DecodeString(seal.Sealed)
	if err != nil || len(sealed) <= kedayaKeySealIVBytes+kedayaKeySealTagBytes ||
		len(sealed) > kedayaKeySealIVBytes+kedayaKeyMaxBytes+kedayaKeySealTagBytes {
		return "", errKedayaKeySealFormat
	}
	if password == "" {
		return "", errKedayaKeySealDecrypt
	}

	key, err := pbkdf2.Key(sha256.New, password, salt, kedayaKeySealIterations, 32)
	if err != nil {
		return "", errKedayaKeySealDecrypt
	}
	defer clear(key)
	block, err := aes.NewCipher(key)
	if err != nil {
		return "", errKedayaKeySealDecrypt
	}
	gcm, err := cipher.NewGCM(block)
	if err != nil {
		return "", errKedayaKeySealDecrypt
	}
	plaintext, err := gcm.Open(nil, sealed[:kedayaKeySealIVBytes], sealed[kedayaKeySealIVBytes:], nil)
	if err != nil {
		return "", errKedayaKeySealDecrypt
	}
	defer clear(plaintext)
	value := string(plaintext)
	if !sub2APIKeyDisplayFragment(value) {
		return "", errKedayaKeySealFormat
	}
	return value, nil
}

func isKedayaKeySealOrigin(rootURL string) bool {
	return rootURL == kedayaKeySealOrigin || rootURL == kedayaKeySealOrigin+"/"
}

func (s *Sub2APIUpstreamRateSyncService) fetchKedayaKeySeal(ctx context.Context, client *http.Client, rootURL, token string, remoteID int64, factor, verificationPassword string) (kedayaKeySeal, error) {
	safeClient, err := kedayaKeyHTTPClient(client, rootURL, token, remoteID)
	if err != nil {
		return kedayaKeySeal{}, err
	}
	endpoint := kedayaKeySealOrigin + "/api/v1/user/api-keys/" + strconv.FormatInt(remoteID, 10)
	response, status, err := requestKedayaKey[kedayaKeySeal](ctx, safeClient, http.MethodGet, endpoint+"/secret-seal", token, "", nil)
	if err != nil {
		return kedayaKeySeal{}, err
	}
	if status != http.StatusForbidden || response.Reason != "REVEAL_GRANT_REQUIRED" {
		if err := kedayaKeyResponseError(status, response.Code, response.Reason); err != nil {
			return kedayaKeySeal{}, err
		}
		return response.Data, nil
	}
	if factor != "" && factor != "password" {
		return kedayaKeySeal{}, errKedayaKeySealUnsupported
	}
	if verificationPassword == "" {
		return kedayaKeySeal{}, errKedayaKeySealUnauthorized
	}

	// The upstream grant can only be used once for this account and remote key.
	body, err := json.Marshal(struct {
		Method   string `json:"method"`
		Password string `json:"password"`
	}{Method: "password", Password: verificationPassword})
	if err != nil {
		return kedayaKeySeal{}, errKedayaKeySealFetch
	}
	defer clear(body)
	grant, status, err := requestKedayaKey[struct {
		Grant  string `json:"grant"`
		Factor string `json:"factor"`
	}](ctx, safeClient, http.MethodPost, endpoint+"/reveal-authorize", token, "", body)
	if err != nil {
		return kedayaKeySeal{}, err
	}
	if err := kedayaKeyResponseError(status, grant.Code, grant.Reason); err != nil {
		return kedayaKeySeal{}, err
	}
	if len(grant.Data.Grant) != base64.RawURLEncoding.EncodedLen(32) || grant.Data.Factor != "password" {
		return kedayaKeySeal{}, errKedayaKeySealFetch
	}
	if _, err := base64.RawURLEncoding.Strict().DecodeString(grant.Data.Grant); err != nil {
		return kedayaKeySeal{}, errKedayaKeySealFetch
	}
	response, status, err = requestKedayaKey[kedayaKeySeal](ctx, safeClient, http.MethodGet, endpoint+"/secret-seal", token, grant.Data.Grant, nil)
	if err != nil {
		return kedayaKeySeal{}, err
	}
	if err := kedayaKeyResponseError(status, response.Code, response.Reason); err != nil {
		return kedayaKeySeal{}, err
	}
	return response.Data, nil
}

func (s *Sub2APIUpstreamRateSyncService) fetchKedayaKeyDetail(ctx context.Context, client *http.Client, rootURL, token string, remoteID int64) (sub2APIUpstreamKey, error) {
	safeClient, err := kedayaKeyHTTPClient(client, rootURL, token, remoteID)
	if err != nil {
		return sub2APIUpstreamKey{}, err
	}
	endpoint := kedayaKeySealOrigin + "/api/v1/keys/" + strconv.FormatInt(remoteID, 10)
	response, status, err := requestKedayaKey[sub2APIUpstreamKey](ctx, safeClient, http.MethodGet, endpoint, token, "", nil)
	if err != nil {
		return sub2APIUpstreamKey{}, err
	}
	if err := kedayaKeyResponseError(status, response.Code, response.Reason); err != nil {
		return sub2APIUpstreamKey{}, err
	}
	if response.Data.ID != remoteID {
		return sub2APIUpstreamKey{}, errKedayaKeySealFetch
	}
	return response.Data, nil
}

func kedayaKeyHTTPClient(client *http.Client, rootURL, token string, remoteID int64) (*http.Client, error) {
	if !isKedayaKeySealOrigin(rootURL) {
		return nil, errKedayaKeySealUnsupported
	}
	if strings.TrimSpace(token) == "" {
		return nil, errKedayaKeySealUnauthorized
	}
	if remoteID <= 0 || client == nil {
		return nil, errKedayaKeySealFetch
	}
	safeClient := *client
	safeClient.Jar = nil
	safeClient.CheckRedirect = func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}
	return &safeClient, nil
}

type kedayaKeyResponse[T any] struct {
	Code   *int   `json:"code"`
	Reason string `json:"reason"`
	Data   T      `json:"data"`
}

func requestKedayaKey[T any](ctx context.Context, client *http.Client, method, endpoint, token, grant string, body []byte) (kedayaKeyResponse[T], int, error) {
	var payload kedayaKeyResponse[T]
	req, err := http.NewRequestWithContext(ctx, method, endpoint, bytes.NewReader(body))
	if err != nil {
		return payload, 0, errKedayaKeySealFetch
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", sub2APIBrowserUserAgent)
	req.Header.Set("Authorization", "Bearer "+token)
	if grant != "" {
		req.Header.Set("X-Reveal-Grant", grant)
	}
	if len(body) > 0 {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := client.Do(req)
	if err != nil {
		return payload, 0, errKedayaKeySealFetch
	}
	defer func() { _ = resp.Body.Close() }()
	status := resp.StatusCode
	if status >= http.StatusMultipleChoices && status < http.StatusBadRequest {
		return payload, status, errKedayaKeySealFetch
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, kedayaKeyReplyMaxBytes+1))
	if err != nil || len(raw) > kedayaKeyReplyMaxBytes {
		return payload, status, errKedayaKeySealFetch
	}
	defer clear(raw)
	if err := json.Unmarshal(raw, &payload); err != nil {
		if status < http.StatusBadRequest {
			return kedayaKeyResponse[T]{}, status, errKedayaKeySealFetch
		}
		return kedayaKeyResponse[T]{}, status, nil
	}
	return payload, status, nil
}

func kedayaKeyResponseError(status int, code *int, reason string) error {
	if status >= http.StatusOK && status < http.StatusMultipleChoices && code != nil && *code == 0 {
		return nil
	}
	switch {
	case status == http.StatusNotFound && reason == "API_KEY_SECRET_NOT_FOUND":
		return errKedayaKeySealNotFound
	case status == http.StatusTooManyRequests, status == http.StatusServiceUnavailable:
		return errKedayaKeySealPaused
	case status == http.StatusUnauthorized, status == http.StatusForbidden:
		return errKedayaKeySealUnauthorized
	case status == http.StatusNotFound && reason == "API_KEY_NOT_FOUND":
		return errKedayaKeySealUnauthorized
	case status == http.StatusBadRequest && reason == "VERIFY_PASSWORD_INVALID":
		return errKedayaKeySealUnauthorized
	case status == http.StatusBadRequest && (reason == "VERIFY_FACTOR_UNAVAILABLE" || reason == "VERIFY_FACTOR_MISMATCH"):
		return errKedayaKeySealUnsupported
	case status == http.StatusNotFound, status == http.StatusMethodNotAllowed, status == http.StatusNotImplemented:
		return errKedayaKeySealUnsupported
	default:
		return errKedayaKeySealFetch
	}
}
