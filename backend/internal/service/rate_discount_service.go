package service

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"log/slog"
	"math"
	"slices"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/timezone"
)

func validDiscountPrecision(v float64) bool { return math.Round(v*10000)/10000 == v }

const rateDiscountTimezone = "Asia/Shanghai"

var ErrRateDiscountVersionConflict = errors.New("rate discount settings changed; reload before saving")

type RateDiscountTier struct {
	ThresholdUSD float64 `json:"threshold_usd"`
	RatePercent  float64 `json:"rate_percent"`
}

type RateDiscountSettings struct {
	ActiveTiers     []RateDiscountTier `json:"active_tiers"`
	ActiveVersion   int64              `json:"active_version"`
	PendingTiers    []RateDiscountTier `json:"pending_tiers,omitempty"`
	PendingVersion  *int64             `json:"pending_version,omitempty"`
	EffectiveOn     string             `json:"effective_on,omitempty"`
	ExpectedVersion int64              `json:"expected_version"`
	UpdatedAt       time.Time          `json:"updated_at"`
}

type UserRateDiscountSnapshot struct {
	UserID            int64     `json:"user_id"`
	SpendUSD          *float64  `json:"spend_usd"`
	TierThreshold     *float64  `json:"tier_threshold_usd"`
	NextTierThreshold *float64  `json:"next_tier_threshold_usd"`
	RatePercent       *float64  `json:"rate_percent"`
	ConfigVersion     int64     `json:"config_version"`
	QualificationOn   string    `json:"qualification_date"`
	WindowStart       time.Time `json:"window_start"`
	WindowEnd         time.Time `json:"window_end"`
	NextRefreshAt     time.Time `json:"next_refresh_at"`
	CoverageComplete  bool      `json:"coverage_complete"`
	CoverageReason    string    `json:"coverage_reason,omitempty"`
	CapturedAt        time.Time `json:"captured_at"`
}

type RateDiscountSettingsInput struct {
	ExpectedVersion int64              `json:"expected_version"`
	Tiers           []RateDiscountTier `json:"tiers"`
}

type RateDiscountService struct {
	db                *sql.DB
	aggregateTimezone string
}

func DefaultRateDiscountTiers() []RateDiscountTier {
	return []RateDiscountTier{{200, 99}, {500, 98}, {1000, 97}, {2000, 96}, {5000, 95}}
}

func ValidateRateDiscountTiers(tiers []RateDiscountTier) error {
	if len(tiers) == 0 || len(tiers) > 32 {
		return errors.New("rate discount requires between 1 and 32 tiers")
	}
	for i, tier := range tiers {
		if tier.ThresholdUSD <= 0 || tier.ThresholdUSD >= 1e10 || !validDiscountPrecision(tier.ThresholdUSD) || math.IsNaN(tier.ThresholdUSD) || math.IsInf(tier.ThresholdUSD, 0) {
			return errors.New("tier thresholds must be positive, below 10 billion USD, with up to four decimal places")
		}
		if tier.RatePercent < 0 || !validDiscountPrecision(tier.RatePercent) || tier.RatePercent > 100 || math.IsNaN(tier.RatePercent) || math.IsInf(tier.RatePercent, 0) {
			return errors.New("tier rate percent must be between 0 and 100, with up to four decimal places")
		}
		if i > 0 && (tier.ThresholdUSD <= tiers[i-1].ThresholdUSD || tier.RatePercent >= tiers[i-1].RatePercent) {
			return errors.New("tier thresholds must increase and rate percentages must decrease")
		}
	}
	return nil
}

func NewRateDiscountService(db *sql.DB) *RateDiscountService {
	return &RateDiscountService{db: db, aggregateTimezone: timezone.Name()}
}

func (s *RateDiscountService) available() error {
	if s == nil || s.db == nil {
		return errors.New("rate discount database is unavailable")
	}
	return nil
}

func (s *RateDiscountService) GetSettings(ctx context.Context) (*RateDiscountSettings, error) {
	return s.publish(ctx, nil)
}

func (s *RateDiscountService) SaveSettings(ctx context.Context, in RateDiscountSettingsInput) (*RateDiscountSettings, error) {
	if err := ValidateRateDiscountTiers(in.Tiers); err != nil {
		return nil, err
	}
	return s.publish(ctx, &in)
}

const discountToday = `(clock_timestamp() AT TIME ZONE 'Asia/Shanghai')::date`

// Serialize saving, rollover and retries across all instances. Read the clock
// after acquiring the lock: a writer can have waited across midnight.
func (s *RateDiscountService) publish(ctx context.Context, in *RateDiscountSettingsInput) (*RateDiscountSettings, error) {
	if err := s.available(); err != nil {
		return nil, err
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	var settings RateDiscountSettings
	var active, pending []byte
	var published, reason string
	err = tx.QueryRowContext(ctx, `SELECT active_tiers,active_version,pending_tiers,pending_version,
        COALESCE(to_char(pending_effective_on,'YYYY-MM-DD'),''),updated_at,
        COALESCE(to_char(published_on,'YYYY-MM-DD'),''),coverage_reason
        FROM user_rate_discount_settings WHERE id=1 FOR UPDATE`).Scan(&active, &settings.ActiveVersion,
		&pending, &settings.PendingVersion, &settings.EffectiveOn, &settings.UpdatedAt, &published, &reason)
	if err != nil {
		return nil, err
	}
	var day, tomorrow string
	err = tx.QueryRowContext(ctx, `WITH d AS (SELECT `+discountToday+` AS today)
        SELECT to_char(today,'YYYY-MM-DD'),to_char(today+1,'YYYY-MM-DD') FROM d`).Scan(&day, &tomorrow)
	if err != nil {
		return nil, err
	}
	if settings.PendingVersion != nil && settings.EffectiveOn <= day {
		published = ""
		active, pending = pending, nil
		settings.ActiveVersion, settings.PendingVersion, settings.EffectiveOn = *settings.PendingVersion, nil, ""
		_, err = tx.ExecContext(ctx, `UPDATE user_rate_discount_settings SET active_tiers=pending_tiers,
          active_version=pending_version,pending_tiers=NULL,pending_version=NULL,pending_effective_on=NULL WHERE id=1`)
		if err != nil {
			return nil, err
		}
	}
	if err = json.Unmarshal(active, &settings.ActiveTiers); err != nil {
		return nil, err
	}
	if published != day || reason != "" {
		if err = s.publishQualifications(ctx, tx, day, active, settings.ActiveVersion); err != nil {
			return nil, err
		}
	}
	settings.ExpectedVersion = settings.ActiveVersion
	latest := settings.ActiveTiers
	if settings.PendingVersion != nil {
		if err = json.Unmarshal(pending, &settings.PendingTiers); err != nil {
			return nil, err
		}
		settings.ExpectedVersion = *settings.PendingVersion
		latest = settings.PendingTiers
	}
	// A duplicated request may carry the version from before its first save.
	if in != nil && !slices.Equal(latest, in.Tiers) {
		if in.ExpectedVersion != settings.ExpectedVersion {
			return nil, ErrRateDiscountVersionConflict
		}
		encoded, err := json.Marshal(in.Tiers)
		if err != nil {
			return nil, err
		}
		version := settings.ExpectedVersion + 1
		err = tx.QueryRowContext(ctx, `UPDATE user_rate_discount_settings SET pending_tiers=$1::jsonb,
            pending_version=$2,pending_effective_on=$3::date,updated_at=clock_timestamp() WHERE id=1 RETURNING updated_at`,
			string(encoded), version, tomorrow).Scan(&settings.UpdatedAt)
		if err != nil {
			return nil, err
		}
		settings.PendingVersion, settings.ExpectedVersion, settings.PendingTiers, settings.EffectiveOn = &version, version, in.Tiers, tomorrow
	}
	if err = tx.Commit(); err != nil {
		return nil, err
	}
	return &settings, nil
}

// Only the permanent daily aggregate has a contiguous coverage certificate.
// Its user_spend is SUM(actual_cost), including subscriptions and manual groups.
// No snapshot is inserted from a partial window. While waiting for coverage,
// readers retain the last proven tier and cannot mistake missing spend for zero.
func (s *RateDiscountService) publishQualifications(ctx context.Context, tx *sql.Tx, day string, tiers []byte, version int64) error {
	var covered bool
	err := tx.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM usage_dashboard_user_backfill_state
        WHERE id=1 AND status='available'
          AND coverage_start <= (($1::date-30)::timestamp AT TIME ZONE 'Asia/Shanghai')
          AND coverage_end >= ($1::date::timestamp AT TIME ZONE 'Asia/Shanghai'))`, day).Scan(&covered)
	if err != nil {
		return err
	}
	reason := ""
	switch {
	case s.aggregateTimezone != rateDiscountTimezone:
		reason = "aggregate_timezone_mismatch"
	case !covered:
		reason = "incomplete_daily_coverage"
	default:
		_, err = tx.ExecContext(ctx, `
        WITH totals AS (
          SELECT user_id, SUM(spend) AS amount FROM (
            SELECT user_id,user_spend AS spend FROM usage_dashboard_user_daily WHERE bucket_date >= $1::date-30 AND bucket_date < $1::date
            UNION ALL
            SELECT user_id,spend_usd FROM user_rate_discount_late_usage WHERE bucket_date >= $1::date-30 AND bucket_date < $1::date
          ) source GROUP BY user_id
        ), tiers AS (
          SELECT * FROM jsonb_to_recordset($2::jsonb) AS t(threshold_usd numeric,rate_percent numeric)
        ), bounds AS (
          SELECT *,lead(threshold_usd) OVER (ORDER BY threshold_usd) AS next_threshold FROM tiers
          UNION ALL SELECT NULL,NULL,min(threshold_usd) FROM tiers
        )
        INSERT INTO user_rate_discount_daily_snapshots
          (user_id,qualification_date,spend_usd,tier_threshold_usd,next_tier_threshold_usd,rate_percent,config_version,
           window_start,window_end,next_refresh_at,captured_at)
        SELECT u.id,$1::date,COALESCE(t.amount,0),b.threshold_usd,b.next_threshold,b.rate_percent,$3,
           ($1::date-30)::timestamp AT TIME ZONE 'Asia/Shanghai',
           $1::date::timestamp AT TIME ZONE 'Asia/Shanghai',
           ($1::date+1)::timestamp AT TIME ZONE 'Asia/Shanghai',statement_timestamp()
        FROM users u LEFT JOIN totals t ON t.user_id=u.id
        JOIN bounds b ON (b.threshold_usd IS NULL OR COALESCE(t.amount,0)>=b.threshold_usd)
          AND (b.next_threshold IS NULL OR COALESCE(t.amount,0)<b.next_threshold)
        WHERE u.deleted_at IS NULL
        ON CONFLICT (user_id,qualification_date) DO NOTHING`, day, string(tiers), version)
		if err != nil {
			return err
		}
		if _, err = tx.ExecContext(ctx, `DELETE FROM user_rate_discount_late_usage WHERE bucket_date < $1::date-30`, day); err != nil {
			return err
		}
	}
	_, err = tx.ExecContext(ctx, `UPDATE user_rate_discount_settings SET published_on=$1::date,coverage_reason=$2
        WHERE id=1 AND (published_on IS DISTINCT FROM $1::date OR coverage_reason<>$2)`, day, reason)
	return err
}

func (s *RateDiscountService) GetUserSnapshot(ctx context.Context, userID int64) (*UserRateDiscountSnapshot, error) {
	if err := s.available(); err != nil {
		return nil, err
	}
	for attempt := 0; attempt < 2; attempt++ {
		var result UserRateDiscountSnapshot
		result.UserID = userID
		// A new user created after publication starts below the first tier.
		// An unavailable day returns only a previously verified rate, never
		// yesterday's spend or next threshold as today's progress.
		err := s.db.QueryRowContext(ctx, `WITH d AS (SELECT `+discountToday+` AS today)
        SELECT to_char(today,'YYYY-MM-DD'), (today-30)::timestamp AT TIME ZONE 'Asia/Shanghai',
          today::timestamp AT TIME ZONE 'Asia/Shanghai',(today+1)::timestamp AT TIME ZONE 'Asia/Shanghai',
          cfg.coverage_reason,COALESCE(q.config_version,cfg.active_version),COALESCE(q.captured_at,statement_timestamp()),
          CASE WHEN cfg.coverage_reason='' THEN COALESCE(q.spend_usd,0) END,
          q.tier_threshold_usd,q.rate_percent,
          CASE WHEN cfg.coverage_reason='' THEN CASE WHEN q.user_id IS NULL THEN (cfg.active_tiers->0->>'threshold_usd')::numeric
               ELSE q.next_tier_threshold_usd END END
        FROM d JOIN user_rate_discount_settings cfg ON cfg.id=1 AND cfg.published_on=d.today
        LEFT JOIN LATERAL (SELECT * FROM user_rate_discount_daily_snapshots
           WHERE user_id=$1 AND qualification_date<=today AND (qualification_date=today OR cfg.coverage_reason<>'')
           ORDER BY qualification_date DESC LIMIT 1) q ON TRUE`, userID).Scan(&result.QualificationOn, &result.WindowStart,
			&result.WindowEnd, &result.NextRefreshAt, &result.CoverageReason, &result.ConfigVersion,
			&result.CapturedAt, &result.SpendUSD, &result.TierThreshold, &result.RatePercent, &result.NextTierThreshold)
		if err == nil {
			result.CoverageComplete = result.CoverageReason == ""
			return &result, nil
		}
		if !errors.Is(err, sql.ErrNoRows) || attempt > 0 {
			return nil, err
		}
		if _, err = s.publish(ctx, nil); err != nil {
			return nil, err
		}
	}
	return nil, sql.ErrNoRows
}

// Schedule the next Beijing midnight explicitly. The read path also performs
// rollover, so a restart or delayed timer cannot reuse yesterday's cache.
func (s *RateDiscountService) start(wheel *TimingWheelService, repo DashboardAggregationRepository) {
	if wheel == nil || s.available() != nil {
		return
	}
	var refresh func()
	refresh = func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
		defer cancel()
		today, _ := activityDay(time.Now())
		var ready bool
		err := s.db.QueryRowContext(ctx, `SELECT COALESCE(published_on=`+discountToday+` AND coverage_reason='',false)
            FROM user_rate_discount_settings WHERE id=1`).Scan(&ready)
		if err == nil && !ready {
			if repo != nil && s.aggregateTimezone == rateDiscountTimezone {
				// Reuse the repository's coverage-aware backfill when dashboards are disabled.
				if aggErr := repo.EnsureUserUsageBackfill(ctx); aggErr != nil {
					slog.Warn("rate discount waiting for aggregation", "error", aggErr)
				}
			}
			_, err = s.publish(ctx, nil)
		}
		if err != nil {
			slog.Error("rate discount refresh failed", "error", err)
		}
		delay := time.Until(today.AddDate(0, 0, 1))
		if !ready || err != nil {
			if delay > time.Minute {
				delay = time.Minute
			}
		}
		if delay < time.Second {
			delay = time.Second
		}
		wheel.Schedule("rate-discount:publish", delay, refresh)
	}
	wheel.Schedule("rate-discount:publish", time.Second, refresh)
}

func rateDiscountTierForSpend(spend float64, tiers []RateDiscountTier) (*RateDiscountTier, *RateDiscountTier) {
	var current, next *RateDiscountTier
	for i := range tiers {
		if spend >= tiers[i].ThresholdUSD {
			current = &tiers[i]
		} else if next == nil {
			next = &tiers[i]
		}
	}
	return current, next
}
