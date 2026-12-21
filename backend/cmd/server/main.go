package main

//go:generate go run github.com/google/wire/cmd/wire

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	_ "github.com/Wei-Shaw/sub2api/ent/runtime"
	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/handler"
	"github.com/Wei-Shaw/sub2api/internal/pkg/logger"
	"github.com/Wei-Shaw/sub2api/internal/pkg/sysutil"
	"github.com/Wei-Shaw/sub2api/internal/repository"
	"github.com/Wei-Shaw/sub2api/internal/server"
	"github.com/Wei-Shaw/sub2api/internal/server/drain"
	"github.com/Wei-Shaw/sub2api/internal/server/graceful"
	"github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/Wei-Shaw/sub2api/internal/setup"
	"github.com/Wei-Shaw/sub2api/internal/web"

	"github.com/gin-gonic/gin"
)

//go:embed VERSION
var embeddedVersion string

// Build-time variables (can be set by ldflags)
var (
	Version   = ""
	Commit    = "unknown"
	Date      = "unknown"
	BuildType = "source" // "source" for manual builds, "release" for CI builds (set by ldflags)
)

func init() {
	// 如果 Version 已通过 ldflags 注入（例如 -X main.Version=...），则不要覆盖。
	if strings.TrimSpace(Version) != "" {
		return
	}

	// 默认从 embedded VERSION 文件读取版本号（编译期打包进二进制）。
	Version = strings.TrimSpace(embeddedVersion)
	if Version == "" {
		Version = "0.0.0-dev"
	}
}

func main() {
	// Parse command line flags before heavy bootstrap so supervisor capability
	// probes (-graceful-check) and -version return immediately.
	setupMode := flag.Bool("setup", false, "Run setup wizard in CLI mode")
	billingHandoff := flag.String("billing-handoff-json", "", "Verify and switch billing writer mode during downtime")
	migrateOnly := flag.Bool("migrate-only", false, "Apply database migrations and exit")
	migrationPlanJSON := flag.Bool("migration-plan-json", false, "Print a read-only database migration plan as JSON and exit")
	migrationPlanSnapshotJSON := flag.String("migration-plan-snapshot-json", "", "Print a read-only migration plan from an immutable schema_migrations snapshot and exit")
	migrationApplyPlanJSON := flag.String("migration-apply-plan-json", "", "Apply a verified migration plan from JSON and exit")
	showVersion := flag.Bool("version", false, "Show version information")
	clearDashboardCache := flag.Bool("clear-dashboard-cache", false, "Clear and verify the configured dashboard snapshot, then exit")
	onlineGate := flag.String("migration-online-json", "", "Apply an authenticated online migration Gate and exit")
	gracefulCheck := flag.Bool(graceful.CheckFlag, false, "Internal probe for zero-downtime reload support")
	flag.Parse()
	// A listener alone cannot transfer this fork's billing lock, settlement
	// journal or per-slot health listener. Do not advertise hot reload.
	if *gracefulCheck {
		os.Exit(1)
	}
	var handoffRequested bool
	flag.Visit(func(option *flag.Flag) {
		handoffRequested = handoffRequested || option.Name == "billing-handoff-json"
	})
	if handoffRequested {
		if flag.NFlag() != 1 || flag.NArg() != 0 {
			log.Fatal("Billing handoff requires a single, independent command")
		}
		cfg, err := config.LoadForBootstrap()
		if err != nil {
			log.Fatal("Invalid billing handoff configuration")
		}
		client := repository.InitRedis(cfg)
		defer client.Close()
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
		defer cancel()
		receipt, err := repository.BillingHandoff(ctx, os.Getenv("DATA_DIR"), client, *billingHandoff, os.Getenv("SUB2API_BILLING_RECONCILIATION_SHA256"))
		if err != nil {
			log.Fatalf("Billing handoff blocked: %v", err)
		}
		if err := json.NewEncoder(os.Stdout).Encode(receipt); err != nil {
			log.Fatal("Failed to write billing handoff receipt")
		}
		return
	}
	verifyOnly, modeErr := repository.MigrationVerifyOnly()
	if modeErr != nil {
		log.Fatal(modeErr)
	}
	var onlineRequested bool
	flag.Visit(func(option *flag.Flag) {
		onlineRequested = onlineRequested || option.Name == "migration-online-json"
	})
	if onlineRequested {
		if *onlineGate == "" || flag.NFlag() != 1 || flag.NArg() != 0 {
			log.Fatal("Online migration requires a single, independent command")
		}
		if err := runOnlineMigration(*onlineGate); err != nil {
			log.Fatalf("Online migration paused: %v", err)
		}
		return
	}
	if verifyOnly && (*setupMode || *migrateOnly || *migrationApplyPlanJSON != "") {
		log.Fatal("Setup and legacy migration commands are disabled in verify-only mode")
	}
	if *clearDashboardCache {
		if *setupMode || *migrateOnly || *migrationPlanJSON || *migrationPlanSnapshotJSON != "" || *migrationApplyPlanJSON != "" || *showVersion {
			fmt.Fprintln(os.Stderr, "dashboard_cache_refresh=failed reason=conflicting_mode")
			os.Exit(2)
		}
		cfg, err := config.LoadForBootstrap()
		if err != nil {
			fmt.Fprintln(os.Stderr, "dashboard_cache_refresh=failed reason=config_invalid")
			os.Exit(1)
		}
		rdb := repository.InitRedis(cfg)
		defer rdb.Close()
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		if err := clearDashboardSnapshot(ctx, repository.NewDashboardCache(rdb, cfg)); err != nil {
			fmt.Fprintln(os.Stderr, "dashboard_cache_refresh=failed reason=cache_operation_failed")
			os.Exit(1)
		}
		fmt.Println(`{"dashboard_cache_cleared":true}`)
		return
	}

	if *showVersion {
		log.Printf("Sub2API %s (commit: %s, built: %s)\n", Version, Commit, Date)
		return
	}
	if *migrationPlanJSON || *migrationPlanSnapshotJSON != "" {
		if *migrationPlanJSON && *migrationPlanSnapshotJSON != "" {
			log.Fatal("Only one migration plan input may be selected")
		}
		if *migrationPlanSnapshotJSON != "" {
			data, err := os.ReadFile(*migrationPlanSnapshotJSON)
			if err != nil {
				log.Fatalf("Failed to read migration snapshot: %v", err)
			}
			var snapshot struct {
				SchemaMigrations []repository.MigrationRecord `json:"schema_migrations"`
			}
			if err := json.Unmarshal(data, &snapshot); err != nil || snapshot.SchemaMigrations == nil {
				log.Fatalf("Failed to decode migration snapshot")
			}
			plan, planErr := repository.PlanEmbeddedMigrationsFromRecords(snapshot.SchemaMigrations)
			encoded, err := repository.MigrationPlanJSON(plan)
			if err != nil {
				log.Fatalf("Failed to encode migration plan: %v", err)
			}
			if _, err := fmt.Fprintln(os.Stdout, string(encoded)); err != nil {
				log.Fatalf("Failed to write migration plan: %v", err)
			}
			if planErr != nil {
				log.Fatalf("Migration plan rejected: %v", planErr)
			}
			return
		}
		cfg, err := config.LoadForBootstrap()
		if err != nil {
			log.Fatalf("Failed to load migration config: %v", err)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
		plan, planErr := repository.PlanEmbeddedMigrations(ctx, cfg)
		cancel()
		data, err := repository.MigrationPlanJSON(plan)
		if err != nil {
			log.Fatalf("Failed to encode migration plan: %v", err)
		}
		if _, err := fmt.Fprintln(os.Stdout, string(data)); err != nil {
			log.Fatalf("Failed to write migration plan: %v", err)
		}
		if planErr != nil {
			log.Fatalf("Migration plan rejected: %v", planErr)
		}
		return
	}

	// Machine-readable migration plan commands must keep stdout JSON-only. The
	// bootstrap logger writes informational entries to stdout, so initialize it
	// only after these commands have returned.
	logger.InitBootstrap()
	defer logger.Sync()

	if *migrationApplyPlanJSON != "" {
		data, err := os.ReadFile(*migrationApplyPlanJSON)
		if err != nil {
			log.Fatalf("Failed to read migration execution plan: %v", err)
		}
		var expected repository.MigrationPlan
		if err := json.Unmarshal(data, &expected); err != nil {
			log.Fatalf("Failed to decode migration execution plan: %v", err)
		}
		cfg, err := config.LoadForBootstrap()
		if err != nil {
			log.Fatalf("Failed to load migration config: %v", err)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Minute)
		defer cancel()
		if err := repository.ApplyEmbeddedMigrationPlan(ctx, cfg, expected); err != nil {
			log.Fatalf("Migration plan execution failed: %v", err)
		}
		log.Println("Verified migration plan completed")
		return
	}
	if *migrateOnly {
		cfg, err := config.LoadForBootstrap()
		if err != nil {
			log.Fatalf("Failed to load migration config: %v", err)
		}
		if err := repository.RunMigrations(cfg); err != nil {
			log.Fatalf("Migration failed: %v", err)
		}
		log.Println("Database migrations completed")
		return
	}

	// CLI setup mode runs directly without spawning a background supervisor.
	if *setupMode {
		if err := setup.RunCLI(); err != nil {
			log.Fatalf("Setup failed: %v", err)
		}
		return
	}

	// Keep the existing single writer even on Unix and in legacy images.
	// A worker handshake would bypass the slot entrypoint and its checks.
	if inheritedWorkerRequested() {
		log.Fatal("Inherited worker mode is incompatible with billing writer ownership")
	}

	rt, err := graceful.InitRuntime()
	if err != nil {
		log.Fatalf("Failed to initialize server runtime: %v", err)
	}
	defer rt.Close()

	// Check if setup is needed
	if setup.NeedsSetup() {
		if verifyOnly {
			log.Fatal("Verify-only startup requires an installed application")
		}
		// Check if auto-setup is enabled (for Docker deployment)
		if setup.AutoSetupEnabled() {
			log.Println("Auto setup mode enabled...")
			if err := setup.AutoSetupFromEnv(); err != nil {
				log.Fatalf("Auto setup failed: %v", err)
			}
			// Continue to main server after auto-setup
		} else {
			log.Println("First run detected, starting setup wizard...")
			runSetupServer(rt)
			return
		}
	}

	// Normal server mode
	runMainServer(rt)
}

func inheritedWorkerRequested() bool {
	return os.Getenv(graceful.WorkerEnv) == "1"
}

func runSetupServer(rt *graceful.Runtime) {
	r := gin.New()
	r.Use(middleware.Recovery())
	r.Use(middleware.CORS(config.CORSConfig{}))
	r.Use(middleware.SecurityHeaders(config.CSPConfig{Enabled: true, Policy: config.DefaultCSPPolicy}, nil))

	// Register setup routes
	setup.RegisterRoutes(r)

	// Serve embedded frontend if available
	if web.HasEmbeddedFrontend() {
		r.Use(web.ServeEmbeddedFrontend())
	}

	addr := config.GetServerAddress()
	if ln := rt.Listener(); ln != nil {
		addr = ln.Addr().String()
	}
	log.Printf("Setup wizard available at http://%s", addr)
	log.Println("Complete the setup wizard to configure Sub2API")

	protocols := new(http.Protocols)
	protocols.SetHTTP1(true)
	protocols.SetUnencryptedHTTP2(true)

	server := &http.Server{
		Addr:              addr,
		Handler:           r,
		ReadHeaderTimeout: 30 * time.Second,
		IdleTimeout:       120 * time.Second,
		Protocols:         protocols,
	}

	serveErrCh := startHTTPServer(server, rt.Listener())
	if err := rt.NotifyReady(); err != nil {
		log.Printf("Warning: failed to notify supervisor of setup server readiness: %v", err)
	}

	select {
	case err := <-serveErrCh:
		if err != nil {
			log.Fatalf("Failed to start setup server: %v", err)
		}
	case sig := <-waitShutdownChan(rt):
		if sig.Mode == graceful.ModeBlueGreenDrain {
			rt.PrepareBlueGreenDrain(server, sig)
		}
		shutdownServer(server, config.ServerConfig{
			ShutdownTimeoutSeconds:       5,
			GracefulReloadTimeoutSeconds: 30,
		}, sig, nil)
	}
}

func runMainServer(rt *graceful.Runtime) {
	var startup sync.Mutex
	shutdown := make(chan graceful.ShutdownSignal, 1)
	go func() {
		sig := rt.WaitShutdown()
		startup.Lock()
		service.StopReleaseActivation()
		startup.Unlock()
		shutdown <- sig
	}()
	monitor, err := server.ConfigureReleaseMonitor()
	if err != nil {
		log.Fatalf("Invalid release environment: %v", err)
	}
	if monitor != nil {
		dataDir := filepath.Dir(strings.TrimSpace(os.Getenv("SUB2API_BACKGROUND_ACTIVATION_FILE")))
		if err := web.PrepareReleaseAssets(dataDir); err != nil {
			log.Fatalf("Failed to prepare release assets: %v", err)
		}
	}
	cfg, err := config.LoadForBootstrap()
	if err != nil {
		log.Fatalf("Failed to load config: %v", err)
	}
	if err := logger.Init(logger.OptionsFromConfig(cfg.Log)); err != nil {
		log.Fatalf("Failed to initialize logger: %v", err)
	}
	if cfg.RunMode == config.RunModeSimple {
		log.Println("WARNING: Running in SIMPLE mode - billing and quota checks are DISABLED")
	}

	buildInfo := handler.BuildInfo{
		Version:   Version,
		BuildType: BuildType,
	}

	writerDirectory := setup.GetDataDir()
	if monitor != nil {
		writerDirectory = filepath.Dir(strings.TrimSpace(os.Getenv("SUB2API_BACKGROUND_ACTIVATION_FILE")))
	}
	writerClient := repository.InitRedis(cfg)
	writerCtx, stopWriterCheck := context.WithTimeout(context.Background(), 10*time.Second)
	writerLock, err := repository.AcquireBillingWriter(writerCtx, writerDirectory, writerClient, monitor != nil)
	stopWriterCheck()
	_ = writerClient.Close()
	if err != nil {
		log.Fatalf("Billing writer blocked: %v", err)
	}
	defer writerLock.Close()
	app, err := initializeApplication(buildInfo)
	if err != nil {
		log.Fatalf("Failed to initialize application: %v", err)
	}
	defer app.Cleanup()
	if service.ReleaseStopping() {
		return
	}
	var ordinaryRequests atomic.Int64
	if monitor != nil {
		dataDir := filepath.Dir(strings.TrimSpace(os.Getenv("SUB2API_BACKGROUND_ACTIVATION_FILE")))
		if err := monitor.StartSettlements(dataDir, app.Gateway); err != nil {
			log.Fatalf("Failed to initialize settlement journal: %v", err)
		}
	} else if cfg.Database.UserPlatformQuotaFlusherEnabled {
		if err := app.Gateway.StartOrdinaryQuotaJournal(writerDirectory); err != nil {
			log.Fatalf("Failed to initialize quota journal: %v", err)
		}
		next := app.Server.Handler
		app.Server.Handler = http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
			ordinaryRequests.Add(1)
			defer ordinaryRequests.Add(-1)
			next.ServeHTTP(writer, request)
		})
	}
	if app.PluginManager != nil {
		if err := app.PluginManager.Start(context.Background()); err != nil {
			log.Printf("Plugin manager started in degraded state: %v", err)
		}
	}
	if app.PromptAudit != nil {
		if err := app.PromptAudit.Start(context.Background()); err != nil {
			// Startup continues so unrelated APIs stay up. Fail-closed (unavailable)
			// applies only when a persisted blocking policy was observed; without
			// blocking intent, Prompt Audit stays ModeOff so the gateway remains
			// usable and administrators can still disable the feature (#4560).
			log.Printf("Prompt Audit started in degraded state: %v", err)
		}
	}

	abortStartup := func() bool {
		if !service.ReleaseStopping() {
			return false
		}
		if app.PrepareShutdown != nil {
			app.PrepareShutdown()
		}
		if monitor == nil && cfg.Database.UserPlatformQuotaFlusherEnabled {
			app.Gateway.ConfirmOrdinaryQuotaDrain()
		}
		return true
	}
	if abortStartup() {
		return
	}
	listener, err := net.Listen("tcp", app.Server.Addr)
	if err != nil {
		log.Fatalf("Failed to listen: %v", err)
	}
	defer listener.Close()
	if abortStartup() {
		return
	}
	if monitor != nil {
		control, err := monitor.Start(app.Server.Addr, func(ctx context.Context) bool {
			return app.DB.PingContext(ctx) == nil && app.Redis.Ping(ctx).Err() == nil
		})
		if err != nil {
			log.Fatalf("Failed to start release monitor: %v", err)
		}
		defer control.Close()
	}
	// Serialize the final transition to serving with the shutdown signal.
	// If initialization was interrupted, never enter the serving drain delay.
	startup.Lock()
	if service.ReleaseStopping() {
		startup.Unlock()
		abortStartup()
		return
	}
	service.CloseReleaseActivationRegistration()

	serveErrCh := startHTTPServer(app.Server, listener)
	if err := rt.NotifyReady(); err != nil {
		log.Printf("Warning: failed to notify supervisor of readiness: %v", err)
	}
	startup.Unlock()
	log.Printf("Server started on %s (pid=%d, boot_id=%s)", listener.Addr(), os.Getpid(), sysutil.BootID())

	var stopBackground func()
	if app.Lifecycle != nil {
		stopBackground = app.Lifecycle.StopBackground
	}

	select {
	case err := <-serveErrCh:
		if err != nil {
			log.Fatalf("Failed to start server: %v", err)
		}
	case sig := <-shutdown:
		log.Printf("Shutting down server (pid=%d, mode=%d)...", os.Getpid(), sig.Mode)
		if sig.Mode == graceful.ModeBlueGreenDrain {
			rt.PrepareBlueGreenDrain(app.Server, sig)
		}
		if app.PrepareShutdown != nil {
			app.PrepareShutdown()
		}
		drained := shutdownServer(app.Server, cfg.Server, sig, stopBackground)
		if !drained {
			log.Fatal("Request drain incomplete, leaving settlement evidence intact")
		}
		if monitor == nil && cfg.Database.UserPlatformQuotaFlusherEnabled && ordinaryRequests.Load() == 0 {
			app.Gateway.ConfirmOrdinaryQuotaDrain()
		}
		log.Println("Requests drained, stopping application services")
	}
}

func startHTTPServer(server *http.Server, inherited net.Listener) <-chan error {
	errCh := make(chan error, 1)
	go func() {
		var err error
		if inherited != nil {
			err = server.Serve(inherited)
		} else {
			err = server.ListenAndServe()
		}
		if err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- err
			return
		}
		close(errCh)
	}()
	return errCh
}

func waitShutdownChan(rt *graceful.Runtime) <-chan graceful.ShutdownSignal {
	ch := make(chan graceful.ShutdownSignal, 1)
	go func() {
		ch <- rt.WaitShutdown()
	}()
	return ch
}

// shutdownServer gracefully drains in-flight HTTP and gateway WebSocket sessions.
//
//   - ModeBlueGreenDrain (new green worker is already READY on the shared socket):
//     stops background queue/cron consumers immediately, closes this worker's
//     listener FD so all new connections route to the green worker, and waits up to
//     GracefulReloadTimeoutSeconds (default 600s) for active HTTP/SSE/WebSocket
//     sessions to complete. If a full service stop (PreemptCh) arrives mid-drain,
//     tightens the remaining deadline to ShutdownTimeoutSeconds.
//   - ModeServiceStop (SIGTERM/SIGINT):
//     optionally serves for ShutdownDrainSeconds with /health=503 (for external
//     load balancers), closes the listener, and waits up to ShutdownTimeoutSeconds.
func shutdownServer(server *http.Server, cfg config.ServerConfig, sig graceful.ShutdownSignal, onDrainStart func()) bool {
	drain.Begin()
	// Stop background schedulers/consumers asynchronously so slow in-flight
	// background jobs never block server.Shutdown (HTTP/2 GOAWAY, listener close)
	// or eat into the shutdown deadline; app.Cleanup joins the same sync.Once
	// before closing Redis/DB.
	if onDrainStart != nil {
		go onDrainStart()
	}

	stopTimeout := time.Duration(cfg.ShutdownTimeoutSeconds) * time.Second
	if stopTimeout <= 0 {
		stopTimeout = 5 * time.Second
	}

	if sig.Mode == graceful.ModeServiceStop {
		drainDelay := time.Duration(cfg.ShutdownDrainSeconds) * time.Second
		if drainDelay > 0 {
			log.Printf("Draining: /health reports 503, serving for %s before closing listener", drainDelay)
			timer := time.NewTimer(drainDelay)
			select {
			case <-timer.C:
			case <-sig.ForceAbortCh:
				timer.Stop()
			}
		}

		ctx, cancel := context.WithTimeout(context.Background(), stopTimeout)
		defer cancel()
		err := server.Shutdown(ctx)
		if err != nil {
			log.Printf("Server forced to shutdown: %v", err)
		}
		// Wait for tracked gateway WebSockets when graceful drain or extended timeout is configured.
		if drainDelay > 0 || cfg.ShutdownTimeoutSeconds > 5 {
			if open := drain.WaitWebSocketSessions(ctx); open > 0 {
				log.Printf("Shutdown timeout reached with %d WebSocket sessions still open", open)
				return false
			}
		}
		return err == nil
	}

	// ModeBlueGreenDrain: replacement worker is already accepting connections.
	reloadTimeout := time.Duration(cfg.GracefulReloadTimeoutSeconds) * time.Second
	if reloadTimeout <= 0 {
		reloadTimeout = 600 * time.Second
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	// Tighten deadline if a full service stop or force abort arrives during a long drain.
	doneWatch := make(chan struct{})
	defer close(doneWatch)
	go func() {
		reloadTimer := time.NewTimer(reloadTimeout)
		defer reloadTimer.Stop()
		select {
		case <-doneWatch:
			return
		case <-reloadTimer.C:
			cancel()
		case <-sig.ForceAbortCh:
			cancel()
		case <-sig.PreemptCh:
			preemptTimer := time.NewTimer(stopTimeout)
			defer preemptTimer.Stop()
			select {
			case <-doneWatch:
			case <-preemptTimer.C:
				cancel()
			case <-sig.ForceAbortCh:
				cancel()
			}
		}
	}()

	err := server.Shutdown(ctx)
	if err != nil {
		log.Printf("Retiring worker forced to close HTTP connections: %v", err)
	}
	if open := drain.WaitWebSocketSessions(ctx); open > 0 {
		log.Printf("Retiring worker drain timeout reached with %d WebSocket sessions still open", open)
		return false
	}
	return err == nil
}
