package repository

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"time"

	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/lib/pq"
)

type userGroupRateRepository struct {
	sql           sqlExecutor
	db            *sql.DB
	rateDiscounts *service.RateDiscountService
}

// NewUserGroupRateRepository 创建用户专属分组倍率/RPM 仓储
func NewUserGroupRateRepository(sqlDB *sql.DB) service.UserGroupRateRepository {
	return &userGroupRateRepository{sql: sqlDB, db: sqlDB, rateDiscounts: service.NewRateDiscountService(sqlDB)}
}

func (r *userGroupRateRepository) beginTx(ctx context.Context) (*sql.Tx, error) {
	if r == nil {
		return nil, fmt.Errorf("user group rate repository: database handle is not configured")
	}
	db := r.db
	if db == nil {
		db, _ = r.sql.(*sql.DB)
	}
	if db == nil {
		return nil, fmt.Errorf("user group rate repository: database handle is not configured")
	}
	return db.BeginTx(ctx, nil)
}

// dedupeGroupRateMultiplierEntries 按 user_id 去重，保留最后一次出现的值。
// ON CONFLICT DO UPDATE 对同一行出现两次会直接报错，去重后才能安全写入。
func dedupeGroupRateMultiplierEntries(entries []service.GroupRateMultiplierInput) []service.GroupRateMultiplierInput {
	if len(entries) < 2 {
		return entries
	}
	index := make(map[int64]int, len(entries))
	out := make([]service.GroupRateMultiplierInput, 0, len(entries))
	for _, entry := range entries {
		if pos, ok := index[entry.UserID]; ok {
			out[pos] = entry
			continue
		}
		index[entry.UserID] = len(out)
		out = append(out, entry)
	}
	return out
}

func dedupeGroupRPMOverrideEntries(entries []service.GroupRPMOverrideInput) []service.GroupRPMOverrideInput {
	if len(entries) < 2 {
		return entries
	}
	index := make(map[int64]int, len(entries))
	out := make([]service.GroupRPMOverrideInput, 0, len(entries))
	for _, entry := range entries {
		if pos, ok := index[entry.UserID]; ok {
			out[pos] = entry
			continue
		}
		index[entry.UserID] = len(out)
		out = append(out, entry)
	}
	return out
}

type userGroupRateSQLExecutor interface {
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
	ExecContext(context.Context, string, ...any) (sql.Result, error)
}

func (r *userGroupRateRepository) withTransaction(ctx context.Context, fn func(userGroupRateSQLExecutor) error) error {
	if tx := dbent.TxFromContext(ctx); tx != nil {
		return fn(tx.Client())
	}
	tx, err := r.beginTx(ctx)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	if err := fn(tx); err != nil {
		return err
	}
	return tx.Commit()
}

// GetEffectiveByUserID is for public effective-rate displays. Administrative
// GetByUserID/GetPercentByUserID intentionally continue returning explicit rows.
func (r *userGroupRateRepository) GetEffectiveByUserID(ctx context.Context, userID int64) (map[int64]float64, error) {
	var activity *float64
	if r.rateDiscounts != nil {
		snapshot, err := r.rateDiscounts.GetUserSnapshot(ctx, userID)
		if err != nil {
			return nil, err
		}
		activity = snapshot.RatePercent
	}
	rows, err := r.sql.QueryContext(ctx, `
		SELECT g.id,
		       CAST(COALESCE(g.rate_multiplier * ugr.rate_percent / 100.0,
		                ugr.rate_multiplier,
		                g.rate_multiplier * u.default_group_rate_percent / 100.0) AS double precision), g.rate_multiplier
		FROM users u
		JOIN groups g ON TRUE
		LEFT JOIN user_group_rate_multipliers ugr ON ugr.user_id = u.id AND ugr.group_id = g.id
		WHERE u.id = $1 AND u.deleted_at IS NULL
		  AND (
		    ugr.rate_percent IS NOT NULL OR ugr.rate_multiplier IS NOT NULL
		    OR (
		      g.deleted_at IS NULL AND g.status = 'active'
		      AND CASE WHEN g.subscription_type = 'subscription' THEN EXISTS (
		        SELECT 1 FROM user_subscriptions us
		        WHERE us.user_id = u.id AND us.group_id = g.id
		          AND us.deleted_at IS NULL AND us.status = 'active' AND us.expires_at > $2
		      ) ELSE (
		        (NOT g.is_exclusive AND NOT u.restrict_public_groups)
		        OR EXISTS (
		          SELECT 1 FROM user_allowed_groups uag
		          WHERE uag.user_id = u.id AND uag.group_id = g.id
		        )
		      ) END
		      AND (u.default_group_rate_percent IS NOT NULL OR $3)
		    )
		  )
	`, userID, time.Now(), activity != nil)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	rates := make(map[int64]float64)
	for rows.Next() {
		var groupID int64
		var rate sql.NullFloat64
		var groupRate float64
		if err := rows.Scan(&groupID, &rate, &groupRate); err != nil {
			return nil, err
		}
		if rate.Valid {
			rates[groupID] = rate.Float64
		} else if activity != nil {
			rates[groupID] = groupRate * *activity / 100
		}
	}
	return rates, rows.Err()
}

// GetByUserID 获取用户所有专属分组的当前有效倍率。
func (r *userGroupRateRepository) GetByUserID(ctx context.Context, userID int64) (map[int64]float64, error) {
	query := `
		SELECT ugr.group_id,
		       COALESCE(g.rate_multiplier * ugr.rate_percent / 100.0, ugr.rate_multiplier)::double precision
		FROM user_group_rate_multipliers ugr
		JOIN groups g ON g.id = ugr.group_id
		WHERE ugr.user_id = $1
		  AND (ugr.rate_percent IS NOT NULL OR ugr.rate_multiplier IS NOT NULL)
	`
	rows, err := r.sql.QueryContext(ctx, query, userID)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()

	result := make(map[int64]float64)
	for rows.Next() {
		var groupID int64
		var rate float64
		if err := rows.Scan(&groupID, &rate); err != nil {
			return nil, err
		}
		result[groupID] = rate
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	return result, nil
}

// GetPercentByUserID 获取用户所有专属分组的百分比真值。
func (r *userGroupRateRepository) GetPercentByUserID(ctx context.Context, userID int64) (map[int64]float64, error) {
	rows, err := r.sql.QueryContext(ctx, `
		SELECT ugr.group_id,
		       COALESCE(ugr.rate_percent, ugr.rate_multiplier / g.rate_multiplier * 100.0)::double precision
		FROM user_group_rate_multipliers ugr
		JOIN groups g ON g.id = ugr.group_id
		WHERE ugr.user_id = $1
		  AND (ugr.rate_percent IS NOT NULL OR ugr.rate_multiplier IS NOT NULL)
	`, userID)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()

	result := make(map[int64]float64)
	for rows.Next() {
		var groupID int64
		var percent float64
		if err := rows.Scan(&groupID, &percent); err != nil {
			return nil, err
		}
		result[groupID] = percent
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	return result, nil
}

// GetByUserIDs 批量获取多个用户的专属分组 rate_multiplier（仅返回非 NULL 的条目）
func (r *userGroupRateRepository) GetByUserIDs(ctx context.Context, userIDs []int64) (map[int64]map[int64]float64, error) {
	result := make(map[int64]map[int64]float64, len(userIDs))
	if len(userIDs) == 0 {
		return result, nil
	}

	uniqueIDs := make([]int64, 0, len(userIDs))
	seen := make(map[int64]struct{}, len(userIDs))
	for _, userID := range userIDs {
		if userID <= 0 {
			continue
		}
		if _, exists := seen[userID]; exists {
			continue
		}
		seen[userID] = struct{}{}
		uniqueIDs = append(uniqueIDs, userID)
		result[userID] = make(map[int64]float64)
	}
	if len(uniqueIDs) == 0 {
		return result, nil
	}

	rows, err := r.sql.QueryContext(ctx, `
		SELECT ugr.user_id, ugr.group_id,
		       COALESCE(g.rate_multiplier * ugr.rate_percent / 100.0, ugr.rate_multiplier)::double precision
		FROM user_group_rate_multipliers ugr
		JOIN groups g ON g.id = ugr.group_id
		WHERE ugr.user_id = ANY($1)
		  AND (ugr.rate_percent IS NOT NULL OR ugr.rate_multiplier IS NOT NULL)
	`, pq.Array(uniqueIDs))
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()

	for rows.Next() {
		var userID int64
		var groupID int64
		var rate float64
		if err := rows.Scan(&userID, &groupID, &rate); err != nil {
			return nil, err
		}
		if _, ok := result[userID]; !ok {
			result[userID] = make(map[int64]float64)
		}
		result[userID][groupID] = rate
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	return result, nil
}

// GetPercentsByUserIDs 批量获取多个用户的专属分组百分比真值。
func (r *userGroupRateRepository) GetPercentsByUserIDs(ctx context.Context, userIDs []int64) (map[int64]map[int64]float64, error) {
	result := make(map[int64]map[int64]float64, len(userIDs))
	if len(userIDs) == 0 {
		return result, nil
	}

	uniqueIDs := make([]int64, 0, len(userIDs))
	seen := make(map[int64]struct{}, len(userIDs))
	for _, userID := range userIDs {
		if userID <= 0 {
			continue
		}
		if _, exists := seen[userID]; exists {
			continue
		}
		seen[userID] = struct{}{}
		uniqueIDs = append(uniqueIDs, userID)
		result[userID] = make(map[int64]float64)
	}
	if len(uniqueIDs) == 0 {
		return result, nil
	}

	rows, err := r.sql.QueryContext(ctx, `
		SELECT ugr.user_id, ugr.group_id,
		       COALESCE(ugr.rate_percent, ugr.rate_multiplier / g.rate_multiplier * 100.0)::double precision
		FROM user_group_rate_multipliers ugr
		JOIN groups g ON g.id = ugr.group_id
		WHERE ugr.user_id = ANY($1)
		  AND (ugr.rate_percent IS NOT NULL OR ugr.rate_multiplier IS NOT NULL)
	`, pq.Array(uniqueIDs))
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()

	for rows.Next() {
		var userID int64
		var groupID int64
		var percent float64
		if err := rows.Scan(&userID, &groupID, &percent); err != nil {
			return nil, err
		}
		if _, ok := result[userID]; !ok {
			result[userID] = make(map[int64]float64)
		}
		result[userID][groupID] = percent
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	return result, nil
}

// GetByGroupID 获取指定分组下所有用户的专属配置（rate 与 rpm_override 任一非 NULL 即返回）
func (r *userGroupRateRepository) GetByGroupID(ctx context.Context, groupID int64) ([]service.UserGroupRateEntry, error) {
	query := `
		SELECT ugr.user_id, u.username, u.email, COALESCE(u.notes, ''), u.status,
		       COALESCE(g.rate_multiplier * ugr.rate_percent / 100.0, ugr.rate_multiplier)::double precision,
		       COALESCE(ugr.rate_percent, ugr.rate_multiplier / g.rate_multiplier * 100.0)::double precision,
		       ugr.rpm_override
		FROM user_group_rate_multipliers ugr
		JOIN users u ON u.id = ugr.user_id AND u.deleted_at IS NULL
		JOIN groups g ON g.id = ugr.group_id
		WHERE ugr.group_id = $1
		ORDER BY ugr.user_id
	`
	rows, err := r.sql.QueryContext(ctx, query, groupID)
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()

	var result []service.UserGroupRateEntry
	for rows.Next() {
		var entry service.UserGroupRateEntry
		var rate sql.NullFloat64
		var percent sql.NullFloat64
		var rpm sql.NullInt32
		if err := rows.Scan(&entry.UserID, &entry.UserName, &entry.UserEmail, &entry.UserNotes, &entry.UserStatus, &rate, &percent, &rpm); err != nil {
			return nil, err
		}
		if rate.Valid {
			v := rate.Float64
			entry.RateMultiplier = &v
		}
		if percent.Valid {
			v := percent.Float64
			entry.RatePercent = &v
		}
		if rpm.Valid {
			v := int(rpm.Int32)
			entry.RPMOverride = &v
		}
		result = append(result, entry)
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	return result, nil
}

// GetByUserAndGroup resolves an explicit group override, then the user's default.
// Nil means neither is configured; callers retain their existing group fallback.
func (r *userGroupRateRepository) GetByUserAndGroup(ctx context.Context, userID, groupID int64) (*float64, error) {
	pricing, err := r.GetPricingRate(ctx, userID, groupID)
	if err != nil {
		if errors.Is(err, service.ErrUserGroupRateIdentityMissing) {
			return nil, nil
		}
		return nil, err
	}
	resolved := service.ResolveUserGroupRatePricing(pricing.GroupDefaultMultiplier, pricing)
	if resolved.Source == service.UserGroupRateSourceGroupDefault {
		return nil, nil
	}
	v := resolved.Multiplier
	return &v, nil
}

func (r *userGroupRateRepository) GetPricingRate(ctx context.Context, userID, groupID int64) (service.UserGroupRatePricing, error) {
	var groupRate, legacyRate, groupPercent, defaultPercent sql.NullFloat64
	err := scanSingleRow(ctx, r.sql, `
		SELECT g.rate_multiplier, ugr.rate_multiplier, ugr.rate_percent, u.default_group_rate_percent
		FROM users u
		JOIN groups g ON g.id=$2 AND g.deleted_at IS NULL
		LEFT JOIN user_group_rate_multipliers ugr ON ugr.user_id=u.id AND ugr.group_id=g.id
		WHERE u.id=$1 AND u.deleted_at IS NULL`, []any{userID, groupID},
		&groupRate, &legacyRate, &groupPercent, &defaultPercent)
	if errors.Is(err, sql.ErrNoRows) {
		return service.UserGroupRatePricing{}, service.ErrUserGroupRateIdentityMissing
	}
	if err != nil {
		return service.UserGroupRatePricing{}, err
	}
	pricing := service.UserGroupRatePricing{GroupDefaultMultiplier: groupRate.Float64}
	if groupPercent.Valid {
		value := groupPercent.Float64
		pricing.GroupRatePercent = &value
	}
	if legacyRate.Valid {
		value := legacyRate.Float64
		pricing.LegacyGroupMultiplier = &value
	}
	if defaultPercent.Valid {
		value := defaultPercent.Float64
		pricing.DefaultRatePercent = &value
	}
	if pricing.GroupRatePercent == nil && pricing.LegacyGroupMultiplier == nil && pricing.DefaultRatePercent == nil && r.rateDiscounts != nil {
		snapshot, err := r.rateDiscounts.GetUserSnapshot(ctx, userID)
		if err != nil {
			return service.UserGroupRatePricing{}, err
		}
		pricing.ActivityCoverageReady = snapshot.CoverageComplete || snapshot.RatePercent != nil
		pricing.ActivityPending = !snapshot.CoverageComplete
		pricing.ActivityConfigVersion = snapshot.ConfigVersion
		pricing.ActivityRatePercent = snapshot.RatePercent
	}
	return pricing, nil
}

// GetPercentByUserAndGroup returns the explicit group percentage or inherited
// user default. Administrative map readers intentionally remain explicit-only.
func (r *userGroupRateRepository) GetPercentByUserAndGroup(ctx context.Context, userID, groupID int64) (*float64, error) {
	percent, err := r.GetPercentByUserAndGroupStrict(ctx, userID, groupID)
	if err == service.ErrUserGroupRateIdentityMissing {
		return nil, nil
	}
	return percent, err
}

func (r *userGroupRateRepository) GetPercentByUserAndGroupStrict(ctx context.Context, userID, groupID int64) (*float64, error) {
	query := `
		SELECT COALESCE(ugr.rate_percent,
		                CASE WHEN ugr.rate_multiplier = 0 THEN 0
		                     ELSE ugr.rate_multiplier / NULLIF(g.rate_multiplier, 0) * 100.0 END,
		                u.default_group_rate_percent)::double precision
		FROM users u
		JOIN groups g ON g.id = $2 AND g.deleted_at IS NULL
		LEFT JOIN user_group_rate_multipliers ugr ON ugr.user_id = u.id AND ugr.group_id = g.id
		WHERE u.id = $1 AND u.deleted_at IS NULL
	`
	var percent sql.NullFloat64
	err := scanSingleRow(ctx, r.sql, query, []any{userID, groupID}, &percent)
	if err == sql.ErrNoRows {
		return nil, service.ErrUserGroupRateIdentityMissing
	}
	if err != nil {
		return nil, err
	}
	if !percent.Valid {
		return nil, nil
	}
	v := percent.Float64
	return &v, nil
}

// GetRPMOverrideByUserAndGroup 获取用户在特定分组的 rpm_override（NULL 返回 nil）
func (r *userGroupRateRepository) GetRPMOverrideByUserAndGroup(ctx context.Context, userID, groupID int64) (*int, error) {
	query := `SELECT rpm_override FROM user_group_rate_multipliers WHERE user_id = $1 AND group_id = $2`
	var rpm sql.NullInt32
	err := scanSingleRow(ctx, r.sql, query, []any{userID, groupID}, &rpm)
	if err == sql.ErrNoRows {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if !rpm.Valid {
		return nil, nil
	}
	v := int(rpm.Int32)
	return &v, nil
}

// SyncUserGroupRates 同步用户的分组专属 rate_multiplier。
//   - 传入空 map：清空该用户所有行的 rate_multiplier；若 rpm_override 也为 NULL 则整行删除。
//   - 值为 nil：清空对应行的 rate_multiplier（保留 rpm_override）。
//   - 值非 nil：upsert rate_multiplier（保留已有 rpm_override）。
func (r *userGroupRateRepository) SyncUserGroupRates(ctx context.Context, userID int64, rates map[int64]*float64) error {
	return r.withTransaction(ctx, func(tx userGroupRateSQLExecutor) error {
		if len(rates) == 0 {
			if _, err := tx.ExecContext(ctx, `
			UPDATE user_group_rate_multipliers
			SET rate_multiplier = NULL, rate_percent = NULL, updated_at = NOW()
			WHERE user_id = $1
		`, userID); err != nil {
				return err
			}
			_, err := tx.ExecContext(ctx,
				`DELETE FROM user_group_rate_multipliers WHERE user_id = $1 AND rate_percent IS NULL AND rate_multiplier IS NULL AND rpm_override IS NULL`,
				userID)
			return err
		}

		var clearGroupIDs []int64
		upsertGroupIDs := make([]int64, 0, len(rates))
		upsertRates := make([]float64, 0, len(rates))
		for groupID, rate := range rates {
			if rate == nil {
				clearGroupIDs = append(clearGroupIDs, groupID)
			} else {
				upsertGroupIDs = append(upsertGroupIDs, groupID)
				upsertRates = append(upsertRates, *rate)
			}
		}

		if len(clearGroupIDs) > 0 {
			if _, err := tx.ExecContext(ctx, `
			UPDATE user_group_rate_multipliers
			SET rate_multiplier = NULL, rate_percent = NULL, updated_at = NOW()
			WHERE user_id = $1 AND group_id = ANY($2)
		`, userID, pq.Array(clearGroupIDs)); err != nil {
				return err
			}
			if _, err := tx.ExecContext(ctx,
				`DELETE FROM user_group_rate_multipliers WHERE user_id = $1 AND group_id = ANY($2) AND rate_percent IS NULL AND rate_multiplier IS NULL AND rpm_override IS NULL`,
				userID, pq.Array(clearGroupIDs)); err != nil {
				return err
			}
		}

		if len(upsertGroupIDs) > 0 {
			now := time.Now()
			_, err := tx.ExecContext(ctx, `
			INSERT INTO user_group_rate_multipliers (user_id, group_id, rate_multiplier, created_at, updated_at)
			SELECT
				$1::bigint,
				data.group_id,
				data.rate_multiplier,
				$2::timestamptz,
				$2::timestamptz
			FROM unnest($3::bigint[], $4::double precision[]) AS data(group_id, rate_multiplier)
			ON CONFLICT (user_id, group_id)
			DO UPDATE SET
				rate_multiplier = EXCLUDED.rate_multiplier,
				updated_at = EXCLUDED.updated_at
		`, userID, now, pq.Array(upsertGroupIDs), pq.Array(upsertRates))
			if err != nil {
				return err
			}
		}

		return nil
	})
}

// SyncUserGroupRatePercents 同步用户的分组专属百分比。
// nil 表示清除；非 nil 值由数据库触发器同步兼容 rate_multiplier 影子列。
func (r *userGroupRateRepository) SyncUserGroupRatePercents(ctx context.Context, userID int64, percents map[int64]*float64) error {
	return r.withTransaction(ctx, func(tx userGroupRateSQLExecutor) error {
		if len(percents) == 0 {
			if _, err := tx.ExecContext(ctx, `
			UPDATE user_group_rate_multipliers
			SET rate_percent = NULL, rate_multiplier = NULL, updated_at = NOW()
			WHERE user_id = $1
		`, userID); err != nil {
				return err
			}
			_, err := tx.ExecContext(ctx,
				`DELETE FROM user_group_rate_multipliers WHERE user_id = $1 AND rate_percent IS NULL AND rate_multiplier IS NULL AND rpm_override IS NULL`,
				userID)
			return err
		}

		var clearGroupIDs []int64
		upsertGroupIDs := make([]int64, 0, len(percents))
		upsertPercents := make([]float64, 0, len(percents))
		for groupID, percent := range percents {
			if percent == nil {
				clearGroupIDs = append(clearGroupIDs, groupID)
			} else {
				upsertGroupIDs = append(upsertGroupIDs, groupID)
				upsertPercents = append(upsertPercents, *percent)
			}
		}

		if len(clearGroupIDs) > 0 {
			if _, err := tx.ExecContext(ctx, `
			UPDATE user_group_rate_multipliers
			SET rate_percent = NULL, rate_multiplier = NULL, updated_at = NOW()
			WHERE user_id = $1 AND group_id = ANY($2)
		`, userID, pq.Array(clearGroupIDs)); err != nil {
				return err
			}
			if _, err := tx.ExecContext(ctx,
				`DELETE FROM user_group_rate_multipliers WHERE user_id = $1 AND group_id = ANY($2) AND rate_percent IS NULL AND rate_multiplier IS NULL AND rpm_override IS NULL`,
				userID, pq.Array(clearGroupIDs)); err != nil {
				return err
			}
		}

		if len(upsertGroupIDs) > 0 {
			now := time.Now()
			_, err := tx.ExecContext(ctx, `
			INSERT INTO user_group_rate_multipliers (user_id, group_id, rate_percent, created_at, updated_at)
			SELECT
				$1::bigint,
				data.group_id,
				data.rate_percent,
				$2::timestamptz,
				$2::timestamptz
			FROM unnest($3::bigint[], $4::double precision[]) AS data(group_id, rate_percent)
			ON CONFLICT (user_id, group_id)
			DO UPDATE SET
				rate_percent = EXCLUDED.rate_percent,
				updated_at = EXCLUDED.updated_at
		`, userID, now, pq.Array(upsertGroupIDs), pq.Array(upsertPercents))
			if err != nil {
				return err
			}
		}

		return nil
	})
}

// SyncGroupRateMultipliers 同步分组的 rate_percent 部分（不触动 rpm_override）。
// 语义：
//   - 未出现在 entries 中的用户行：rate_multiplier 归 NULL；若 rpm_override 也为 NULL 则整行删除。
//   - 出现的用户行：upsert rate_multiplier。
func (r *userGroupRateRepository) SyncGroupRateMultipliers(ctx context.Context, groupID int64, entries []service.GroupRateMultiplierInput) error {
	entries = dedupeGroupRateMultiplierEntries(entries)
	return r.withTransaction(ctx, func(tx userGroupRateSQLExecutor) error {
		keepUserIDs := make([]int64, 0, len(entries))
		for _, e := range entries {
			keepUserIDs = append(keepUserIDs, e.UserID)
		}

		// 未在 entries 列表中的行：清空 rate_percent；触发器同步清空兼容影子列。
		if len(keepUserIDs) == 0 {
			if _, err := tx.ExecContext(ctx, `
			UPDATE user_group_rate_multipliers
			SET rate_percent = NULL, updated_at = NOW()
			WHERE group_id = $1
		`, groupID); err != nil {
				return err
			}
		} else {
			if _, err := tx.ExecContext(ctx, `
			UPDATE user_group_rate_multipliers
			SET rate_percent = NULL, updated_at = NOW()
			WHERE group_id = $1 AND user_id <> ALL($2)
		`, groupID, pq.Array(keepUserIDs)); err != nil {
				return err
			}
		}

		// 清空后若整行 NULL 则删除。
		if _, err := tx.ExecContext(ctx, `
		DELETE FROM user_group_rate_multipliers
		WHERE group_id = $1 AND rate_percent IS NULL AND rate_multiplier IS NULL AND rpm_override IS NULL
	`, groupID); err != nil {
			return err
		}

		if len(entries) == 0 {
			return nil
		}

		userIDs := make([]int64, len(entries))
		percents := make([]float64, len(entries))
		for i, e := range entries {
			userIDs[i] = e.UserID
			percents[i] = *e.RatePercent
		}
		now := time.Now()
		_, err := tx.ExecContext(ctx, `
		INSERT INTO user_group_rate_multipliers (user_id, group_id, rate_percent, created_at, updated_at)
		SELECT data.user_id, $1::bigint, data.rate_percent, $2::timestamptz, $2::timestamptz
		FROM unnest($3::bigint[], $4::double precision[]) AS data(user_id, rate_percent)
		ON CONFLICT (user_id, group_id)
		DO UPDATE SET rate_percent = EXCLUDED.rate_percent, updated_at = EXCLUDED.updated_at
	`, groupID, now, pq.Array(userIDs), pq.Array(percents))
		return err
	})
}

// SyncGroupRPMOverrides 同步分组的 rpm_override 部分（不触动 rate_multiplier）。
// 语义：
//   - 未出现的用户行：rpm_override 归 NULL；若 rate_multiplier 也为 NULL 则整行删除。
//   - 出现的用户行：若 RPMOverride 为 nil 则清空；非 nil 则 upsert。
func (r *userGroupRateRepository) SyncGroupRPMOverrides(ctx context.Context, groupID int64, entries []service.GroupRPMOverrideInput) error {
	entries = dedupeGroupRPMOverrideEntries(entries)

	keepUserIDs := make([]int64, 0, len(entries))
	var clearUserIDs []int64
	upsertUserIDs := make([]int64, 0, len(entries))
	upsertValues := make([]int32, 0, len(entries))
	for _, e := range entries {
		keepUserIDs = append(keepUserIDs, e.UserID)
		if e.RPMOverride == nil {
			clearUserIDs = append(clearUserIDs, e.UserID)
		} else {
			upsertUserIDs = append(upsertUserIDs, e.UserID)
			upsertValues = append(upsertValues, int32(*e.RPMOverride))
		}
	}

	return r.withTransaction(ctx, func(tx userGroupRateSQLExecutor) error {

		// 未在 entries 列表中的行：清空 rpm_override。
		if len(keepUserIDs) == 0 {
			if _, err := tx.ExecContext(ctx, `
			UPDATE user_group_rate_multipliers
			SET rpm_override = NULL, updated_at = NOW()
			WHERE group_id = $1
		`, groupID); err != nil {
				return err
			}
		} else {
			if _, err := tx.ExecContext(ctx, `
			UPDATE user_group_rate_multipliers
			SET rpm_override = NULL, updated_at = NOW()
			WHERE group_id = $1 AND user_id <> ALL($2)
		`, groupID, pq.Array(keepUserIDs)); err != nil {
				return err
			}
		}

		// 显式 clear 的行。
		if len(clearUserIDs) > 0 {
			if _, err := tx.ExecContext(ctx, `
			UPDATE user_group_rate_multipliers
			SET rpm_override = NULL, updated_at = NOW()
			WHERE group_id = $1 AND user_id = ANY($2)
		`, groupID, pq.Array(clearUserIDs)); err != nil {
				return err
			}
		}

		// 清空后若整行 NULL 则删除。
		if _, err := tx.ExecContext(ctx, `
		DELETE FROM user_group_rate_multipliers
		WHERE group_id = $1 AND rate_percent IS NULL AND rate_multiplier IS NULL AND rpm_override IS NULL
	`, groupID); err != nil {
			return err
		}

		if len(upsertUserIDs) > 0 {
			now := time.Now()
			if _, err := tx.ExecContext(ctx, `
			INSERT INTO user_group_rate_multipliers (user_id, group_id, rpm_override, created_at, updated_at)
			SELECT data.user_id, $1::bigint, data.rpm_override, $2::timestamptz, $2::timestamptz
			FROM unnest($3::bigint[], $4::integer[]) AS data(user_id, rpm_override)
			ON CONFLICT (user_id, group_id)
			DO UPDATE SET rpm_override = EXCLUDED.rpm_override, updated_at = EXCLUDED.updated_at
		`, groupID, now, pq.Array(upsertUserIDs), pq.Array(upsertValues)); err != nil {
				return err
			}
		}

		return nil
	})
}

// ClearGroupRPMOverrides 清空指定分组所有行的 rpm_override。
func (r *userGroupRateRepository) ClearGroupRPMOverrides(ctx context.Context, groupID int64) error {
	if _, err := r.sql.ExecContext(ctx, `
		UPDATE user_group_rate_multipliers
		SET rpm_override = NULL, updated_at = NOW()
		WHERE group_id = $1
	`, groupID); err != nil {
		return err
	}
	_, err := r.sql.ExecContext(ctx, `
		DELETE FROM user_group_rate_multipliers
		WHERE group_id = $1 AND rate_percent IS NULL AND rate_multiplier IS NULL AND rpm_override IS NULL
	`, groupID)
	return err
}

// DeleteByGroupID 删除指定分组的所有用户专属条目
func (r *userGroupRateRepository) DeleteByGroupID(ctx context.Context, groupID int64) error {
	_, err := r.sql.ExecContext(ctx, `DELETE FROM user_group_rate_multipliers WHERE group_id = $1`, groupID)
	return err
}

// DeleteByUserID 删除指定用户的所有专属条目
func (r *userGroupRateRepository) DeleteByUserID(ctx context.Context, userID int64) error {
	_, err := r.sql.ExecContext(ctx, `DELETE FROM user_group_rate_multipliers WHERE user_id = $1`, userID)
	return err
}
