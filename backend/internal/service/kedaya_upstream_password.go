package service

import (
	"errors"
	"strings"

	infraerrors "github.com/Wei-Shaw/sub2api/internal/pkg/errors"
)

const kedayaPasswordCiphertextCredential = "kedaya_password_ciphertext"

func (c *UpstreamConfig) KedayaPasswordConfigured() bool {
	return c != nil && c.Provider == UpstreamProviderKedaya &&
		stringCredential(c.Credentials, kedayaPasswordCiphertextCredential) != ""
}

// SameKedayaPassword fences writes from a sync that started before the last
// password update. Manual JWT sessions can otherwise outlive such an update.
func SameKedayaPassword(a, b *UpstreamConfig) bool {
	return stringCredential(a.Credentials, kedayaPasswordCiphertextCredential) ==
		stringCredential(b.Credentials, kedayaPasswordCiphertextCredential)
}

func (s *UpstreamConfigService) prepareKedayaCredentials(config, previous *UpstreamConfig) error {
	password := config.KedayaPassword
	config.KedayaPassword = ""
	// The stored ciphertext can only originate from this service. Ignore a
	// credential value supplied through the generic write API.
	delete(config.Credentials, kedayaPasswordCiphertextCredential)
	if config.Provider != UpstreamProviderKedaya {
		if password != "" {
			return infraerrors.BadRequest("KEDAYA_PROVIDER_REQUIRED", "the Kedaya password requires a Kedaya channel")
		}
		return nil
	}
	if !isKedayaKeySealOrigin(config.SiteURL) || (previous != nil && !isKedayaKeySealOrigin(previous.SiteURL)) {
		return infraerrors.BadRequest("KEDAYA_SITE_URL_INVALID", "Kedaya channels require https://kedaya.ai as the management address")
	}
	delete(config.Credentials, AccountCredentialSub2APILoginPassword)
	var ciphertext string
	if previous.KedayaPasswordConfigured() {
		ciphertext = stringCredential(previous.Credentials, kedayaPasswordCiphertextCredential)
	}
	if password != "" {
		if strings.TrimSpace(password) == "" || len(password) > 1024 {
			return infraerrors.BadRequest("KEDAYA_PASSWORD_INVALID", "invalid Kedaya login password")
		}
		if s.kedayaSecretEncryptor == nil {
			return infraerrors.InternalServer("KEDAYA_PASSWORD_STORAGE_UNAVAILABLE", "Kedaya password storage is unavailable")
		}
		var err error
		ciphertext, err = s.kedayaSecretEncryptor.Encrypt(password)
		if err != nil || ciphertext == "" {
			return infraerrors.InternalServer("KEDAYA_PASSWORD_STORAGE_UNAVAILABLE", "Kedaya password storage is unavailable")
		}
	}
	if ciphertext == "" {
		return infraerrors.BadRequest("KEDAYA_PASSWORD_REQUIRED", "Kedaya login password is required")
	}
	if config.Credentials == nil {
		config.Credentials = make(map[string]any)
	}
	config.Credentials[kedayaPasswordCiphertextCredential] = ciphertext
	return nil
}

func (s *UpstreamConfigService) kedayaPassword(config *UpstreamConfig) (string, error) {
	if !config.KedayaPasswordConfigured() || !isKedayaKeySealOrigin(config.SiteURL) || s.kedayaSecretEncryptor == nil {
		return "", errors.New("Kedaya login password is unavailable")
	}
	password, err := s.kedayaSecretEncryptor.Decrypt(stringCredential(config.Credentials, kedayaPasswordCiphertextCredential))
	if err != nil || password == "" {
		return "", errors.New("Kedaya login password could not be decrypted")
	}
	return password, nil
}
