//go:build distribution_postgres && !integration

package repository

import (
	"testing"

	dbmigrations "github.com/Wei-Shaw/sub2api/migrations"
	"github.com/stretchr/testify/require"
)

func TestImageSize8KNativePostgres(t *testing.T) {
	db := newNativePostgresTestDatabase(t, "image_size_eight_k")
	for _, query := range []string{
		"CREATE TABLE groups (id BIGINT PRIMARY KEY, video_price_480p NUMERIC, video_price_720p NUMERIC, video_price_1080p NUMERIC)",
		"CREATE TABLE usage_logs (image_count INT NOT NULL, billing_mode TEXT NOT NULL, image_size TEXT)",
		"INSERT INTO usage_logs VALUES (1,'image','legacy')",
	} {
		_, err := db.Exec(query)
		require.NoError(t, err)
	}
	apply := func(name string) {
		t.Helper()
		migration, err := dbmigrations.FS.ReadFile(name)
		require.NoError(t, err)
		_, err = db.Exec(string(migration))
		require.NoError(t, err)
	}
	apply("172_video_per_second_billing_metadata.sql")
	apply("328_group_image_price_8k.sql")
	const insert = "INSERT INTO usage_logs (image_count,billing_mode,image_size,video_count) VALUES (1,$1,$2,$3)"
	_, err := db.Exec(insert, "image", "8K", 0)
	require.ErrorContains(t, err, "usage_logs_image_billing_size_check")
	apply("329_usage_logs_image_billing_size_8k.sql")
	var valid bool
	require.NoError(t, db.QueryRow("SELECT convalidated FROM pg_constraint WHERE conrelid='usage_logs'::regclass AND conname='usage_logs_image_billing_size_check'").Scan(&valid))
	require.False(t, valid)
	for _, mode := range []string{"image", "token"} {
		for _, size := range []string{"1K", "2K", "4K", "8K", "mixed"} {
			_, err = db.Exec(insert, mode, size, 0)
			require.NoError(t, err)
		}
		for _, size := range []any{nil, "9K", "8k"} {
			_, err = db.Exec(insert, mode, size, 0)
			require.ErrorContains(t, err, "usage_logs_image_billing_size_check")
		}
		_, err = db.Exec(insert, mode, nil, 1)
		require.NoError(t, err)
	}
	_, err = db.Exec(insert, "video", nil, 0)
	require.NoError(t, err)
	_, err = db.Exec("UPDATE usage_logs SET image_size='8K' WHERE image_size='legacy'")
	require.NoError(t, err)
	_, err = db.Exec("UPDATE usage_logs SET image_size='9K' WHERE image_size='8K'")
	require.ErrorContains(t, err, "usage_logs_image_billing_size_check")
}
