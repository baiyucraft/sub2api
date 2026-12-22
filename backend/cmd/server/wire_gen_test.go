package main

import (
	"go/ast"
	"go/parser"
	"go/token"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/handler"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/stretchr/testify/require"
)

func TestProvideServiceBuildInfo(t *testing.T) {
	in := handler.BuildInfo{
		Version:   "v-test",
		BuildType: "release",
	}
	out := provideServiceBuildInfo(in)
	require.Equal(t, in.Version, out.Version)
	require.Equal(t, in.BuildType, out.BuildType)
}

func TestProvideCleanup_WithMinimalDependencies_NoPanic(t *testing.T) {
	cfg := &config.Config{}

	oauthSvc := service.NewOAuthService(nil, nil)
	openAIOAuthSvc := service.NewOpenAIOAuthService(nil, nil)
	geminiOAuthSvc := service.NewGeminiOAuthService(nil, nil, nil, nil, cfg)
	antigravityOAuthSvc := service.NewAntigravityOAuthService(nil)

	tokenRefreshSvc := service.NewTokenRefreshService(
		nil,
		oauthSvc,
		openAIOAuthSvc,
		geminiOAuthSvc,
		antigravityOAuthSvc,
		nil,
		nil,
		cfg,
		nil,
	)
	accountExpirySvc := service.NewAccountExpiryService(nil, time.Second)
	codexVersionSyncSvc := service.NewOpenAICodexVersionSyncService(nil, nil, nil, time.Second)
	claudeCodeVersionSyncSvc := service.NewClaudeCodeVersionSyncService(nil, nil, nil, time.Second)
	proxyExpirySvc := service.NewProxyExpiryService(nil, time.Second)
	subscriptionExpirySvc := service.NewSubscriptionExpiryService(nil, time.Second)
	pricingSvc := service.NewPricingService(cfg, nil)
	emailQueueSvc := service.NewEmailQueueService(nil, 1)
	billingCacheSvc := service.NewBillingCacheService(nil, nil, nil, nil, nil, nil, cfg, nil)
	idempotencyCleanupSvc := service.NewIdempotencyCleanupService(nil, cfg)
	schedulerSnapshotSvc := service.NewSchedulerSnapshotService(nil, nil, nil, nil, cfg)
	opsSystemLogSinkSvc := service.NewOpsSystemLogSink(nil)

	cleanup := provideCleanup(
		nil, // entClient
		nil, // redis
		&service.OpsMetricsCollector{},
		&service.OpsAggregationService{},
		&service.OpsAlertEvaluatorService{},
		&service.OpsCleanupService{},
		&service.OpsScheduledReportService{},
		opsSystemLogSinkSvc,
		nil, // opsService
		nil, // opsIngressRejectAggregator
		nil, // apiKeyService
		nil, // authCacheInvalidationWorker
		schedulerSnapshotSvc,
		tokenRefreshSvc,
		accountExpirySvc,
		nil, // sub2APIRateSync
		nil, // cnProviderBalanceCheck
		codexVersionSyncSvc,
		claudeCodeVersionSyncSvc,
		proxyExpirySvc,
		subscriptionExpirySvc,
		&service.UsageCleanupService{},
		idempotencyCleanupSvc,
		service.NewGeminiCachedContentService(nil, nil, cfg),
		&service.BatchImageCleanupService{},
		nil, // batchImageWorker
		pricingSvc,
		emailQueueSvc,
		billingCacheSvc,
		&service.UsageRecordWorkerPool{},
		nil, // usageBillingLanes
		service.ProvideBalanceNotifyService(nil, nil, nil, nil, nil),
		service.NewDigestSessionStore(),
		&service.SubscriptionService{},
		oauthSvc,
		openAIOAuthSvc,
		geminiOAuthSvc,
		antigravityOAuthSvc,
		nil, // grokOAuth
		nil, // openAIGateway
		nil, // scheduledTestRunner
		nil, // backupSvc
		nil, // paymentOrderExpiry
		nil, // channelMonitorRunner
		nil, // channelMonitorV2Aggregator
		nil, // quotaFlusher
		nil, // upstreamBillingProbe
		nil, // upstreamHealthProbe
		nil, // upstreamConfidenceProbe
		nil, // upstreamCacheGuard
		nil, // ollamaCloudUsage
		nil, // opencodeGoUsage
		nil, // auditLog
		nil, // openAIAutoReset
		nil, // promptAudit
		nil, // pluginManager
		nil, // gatewayObserver
	)

	require.NotPanics(t, func() {
		cleanup()
		cleanup() // idempotent across drain + final cleanup
	})
}

// TestProductionAccountingWiring guards the production assembly emitted by Wire.
// Unit tests that assemble an individual service can supply its ledger manually.
func TestProductionAccountingWiring(t *testing.T) {
	file, err := parser.ParseFile(token.NewFileSet(), "wire_gen.go", nil, parser.SkipObjectResolution)
	require.NoError(t, err)

	var initialize *ast.FuncDecl
	for _, decl := range file.Decls {
		if fn, ok := decl.(*ast.FuncDecl); ok && fn.Name.Name == "initializeApplication" {
			initialize = fn
			break
		}
	}
	require.NotNil(t, initialize)

	type providerCall struct {
		result string
		args   []ast.Expr
	}
	calls := make(map[string][]providerCall)
	for _, stmt := range initialize.Body.List {
		assign, ok := stmt.(*ast.AssignStmt)
		if !ok || len(assign.Lhs) == 0 || len(assign.Rhs) != 1 {
			continue
		}
		result, ok := assign.Lhs[0].(*ast.Ident)
		if !ok {
			continue
		}
		call, ok := assign.Rhs[0].(*ast.CallExpr)
		if !ok {
			continue
		}
		fn, ok := call.Fun.(*ast.SelectorExpr)
		if !ok {
			continue
		}
		pkg, ok := fn.X.(*ast.Ident)
		if !ok {
			continue
		}
		name := pkg.Name + "." + fn.Sel.Name
		calls[name] = append(calls[name], providerCall{result: result.Name, args: call.Args})
	}

	exports := calls["service.ProvideUsageExportService"]
	require.Len(t, exports, 1)
	usage := calls["handler.ProvideAdminUsageHandler"]
	require.Len(t, usage, 1)
	var usageArgs []string
	for _, arg := range usage[0].args {
		if ident, ok := arg.(*ast.Ident); ok {
			usageArgs = append(usageArgs, ident.Name)
		}
	}
	require.Contains(t, usageArgs, exports[0].result)

	ledger := calls["repository.NewWalletLedgerWriter"]
	costs := calls["handler.ProvideExtraCostService"]
	require.Len(t, ledger, 1)
	require.Len(t, costs, 1)

	for _, tc := range []struct {
		provider string
		useCosts bool
	}{
		{"service.ProvideAuthService", true},
		{"service.ProvideAdminService", true},
		{"service.ProvideDailyActivityService", false},
		{"service.ProvideRedeemService", false},
		{"service.ProvidePaymentService", false},
	} {
		t.Run(tc.provider, func(t *testing.T) {
			provision := calls[tc.provider]
			require.Len(t, provision, 1)
			var inputs []string
			for _, arg := range provision[0].args {
				if ident, ok := arg.(*ast.Ident); ok {
					inputs = append(inputs, ident.Name)
				}
			}
			require.Contains(t, inputs, ledger[0].result)
			if tc.useCosts {
				require.Contains(t, inputs, costs[0].result)
			}
		})
	}
}
