package repository

import (
	"testing"

	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	"github.com/Wei-Shaw/sub2api/internal/pkg/pagination"
	"github.com/stretchr/testify/require"
)

func TestUserUsageSortExpression_AllowsSupportedKeys(t *testing.T) {
	t.Parallel()

	keys := []string{
		"usage_today_tokens",
		"usage_today_spend",
		"usage_today_cost",
		"usage_last_30d_tokens",
		"usage_last_30d_spend",
		"usage_last_30d_cost",
		"usage_lifetime_tokens",
		"usage_lifetime_spend",
		"usage_lifetime_cost",
	}
	for _, key := range keys {
		key := key
		t.Run(key, func(t *testing.T) {
			t.Parallel()
			expr, ok := userUsageSortExpression(key)
			require.True(t, ok)
			require.NotNil(t, expr)
		})
	}
}

func TestUserPlatformSpendSortAllowsSupportedKeys(t *testing.T) {
	t.Parallel()

	for _, platform := range []string{"anthropic", "openai", "gemini", "antigravity"} {
		for _, window := range []string{"today", "last_30d"} {
			key := "usage_" + platform + "_" + window + "_spend"
			got, start, end, ok := userPlatformSpendSort(key)
			require.True(t, ok, key)
			require.Equal(t, platform, got)
			days := 1
			if window == "last_30d" {
				days = 30
			}
			require.Equal(t, start.AddDate(0, 0, days), end)
		}
	}
	_, _, _, ok := userPlatformSpendSort("usage_openai_lifetime_spend")
	require.False(t, ok)
}

func TestPlatformSpendOrderAggregatesFilteredUsersBeforePagination(t *testing.T) {
	t.Parallel()
	platform, start, end, ok := userPlatformSpendSort("usage_openai_today_spend")
	require.True(t, ok)
	builder := entsql.Dialect(dialect.Postgres)
	users := builder.Select().From(builder.Table("users"))
	users.Select(users.C("id")).Where(entsql.EQ(users.C("status"), "active"))
	orderUsersByPlatformSpend(platform, start, end, pagination.PaginationParams{SortOrder: "desc"}, false)(users)
	query, args := users.Limit(20).Offset(40).Query()
	require.Contains(t, query, `FROM "usage_logs" AS "ul" JOIN (SELECT "users"."id" FROM "users" WHERE "users"."status" = $1 AND "users"."deleted_at" IS NULL) AS "candidate_users"`)
	require.Contains(t, query, `GROUP BY "ul"."user_id"`)
	require.Contains(t, query, `ORDER BY COALESCE("platform_spend"."amount", 0) DESC, "users"."id" DESC LIMIT 20 OFFSET 40`)
	require.Equal(t, []any{"active", start, end, "openai", "active"}, args)
}

func TestPlatformSpendThirtyDayOrderUsesUserIndex(t *testing.T) {
	t.Parallel()
	builder := entsql.Dialect(dialect.Postgres)
	users := builder.Select().From(builder.Table("users"))
	for _, order := range userListOrder(pagination.PaginationParams{SortBy: "usage_openai_last_30d_spend", SortOrder: "desc"}) {
		order(users)
	}
	query, _ := users.Limit(20).Offset(40).Query()
	require.Contains(t, query, `WHERE ul.user_id = "users"."id"`)
	require.Contains(t, query, `"users"."id" DESC LIMIT 20 OFFSET 40`)
}

func TestUserUsageSortExpression_RejectsUnknownKeys(t *testing.T) {
	t.Parallel()

	for _, key := range []string{"usage_unknown", "usage_openai_lifetime_spend", "sort_by_users"} {
		expr, ok := userUsageSortExpression(key)
		require.False(t, ok, key)
		require.Nil(t, expr, key)
	}
}
