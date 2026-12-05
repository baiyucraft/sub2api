package migrations

import (
	"crypto/sha256"
	"fmt"
	"io/fs"
	"regexp"
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

var (
	migrationSQLComments     = regexp.MustCompile(`(?ms)/\*.*?\*/|--[^\n]*`)
	upstreamKeyPlatformCheck = regexp.MustCompile(`(?is)\bALTER\s+TABLE\s+(ONLY\s+)?([a-z0-9_"]+\s*\.\s*)?"?upstream_keys"?\s+[^;]*\bADD\b[^;]*\bCHECK\s*\([^;]*\b(platform|detected_platform)\b`)
)

func TestDropPlatformCheckConstraintsMigration(t *testing.T) {
	content, err := FS.ReadFile("290_drop_platform_check_constraints.sql")
	require.NoError(t, err)

	sql := strings.Join(strings.Fields(string(content)), " ")
	require.Contains(t, sql,
		"ALTER TABLE user_platform_quotas DROP CONSTRAINT IF EXISTS user_platform_quotas_platform_check;")
	require.Contains(t, sql,
		"ALTER TABLE composite_model_routes DROP CONSTRAINT IF EXISTS composite_model_routes_target_platform_check;")
	require.NotContains(t, sql, "ADD CONSTRAINT")
	require.NotContains(t, sql, "DROP CONSTRAINT IF EXISTS channel_monitors_provider_check")
	require.NotContains(t, sql, "DROP CONSTRAINT IF EXISTS channel_monitor_request_templates_provider_check")
}

// Platform membership is validated against the application catalog after 290.
// A later migration must not restore a database whitelist that can drift from it.
func TestLaterMigrationsDoNotRestorePlatformCheckConstraints(t *testing.T) {
	const droppedAt = "290_drop_platform_check_constraints.sql"
	entries, err := fs.ReadDir(FS, ".")
	require.NoError(t, err)
	addConstraint := regexp.MustCompile(`(?i)\bADD\s+CONSTRAINT\s+"?(user_platform_quotas_platform_check|composite_model_routes_target_platform_check)\b`)
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".sql") || entry.Name() <= droppedAt {
			continue
		}
		t.Run(entry.Name(), func(t *testing.T) {
			content, err := FS.ReadFile(entry.Name())
			require.NoError(t, err)
			sql := migrationSQLComments.ReplaceAll(content, nil)
			require.Nil(t, addConstraint.Find(sql), "platform CHECK constraints removed in 290 must remain managed by application validation")
		})
	}
}

func TestUpstreamKeyPlatformCatalogMigrationRemovesDatabaseAllowlist(t *testing.T) {
	content, err := FS.ReadFile("315_upstream_key_platform_catalog.sql")
	require.NoError(t, err)
	require.Equal(t, "43c587a3fb203ca45244722502bdcb3726000ad8c45f40a449e22675d07e71b9", fmt.Sprintf("%x", sha256.Sum256(content)))

	sql := strings.Join(strings.Fields(string(content)), " ")
	require.Contains(t, sql, "DROP CONSTRAINT IF EXISTS upstream_keys_platform_valid")
	require.Contains(t, sql, "DROP CONSTRAINT IF EXISTS upstream_keys_detected_platform_valid")
	require.NotContains(t, sql, "ADD CONSTRAINT")
	require.NotContains(t, sql, "platform IN (")
}

func TestUpstreamKeyPlatformMembershipCheckDetector(t *testing.T) {
	for _, sql := range []string{
		"ALTER TABLE upstream_keys ADD CONSTRAINT future_platform_check CHECK (platform IN ('openai', 'future'));",
		`ALTER TABLE ONLY "public"."upstream_keys" ADD CONSTRAINT another_name CHECK (detected_platform IN ('openai', 'future'));`,
	} {
		cleanSQL := migrationSQLComments.ReplaceAllString(sql, "")
		require.Regexp(t, upstreamKeyPlatformCheck, cleanSQL)
	}

	for _, sql := range []string{
		"ALTER TABLE upstream_keys ADD CONSTRAINT status_check CHECK (status IN ('active', 'stale'));",
		"ALTER TABLE accounts ADD CONSTRAINT platform_check CHECK (platform IN ('openai', 'future'));",
		"-- ALTER TABLE upstream_keys ADD CONSTRAINT platform_check CHECK (platform IN ('openai', 'future'))\nSELECT 1;",
	} {
		cleanSQL := migrationSQLComments.ReplaceAllString(sql, "")
		require.NotRegexp(t, upstreamKeyPlatformCheck, cleanSQL)
	}
}

func TestLaterMigrationsDoNotRestoreUpstreamKeyPlatformAllowlist(t *testing.T) {
	const droppedAt = "315_upstream_key_platform_catalog.sql"
	entries, err := fs.ReadDir(FS, ".")
	require.NoError(t, err)
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".sql") || entry.Name() <= droppedAt {
			continue
		}
		t.Run(entry.Name(), func(t *testing.T) {
			content, err := FS.ReadFile(entry.Name())
			require.NoError(t, err)
			query := migrationSQLComments.ReplaceAll(content, nil)
			require.Nil(t, upstreamKeyPlatformCheck.Find(query), "upstream key platform membership must remain owned by the domain catalog")
		})
	}
}
