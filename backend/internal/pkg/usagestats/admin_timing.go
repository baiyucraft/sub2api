package usagestats

import (
	"context"
	"errors"
	"net/http"
	"time"

	"github.com/google/uuid"
	"go.uber.org/zap"
)

type adminTimingKey struct{}

// WithAdminTiming is opt-in for the admin stats handler. The base logger must
// not inherit HTTP headers, caller-supplied request IDs or business filters.
func WithAdminTiming(ctx context.Context, base *zap.Logger, startDate, endDate string) context.Context {
	date := func(raw string) string {
		if len(raw) != len(time.DateOnly) {
			return ""
		}
		if _, err := time.Parse(time.DateOnly, raw); err != nil {
			return ""
		}
		return raw
	}
	log := base.Named("admin.usage.stats").With(
		zap.String("stats_trace_id", uuid.NewString()),
		zap.String("start_date", date(startDate)),
		zap.String("end_date", date(endDate)),
	)
	return context.WithValue(ctx, adminTimingKey{}, log)
}

// IsAdminStats identifies the handler's request scope, including shared refreshes.
// It does not depend on the logger's level or whether any records are emitted.
func IsAdminStats(ctx context.Context) bool {
	return ctx.Value(adminTimingKey{}) != nil
}

// AdminTiming carries only allowlisted measurements. WindowEnd is exclusive.
type AdminTiming struct {
	Stage       string
	Started     time.Time
	WindowStart *time.Time
	WindowEnd   *time.Time
	Rows        *int
	Status      int
	Cache       string
}

func (t AdminTiming) Record(ctx context.Context, err error) {
	log, ok := ctx.Value(adminTimingKey{}).(*zap.Logger)
	if !ok {
		return
	}
	class := "none"
	switch {
	case errors.Is(err, context.DeadlineExceeded) || (err != nil && ctx.Err() == context.DeadlineExceeded):
		class = "deadline_exceeded"
	case errors.Is(err, context.Canceled) || (err != nil && ctx.Err() == context.Canceled):
		class = "canceled"
	case t.Status == http.StatusBadRequest:
		class = "invalid_request"
	case err != nil:
		class = "error"
	}
	fields := []zap.Field{
		zap.String("stage", t.Stage),
		zap.Float64("duration_ms", float64(time.Since(t.Started))/float64(time.Millisecond)),
		zap.String("error_class", class),
	}
	if t.WindowStart != nil && t.WindowEnd != nil {
		fields = append(fields, zap.String("window_start", t.WindowStart.Format(time.RFC3339Nano)),
			zap.String("window_end", t.WindowEnd.Format(time.RFC3339Nano)))
	}
	if t.Rows != nil {
		fields = append(fields, zap.Int("rows", *t.Rows))
	}
	if t.Status != 0 {
		fields = append(fields, zap.Int("status", t.Status), zap.String("cache", t.Cache))
	}
	log.Info("admin_usage_stats_timing", fields...)
}

// RecordSingleRow counts a successfully scanned aggregate, not source records.
func (t AdminTiming) RecordSingleRow(ctx context.Context, err error) {
	rows := 0
	if err == nil {
		rows = 1
	}
	t.Rows = &rows
	t.Record(ctx, err)
}
