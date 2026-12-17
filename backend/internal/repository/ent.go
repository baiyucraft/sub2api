// Package repository 提供应用程序的基础设施层组件。
// 包括数据库连接初始化、ORM 客户端管理、Redis 连接、数据库迁移等核心功能。
package repository

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/pkg/timezone"
	"github.com/Wei-Shaw/sub2api/migrations"

	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	"github.com/lib/pq"
)

const (
	maxDatabaseInitializationRetries = 8
	databaseInitializationRetryBase  = time.Second
	databaseInitializationRetryMax   = 30 * time.Second
)

// initializeDatabaseWithRetry retries only errors that indicate PostgreSQL is
// temporarily unavailable during startup. Permanent configuration, migration,
// and data errors are returned immediately so they remain visible to operators.
func initializeDatabaseWithRetry(ctx context.Context, initialize func(context.Context) error) error {
	return initializeDatabaseWithRetryWithWait(ctx, initialize, waitForDatabaseInitializationRetry)
}

func initializeDatabaseWithRetryWithWait(
	ctx context.Context,
	initialize func(context.Context) error,
	wait func(context.Context, time.Duration) error,
) error {
	for attempt := 1; ; attempt++ {
		if err := initialize(ctx); err == nil {
			return nil
		} else {
			if !isTransientDatabaseInitializationError(err) || attempt > maxDatabaseInitializationRetries {
				return err
			}

			delay := databaseInitializationRetryBase * time.Duration(1<<(attempt-1))
			if delay > databaseInitializationRetryMax {
				delay = databaseInitializationRetryMax
			}
			slog.Warn("database initialization temporarily unavailable; retrying",
				"retry", attempt,
				"max_retries", maxDatabaseInitializationRetries,
				"retry_in", delay,
				"error", err,
			)
			if err := wait(ctx, delay); err != nil {
				return err
			}
		}
	}
}

func waitForDatabaseInitializationRetry(ctx context.Context, delay time.Duration) error {
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return nil
	}
}

func isTransientDatabaseInitializationError(err error) bool {
	var pqErr *pq.Error
	if !errors.As(err, &pqErr) {
		return false
	}
	code := string(pqErr.Code)
	return code == "57P03" || strings.HasPrefix(code, "08")
}

// InitEnt 初始化 Ent ORM 客户端并返回客户端实例和底层的 *sql.DB。
//
// 该函数执行以下操作：
//  1. 初始化全局时区设置，确保时间处理一致性
//  2. 建立 PostgreSQL 数据库连接
//  3. 自动执行数据库迁移，确保 schema 与代码同步
//  4. 创建并返回 Ent 客户端实例
//
// 重要提示：调用者必须负责关闭返回的 ent.Client（关闭时会自动关闭底层的 driver/db）。
//
// 参数：
//   - cfg: 应用程序配置，包含数据库连接信息和时区设置
//
// 返回：
//   - *ent.Client: Ent ORM 客户端，用于执行数据库操作
//   - *sql.DB: 底层的 SQL 数据库连接，可用于直接执行原生 SQL
//   - error: 初始化过程中的错误
func InitEnt(cfg *config.Config) (*ent.Client, *sql.DB, error) {
	verifyOnly, err := MigrationVerifyOnly()
	if err != nil {
		return nil, nil, err
	}
	// 优先初始化时区设置，确保所有时间操作使用统一的时区。
	// 这对于跨时区部署和日志时间戳的一致性至关重要。
	if err := timezone.Init(cfg.Timezone); err != nil {
		return nil, nil, err
	}

	// 构建包含时区信息的数据库连接字符串 (DSN)。
	// 时区信息会传递给 PostgreSQL，确保数据库层面的时间处理正确。
	dsn := cfg.Database.DSNWithTimezone(cfg.Timezone)

	// 使用 Ent 的 SQL 驱动打开 PostgreSQL 连接。
	// dialect.Postgres 指定使用 PostgreSQL 方言进行 SQL 生成。
	var drv *entsql.Driver
	if cfg.Server.EnableServerTiming {
		connector, err := pq.NewConnector(dsn)
		if err != nil {
			return nil, nil, err
		}
		drv = entsql.OpenDB(dialect.Postgres, sql.OpenDB(newServerTimingConnector(connector)))
	} else {
		var err error
		drv, err = entsql.Open(dialect.Postgres, dsn)
		if err != nil {
			return nil, nil, err
		}
	}
	applyDBPoolSettings(drv.DB(), cfg)

	// 确保数据库 schema 已准备就绪。
	// SQL 迁移文件是 schema 的权威来源（source of truth）。
	// 这种方式比 Ent 的自动迁移更可控，支持复杂的迁移场景。
	migrationCtx, cancel := context.WithTimeout(context.Background(), 10*time.Minute)
	defer cancel()
	if err := initializeDatabaseWithRetry(migrationCtx, func(ctx context.Context) error {
		if verifyOnly {
			return verifyMigrationSchema(ctx, drv.DB(), migrations.FS)
		}
		return applyMigrationsFS(ctx, drv.DB(), migrations.FS)
	}); err != nil {
		_ = drv.Close() // 迁移失败时关闭驱动，避免资源泄露
		return nil, nil, err
	}
	if !verifyOnly {
		if err := ensureGroupRateTimezoneSnapshots(migrationCtx, drv.DB(), timezone.Name()); err != nil {
			_ = drv.Close()
			return nil, nil, err
		}
	}

	// 创建 Ent 客户端，绑定到已配置的数据库驱动。
	client := ent.NewClient(ent.Driver(drv))

	// 启动阶段：从配置或数据库中确保系统密钥可用。
	if verifyOnly {
		if err := verifyBootstrapSecret(migrationCtx, client, cfg); err != nil {
			_ = client.Close()
			return nil, nil, err
		}
	} else if err := ensureBootstrapSecrets(migrationCtx, client, cfg); err != nil {
		_ = client.Close()
		return nil, nil, err
	}

	// 在密钥补齐后执行完整配置校验，避免空 jwt.secret 导致服务运行时失败。
	if err := cfg.Validate(); err != nil {
		_ = client.Close()
		return nil, nil, fmt.Errorf("validate config after secret bootstrap: %w", err)
	}

	if verifyOnly {
		return client, drv.DB(), nil
	}
	seedCtx, seedCancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer seedCancel()
	if err := ensureSimpleModeStartup(seedCtx, client, cfg); err != nil {
		_ = client.Close()
		return nil, nil, err
	}

	return client, drv.DB(), nil
}

func verifyBootstrapSecret(ctx context.Context, client *ent.Client, cfg *config.Config) error {
	stored, err := querySecuritySecretWithRetry(ctx, client, securitySecretKeyJWT)
	if err == nil {
		cfg.JWT.Secret = stored.Value
	} else if !isSecretNotFoundError(err) {
		return fmt.Errorf("read existing JWT configuration: %w", err)
	}
	cfg.JWT.Secret = strings.TrimSpace(cfg.JWT.Secret)
	if len(cfg.JWT.Secret) < 32 {
		return errors.New("verify-only startup requires an existing JWT configuration")
	}
	return nil
}

// RunMigrations applies the embedded SQL migrations without initializing Ent,
// Redis, HTTP servers, or background services. It is intended for coordinated
// maintenance windows where application writes must remain frozen.
func RunMigrations(cfg *config.Config) error {
	if cfg == nil {
		return fmt.Errorf("config is required")
	}
	if err := timezone.Init(cfg.Timezone); err != nil {
		return err
	}

	drv, err := entsql.Open(dialect.Postgres, cfg.Database.DSNWithTimezone(cfg.Timezone))
	if err != nil {
		return err
	}
	defer drv.Close()
	applyDBPoolSettings(drv.DB(), cfg)

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Minute)
	defer cancel()
	if err := applyMigrationsFS(ctx, drv.DB(), migrations.FS); err != nil {
		return err
	}
	return ensureGroupRateTimezoneSnapshots(ctx, drv.DB(), timezone.Name())
}

// PlanEmbeddedMigrations builds a read-only migration plan for the embedded
// candidate catalog and the configured database. It does not create tables,
// acquire the migration advisory lock, or execute SQL migrations.
func PlanEmbeddedMigrations(ctx context.Context, cfg *config.Config) (MigrationPlan, error) {
	if cfg == nil {
		return MigrationPlan{}, fmt.Errorf("config is required")
	}
	drv, err := entsql.Open(dialect.Postgres, cfg.Database.DSNWithTimezone(cfg.Timezone))
	if err != nil {
		return MigrationPlan{}, err
	}
	defer drv.Close()
	applyDBPoolSettings(drv.DB(), cfg)
	return PlanMigrations(ctx, drv.DB(), migrations.FS)
}

// PlanEmbeddedMigrationsFromRecords plans the embedded catalog against an
// immutable schema_migrations snapshot without opening a database connection.
// Release tooling uses this to prove that the VM plan is the same plan that
// was computed from production state.
func PlanEmbeddedMigrationsFromRecords(records []MigrationRecord) (MigrationPlan, error) {
	return PlanMigrationsFromRecords(migrations.FS, records)
}

// ApplyEmbeddedMigrationPlan executes only after the configured database and
// embedded catalog still match the supplied immutable plan.
func ApplyEmbeddedMigrationPlan(ctx context.Context, cfg *config.Config, expected MigrationPlan) error {
	if cfg == nil {
		return fmt.Errorf("config is required")
	}
	drv, err := entsql.Open(dialect.Postgres, cfg.Database.DSNWithTimezone(cfg.Timezone))
	if err != nil {
		return err
	}
	defer drv.Close()
	applyDBPoolSettings(drv.DB(), cfg)
	if err := ApplyMigrationPlan(ctx, drv.DB(), migrations.FS, expected); err != nil {
		return err
	}
	return ensureGroupRateTimezoneSnapshots(ctx, drv.DB(), timezone.Name())
}

// ensureSimpleModeStartup keeps admin concurrency setup independent of group seeding.
func ensureSimpleModeStartup(ctx context.Context, client *ent.Client, cfg *config.Config) error {
	if cfg.RunMode != config.RunModeSimple {
		return nil
	}
	if cfg.SimpleMode.AutoCreateDefaultGroups {
		if err := ensureSimpleModeDefaultGroups(ctx, client); err != nil {
			return err
		}
	}
	return ensureSimpleModeAdminConcurrency(ctx, client)
}
