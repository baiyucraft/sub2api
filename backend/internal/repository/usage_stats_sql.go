package repository

import (
	"context"
	"database/sql"
	"errors"
	"time"

	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/pkg/usagestats"
)

// SET LOCAL must precede planning and run on the connection that consumes
// the rows. Never change the session default or return an open cursor.
func withUsageStatsSQL(ctx context.Context, q sqlExecutor, read func(sqlExecutor) error) (err error) {
	if !usagestats.IsAdminStats(ctx) {
		return read(q)
	}
	if tx := dbent.TxFromContext(ctx); tx != nil {
		q = tx
	}
	if db, ok := q.(sqlTransactor); ok {
		tx, beginErr := db.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
		if beginErr != nil {
			return beginErr
		}
		defer func() {
			if rollbackErr := tx.Rollback(); rollbackErr != nil && !errors.Is(rollbackErr, sql.ErrTxDone) {
				err = errors.Join(err, rollbackErr)
			}
		}()
		q = tx
	} else {
		switch q.(type) {
		case *sql.Tx, *dbent.Tx:
			// Rewind only this read, including the setting and any failed
			// statement. The caller owns all earlier writes and the transaction.
			if _, err := q.ExecContext(ctx, "SAVEPOINT admin_usage_stats"); err != nil {
				return err
			}
			defer func() {
				cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Second)
				defer cancel()
				_, restoreErr := q.ExecContext(cleanup, "ROLLBACK TO SAVEPOINT admin_usage_stats")
				if restoreErr == nil {
					_, restoreErr = q.ExecContext(cleanup, "RELEASE SAVEPOINT admin_usage_stats")
				}
				if restoreErr != nil {
					err = errors.Join(err, restoreErr)
				}
			}()
		default:
			// Query-only test adapters cannot guarantee connection affinity.
			return read(q)
		}
	}
	if _, err := q.ExecContext(ctx, "SET LOCAL jit = off"); err != nil {
		return err
	}
	return read(q)
}
