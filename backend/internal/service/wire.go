package service

import (
	"context"
	"database/sql"
	"fmt"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/payment"
	"github.com/Wei-Shaw/sub2api/internal/pkg/antigravity"
	"github.com/Wei-Shaw/sub2api/internal/pkg/claude"
	"github.com/Wei-Shaw/sub2api/internal/pkg/logger"
	"github.com/Wei-Shaw/sub2api/internal/pkg/xai"
	"github.com/google/wire"
	"github.com/redis/go-redis/v9"
	"go.uber.org/zap"
)

type releaseActivationController struct {
	mu             sync.Mutex
	tasks          []releaseActivationTask
	stopping       atomic.Bool
	starting       sync.WaitGroup
	images         sync.WaitGroup
	watchStarted   bool
	registrationOK bool
	activated      bool
	activationFile string
	instanceID     string
	lockFile       *os.File
	ready          atomic.Bool
	failed         atomic.Bool
	failureReason  atomic.Value // string; fixed, non-sensitive diagnostic category
}

type releaseActivationTask struct {
	start   func() error
	checked bool
	name    string
}

var backgroundReleaseActivation = newReleaseActivationControllerFromEnv()

func newReleaseActivationControllerFromEnv() *releaseActivationController {
	return &releaseActivationController{
		activationFile: strings.TrimSpace(os.Getenv("SUB2API_BACKGROUND_ACTIVATION_FILE")),
		instanceID:     strings.TrimSpace(os.Getenv("SUB2API_INSTANCE_ID")),
	}
}

func (c *releaseActivationController) gated() bool {
	return c.activationFile != "" && c.instanceID != ""
}

func (c *releaseActivationController) permitsMaintenance() bool {
	return !c.stopping.Load() && (!c.gated() || (c.ready.Load() && !c.failed.Load()))
}

// Fence new starts before stopping any background provider. Admission and
// WaitGroup.Add share the fence mutex, but the callback may block or re-enter.
func (c *releaseActivationController) runStart(start func() error) error {
	c.mu.Lock()
	if c.stopping.Load() {
		c.mu.Unlock()
		return nil
	}
	c.starting.Add(1)
	c.mu.Unlock()
	defer c.starting.Done()
	return runReleaseActivationTask(start)
}

func (c *releaseActivationController) stopAdmission() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.stopping.Store(true)
	c.ready.Store(false)
}

// StopReleaseActivation is permanent and is called only for process shutdown.
// The reversible slot drain must not close background activation.
func StopReleaseActivation() {
	backgroundReleaseActivation.stopAdmission()
}

// WaitForReleaseStarts joins callbacks admitted before the shutdown fence.
func WaitForReleaseStarts(ctx context.Context) error {
	return waitReleaseTasks(ctx, &backgroundReleaseActivation.starting)
}

func waitReleaseTasks(ctx context.Context, tasks *sync.WaitGroup) error {
	done := make(chan struct{})
	go func() { tasks.Wait(); close(done) }()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-done:
		return nil
	}
}

// ReleaseStopping applies only to final process shutdown, never to a slot drain.
func ReleaseStopping() bool {
	return backgroundReleaseActivation.stopping.Load()
}

// BeginAsyncImageRequest bridges the detached execution gap between HTTP 202
// and the gateway's usage submission. The request ticket also survives crashes.
func BeginAsyncImageRequest() func() {
	return backgroundReleaseActivation.beginImageRequest()
}

func (c *releaseActivationController) beginImageRequest() func() {
	c.mu.Lock()
	if c.stopping.Load() {
		c.mu.Unlock()
		return nil
	}
	c.images.Add(1)
	c.mu.Unlock()
	finish := BeginReleaseRequest()
	if finish == nil {
		c.images.Done()
		return nil
	}
	pendingUsageTasks.Add(1)
	return sync.OnceFunc(func() {
		finish()
		pendingUsageTasks.Add(-1)
		c.images.Done()
	})
}

func WaitForAsyncImageRequests(ctx context.Context) error {
	return waitReleaseTasks(ctx, &backgroundReleaseActivation.images)
}

func (c *releaseActivationController) register(start func() error) {
	c.registerTask(start, true)
}

func (c *releaseActivationController) registerAsync(start func() error) {
	c.registerTask(start, false)
}

func (c *releaseActivationController) startBeforeActivation(start func() error) {
	if err := c.runStart(start); err != nil {
		c.markFailure("pre_activation_failed")
		logger.LegacyPrintf("service.release_activation", "Pre-activation background startup failed: %v", err)
	}
}

func (c *releaseActivationController) registerTask(start func() error, checked bool) {
	c.registerTaskNamed("background", start, checked)
}

func (c *releaseActivationController) registerTaskNamed(name string, start func() error, checked bool) {
	if !c.gated() {
		if err := c.runStart(start); err != nil {
			c.markFailure(name + "_failed")
			logger.LegacyPrintf("service.release_activation", "Background activation failed: %v", err)
		}
		return
	}
	if name == "" {
		name = "background"
	}
	c.mu.Lock()
	if !c.stopping.Load() {
		c.tasks = append(c.tasks, releaseActivationTask{start: start, checked: checked, name: name})
	}
	c.mu.Unlock()
}

func (c *releaseActivationController) markFailure(reason string) {
	if reason == "" {
		reason = "background_failed"
	}
	c.failureReason.Store(reason)
	c.failed.Store(true)
}

func (c *releaseActivationController) closeRegistration() {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.stopping.Load() {
		return
	}
	if !c.gated() {
		c.ready.Store(!c.failed.Load())
		return
	}
	c.registrationOK = true
	if c.watchStarted {
		return
	}
	c.watchStarted = true
	go c.watch()
}

func (c *releaseActivationController) watch() {
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		if c.failed.Load() || c.stopping.Load() {
			return
		}
		if c.ownsMarker() {
			c.mu.Lock()
			if !c.registrationOK {
				c.mu.Unlock()
				<-ticker.C
				continue
			}
			if c.activated || c.stopping.Load() {
				c.mu.Unlock()
				return
			}
			lock, err := acquireReleaseLock(c.activationFile + ".lock")
			if err != nil {
				c.mu.Unlock()
				c.markFailure("activation_lock_failed")
				return
			}
			if lock == nil || !c.ownsMarker() {
				if lock != nil {
					_ = lock.Close()
				}
				c.mu.Unlock()
				<-ticker.C
				continue
			}
			c.lockFile = lock
			c.activated = true
			tasks := append([]releaseActivationTask{}, c.tasks...)
			c.mu.Unlock()
			for _, task := range tasks {
				if !task.checked {
					continue
				}
				if err := c.runStart(task.start); err != nil {
					c.markFailure(task.name + "_failed")
					logger.LegacyPrintf("service.release_activation", "Background activation failed for instance %s: %v", c.instanceID, err)
					return
				}
			}
			for _, task := range tasks {
				if task.checked {
					continue
				}
				go func(start func() error) {
					if err := c.runStart(start); err != nil {
						c.markFailure("background_failed")
						logger.LegacyPrintf("service.release_activation", "Background activation failed for instance %s: %v", c.instanceID, err)
					}
				}(task.start)
			}
			c.mu.Lock()
			c.ready.Store(!c.failed.Load() && !c.stopping.Load())
			c.mu.Unlock()
			return
		}
		<-ticker.C
	}
}

func (c *releaseActivationController) ownsMarker() bool {
	value, err := os.ReadFile(c.activationFile)
	return err == nil && strings.TrimSpace(string(value)) == c.instanceID
}

func ReleaseBackgroundActivationFailed() bool {
	return backgroundReleaseActivation.failed.Load()
}

func runReleaseActivationTask(start func() error) (err error) {
	defer func() {
		if recovered := recover(); recovered != nil {
			err = fmt.Errorf("panic during background activation: %v", recovered)
		}
	}()
	return start()
}

// startReleaseActivatedTask keeps non-request background jobs dormant while a
// blue/green candidate is being warmed beside the active production process.
func startReleaseActivatedTask(start func()) {
	backgroundReleaseActivation.registerAsync(func() error {
		start()
		return nil
	})
}

// startReleaseActivatedCheckedTask is used by process-wide jobs whose startup
// performs an observable initialization step. A failed acknowledgement keeps
// the release readiness header false so the route cannot be committed.
func startReleaseActivatedCheckedTask(start func() error) {
	backgroundReleaseActivation.registerTaskNamed("checked", start, true)
}

func startReleaseActivatedCheckedTaskNamed(name string, start func() error) {
	backgroundReleaseActivation.registerTaskNamed(name, start, true)
}

// startReleasePreactivatedCheckedTask is reserved for multi-instance-safe
// infrastructure that must establish release consistency before public
// traffic can move to a gated candidate. It does not make the remaining
// background task set ready for activation.
func startReleasePreactivatedCheckedTask(start func() error) {
	backgroundReleaseActivation.startBeforeActivation(start)
}

// CloseReleaseActivationRegistration starts the single activation watcher only
// after Wire has constructed every process-wide background service.
func CloseReleaseActivationRegistration() {
	backgroundReleaseActivation.closeRegistration()
}

// ReleaseBackgroundActivationReady is exposed on health responses so the
// release runner can prove that every registered background service was
// started before declaring the new Compose-managed instance active.
func ReleaseBackgroundActivationReady() bool {
	return backgroundReleaseActivation.ready.Load() && !backgroundReleaseActivation.failed.Load()
}

// ReleaseBackgroundActivationFailureReason returns a fixed diagnostic category
// suitable for a health response. It never exposes the underlying error text.
func ReleaseBackgroundActivationFailureReason() string {
	if value := backgroundReleaseActivation.failureReason.Load(); value != nil {
		if reason, ok := value.(string); ok && reason != "" {
			return reason
		}
	}
	return "unknown"
}

func ProvideGrokOAuthService(proxyRepo ProxyRepository, oauthClient GrokOAuthClient, cfg *config.Config, redisClient *redis.Client) *GrokOAuthService {
	svc := NewGrokOAuthService(proxyRepo, oauthClient, cfg)
	// wire.go is depguard-exempt for redis; construct the Redis session store here.
	if redisClient != nil {
		svc = svc.WithSessionStore(xai.NewRedisSessionStore(redisClient))
	}
	return svc
}

// BuildInfo contains build information
type BuildInfo struct {
	Version   string
	BuildType string
}

// ProvidePricingService creates and initializes PricingService
func ProvidePricingService(cfg *config.Config, remoteClient PricingRemoteClient) (*PricingService, error) {
	svc := NewPricingService(cfg, remoteClient)
	if err := svc.Initialize(); err != nil {
		// Pricing service initialization failure should not block startup, use fallback prices
		println("[Service] Warning: Pricing service initialization failed:", err.Error())
	}
	return svc, nil
}

// ProvideUpdateService creates UpdateService with BuildInfo
func ProvideUpdateService(cache UpdateCache, githubClient GitHubReleaseClient, buildInfo BuildInfo) *UpdateService {
	return NewUpdateService(cache, githubClient, buildInfo.Version, buildInfo.BuildType)
}

// ProvideEmailQueueService creates EmailQueueService with default worker count
func ProvideEmailQueueService(emailService *EmailService) *EmailQueueService {
	return NewEmailQueueService(emailService, 3)
}

// ProvideAuthService wires the optional captcha providers into AuthService while
// keeping NewAuthService's public constructor compatible with existing tests.
func ProvideAuthService(
	entClient *dbent.Client,
	userRepo UserRepository,
	redeemRepo RedeemCodeRepository,
	refreshTokenCache RefreshTokenCache,
	cfg *config.Config,
	settingService *SettingService,
	emailService *EmailService,
	turnstileService *TurnstileService,
	tencentCaptchaService *TencentCaptchaService,
	aliyunCaptchaService *AliyunCaptchaService,
	emailQueueService *EmailQueueService,
	promoService *PromoService,
	defaultSubAssigner DefaultSubscriptionAssigner,
	affiliateService *AffiliateService,
	userPlatformQuotaRepo UserPlatformQuotaRepository,
	authCacheInvalidator APIKeyAuthCacheInvalidator,
	mcpOAuthService *MCPOAuthService,
	ledgerWriter FinancialLedgerWriter,
	extraCostService *ExtraCostService,
) *AuthService {
	svc := NewAuthService(
		entClient,
		userRepo,
		redeemRepo,
		refreshTokenCache,
		cfg,
		settingService,
		emailService,
		turnstileService,
		emailQueueService,
		promoService,
		defaultSubAssigner,
		affiliateService,
		userPlatformQuotaRepo,
	)
	svc.SetTencentCaptchaService(tencentCaptchaService)
	svc.SetAliyunCaptchaService(aliyunCaptchaService)
	svc.SetSignupAccounting(ledgerWriter, extraCostService)
	svc.SetAuthCacheInvalidator(authCacheInvalidator)
	if mcpOAuthService != nil {
		svc.SetMCPGrantRevoker(mcpOAuthService)
	}
	return svc
}

// ProvideOAuthRefreshAPI creates OAuthRefreshAPI with the default lock TTL.
func ProvideOAuthRefreshAPI(accountRepo AccountRepository, tokenCache GeminiTokenCache) *OAuthRefreshAPI {
	return NewOAuthRefreshAPI(accountRepo, tokenCache)
}

func ProvideBatchImageModelPricingResolver(resolver *ModelPricingResolver) *BatchImageModelPricingResolver {
	return &BatchImageModelPricingResolver{Resolver: resolver}
}

func ProvideBatchImageCleanupService(repo BatchImageRepository, accountRepo AccountRepository, cfg *config.Config) *BatchImageCleanupService {
	svc := NewBatchImageCleanupService(repo, accountRepo, cfg)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideOpenAIOAuthService creates OpenAIOAuthService with privacy/account enrichment support.
func ProvideOpenAIOAuthService(
	proxyRepo ProxyRepository,
	oauthClient OpenAIOAuthClient,
	privacyClientFactory PrivacyClientFactory,
) *OpenAIOAuthService {
	svc := NewOpenAIOAuthService(proxyRepo, oauthClient)
	svc.SetPrivacyClientFactory(privacyClientFactory)
	return svc
}

// ProvideTokenRefreshService creates and starts TokenRefreshService
func ProvideTokenRefreshService(
	accountRepo AccountRepository,
	oauthService *OAuthService,
	openaiOAuthService *OpenAIOAuthService,
	geminiOAuthService *GeminiOAuthService,
	antigravityOAuthService *AntigravityOAuthService,
	grokOAuthService *GrokOAuthService,
	cacheInvalidator TokenCacheInvalidator,
	schedulerCache SchedulerCache,
	cfg *config.Config,
	tempUnschedCache TempUnschedCache,
	privacyClientFactory PrivacyClientFactory,
	proxyRepo ProxyRepository,
	refreshAPI *OAuthRefreshAPI,
	runtimeBlocker AccountRuntimeBlocker,
) *TokenRefreshService {
	svc := NewTokenRefreshService(accountRepo, oauthService, openaiOAuthService, geminiOAuthService, antigravityOAuthService, cacheInvalidator, schedulerCache, cfg, tempUnschedCache, grokOAuthService)
	// 注入 OpenAI privacy opt-out 依赖
	svc.SetPrivacyDeps(privacyClientFactory, proxyRepo)
	// 注入统一 OAuth 刷新 API（消除 TokenRefreshService 与 TokenProvider 之间的竞争条件）
	svc.SetRefreshAPI(refreshAPI)
	// 调用侧显式注入后台刷新策略，避免策略漂移
	svc.SetRefreshPolicy(DefaultBackgroundRefreshPolicy())
	svc.SetAccountRuntimeBlocker(runtimeBlocker)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideClaudeTokenProvider creates ClaudeTokenProvider with OAuthRefreshAPI injection
func ProvideClaudeTokenProvider(
	accountRepo AccountRepository,
	tokenCache GeminiTokenCache,
	oauthService *OAuthService,
	refreshAPI *OAuthRefreshAPI,
) *ClaudeTokenProvider {
	p := NewClaudeTokenProvider(accountRepo, tokenCache, oauthService)
	executor := NewClaudeTokenRefresher(oauthService)
	p.SetRefreshAPI(refreshAPI, executor)
	p.SetRefreshPolicy(ClaudeProviderRefreshPolicy())
	return p
}

// ProvideOpenAITokenProvider creates OpenAITokenProvider with OAuthRefreshAPI injection
func ProvideOpenAITokenProvider(
	accountRepo AccountRepository,
	tokenCache GeminiTokenCache,
	openaiOAuthService *OpenAIOAuthService,
	refreshAPI *OAuthRefreshAPI,
) *OpenAITokenProvider {
	p := NewOpenAITokenProvider(accountRepo, tokenCache, openaiOAuthService)
	executor := NewOpenAITokenRefresher(openaiOAuthService, accountRepo)
	p.SetRefreshAPI(refreshAPI, executor)
	p.SetRefreshPolicy(OpenAIProviderRefreshPolicy())
	return p
}

// ProvideOpenAIQuotaService wires the OpenAI quota query/reset service.
// It depends on the OpenAI token provider for refreshed access tokens and the
// privacy client factory for the impersonated upstream HTTP client.
func ProvideOpenAIQuotaService(
	accountRepo AccountRepository,
	proxyRepo ProxyRepository,
	tokenProvider *OpenAITokenProvider,
	privacyClientFactory PrivacyClientFactory,
	referralClient OpenAIReferralClient,
	openAIGatewayService *OpenAIGatewayService,
) *OpenAIQuotaService {
	service := NewOpenAIQuotaService(accountRepo, proxyRepo, tokenProvider, privacyClientFactory, referralClient)
	service.agentIdentityWS = openAIGatewayService
	return service
}

// ProvideOpenAIQuotaAutoResetService 启动账号级自动用卡队列与补偿扫描。
func ProvideOpenAIQuotaAutoResetService(
	accountRepo AccountRepository,
	quotaService *OpenAIQuotaService,
	rateLimitService *RateLimitService,
	idempotency *IdempotencyCoordinator,
	audit *AuditLogService,
	settingService *SettingService,
	leaderLock LeaderLockCache,
) *OpenAIQuotaAutoResetService {
	service := NewOpenAIQuotaAutoResetService(
		accountRepo,
		quotaService,
		rateLimitService,
		idempotency,
		audit,
		settingService,
		leaderLock,
	)
	startReleaseActivatedTask(service.Start)
	return service
}

func ProvideAccountUsageService(
	accountRepo AccountRepository,
	usageLogRepo UsageLogRepository,
	usageFetcher ClaudeUsageFetcher,
	geminiQuotaService *GeminiQuotaService,
	antigravityQuotaFetcher *AntigravityQuotaFetcher,
	grokQuotaFetcher *GrokQuotaFetcher,
	grokQuotaService *GrokQuotaService,
	openAIQuotaService *OpenAIQuotaService,
	cache *UsageCache,
	identityCache IdentityCache,
	tlsFPProfileService *TLSFingerprintProfileService,
	openAIGatewayService *OpenAIGatewayService,
	opsService *OpsService,
) *AccountUsageService {
	service := NewAccountUsageService(
		accountRepo,
		usageLogRepo,
		usageFetcher,
		geminiQuotaService,
		antigravityQuotaFetcher,
		grokQuotaFetcher,
		grokQuotaService,
		openAIQuotaService,
		cache,
		identityCache,
		tlsFPProfileService,
	)
	service.agentIdentityWS = openAIGatewayService
	if opsService != nil {
		service.opsMonitoring = opsService
	}
	return service
}

func ProvideAccountTestService(
	accountRepo AccountRepository,
	geminiTokenProvider *GeminiTokenProvider,
	claudeTokenProvider *ClaudeTokenProvider,
	grokTokenProvider *GrokTokenProvider,
	antigravityGatewayService *AntigravityGatewayService,
	httpUpstream HTTPUpstream,
	cfg *config.Config,
	tlsFPProfileService *TLSFingerprintProfileService,
	openAIGatewayService *OpenAIGatewayService,
	settingService *SettingService,
	pluginManager *PluginManager,
) *AccountTestService {
	service := NewAccountTestService(
		accountRepo,
		geminiTokenProvider,
		claudeTokenProvider,
		grokTokenProvider,
		antigravityGatewayService,
		httpUpstream,
		cfg,
		tlsFPProfileService,
	)
	service.agentIdentityWS = openAIGatewayService
	service.SetOpenAIGatewayService(openAIGatewayService)
	service.SetSettingService(settingService)
	if settingService != nil {
		settingService.SetOpenAIOAuthModelSyncScheduler(service)
	}
	service.SetPluginManager(pluginManager)
	return service
}

func ProvideUpstreamConfigService(
	repo UpstreamConfigRepository,
	authSessionRepo UpstreamAuthSessionRepository,
	secretEncryptor SecretEncryptor,
	proxyRepo ProxyRepository,
	accountRepo AccountRepository,
	accountTestService *AccountTestService,
	settingService *SettingService,
	balanceNotifyService *BalanceNotifyService,
) *UpstreamConfigService {
	service := NewUpstreamConfigService(repo, proxyRepo, accountRepo)
	service.kedayaSecretEncryptor = secretEncryptor
	service.SetUpstreamBalanceNotifier(balanceNotifyService)
	var locker upstreamAuthSessionLock
	if candidate, ok := repo.(upstreamAuthSessionLock); ok {
		locker = candidate
	}
	service.SetUpstreamAuthSessionManager(NewUpstreamAuthSessionManager(authSessionRepo, locker, secretEncryptor))
	service.SetHealthProbeDependencies(accountTestService, settingService)
	service.SetAccountTestService(accountTestService)
	SetGlobalUpstreamHealthEvidenceRecorder(service)
	SetGlobalUpstreamHealthManualRecoveryHandler(service)
	return service
}

func ProvideUpstreamHealthProbeRunner(service *UpstreamConfigService) *UpstreamHealthProbeRunner {
	runner := NewUpstreamHealthProbeRunner(
		service,
		defaultUpstreamHealthProbeInterval,
		defaultUpstreamHealthProbeBudget,
		defaultUpstreamHealthProbeConcurrency,
	)
	startReleaseActivatedTask(func() { runner.Start(context.Background()) })
	return runner
}

func ProvideUpstreamConfidenceProbeRunner(service *UpstreamConfigService) *UpstreamConfidenceProbeRunner {
	runner := &UpstreamConfidenceProbeRunner{provider: service, interval: upstreamConfidenceProbeTick}
	startReleaseActivatedTask(func() { runner.Start(context.Background()) })
	return runner
}

func ProvideGrokQuotaService(
	accountRepo AccountRepository,
	proxyRepo ProxyRepository,
	tokenProvider *GrokTokenProvider,
	httpUpstream HTTPUpstream,
	cfg *config.Config,
	usageLogRepo UsageLogRepository,
	settingService *SettingService,
) *GrokQuotaService {
	service := NewGrokQuotaService(accountRepo, proxyRepo, tokenProvider, httpUpstream, cfg, usageLogRepo)
	service.SetSettingService(settingService)
	return service
}

// ProvideCNProviderQuotaService 构造国产供应商 Coding Plan 额度探测服务。
func ProvideCNProviderQuotaService(
	accountRepo AccountRepository,
	proxyRepo ProxyRepository,
	httpUpstream HTTPUpstream,
	cfg *config.Config,
) *CNProviderQuotaService {
	return NewCNProviderQuotaService(accountRepo, proxyRepo, httpUpstream, cfg)
}

// ProvideCNProviderBalanceService 构造国产供应商余额探测服务。
func ProvideCNProviderBalanceService(
	accountRepo AccountRepository,
	proxyRepo ProxyRepository,
	httpUpstream HTTPUpstream,
	cfg *config.Config,
) *CNProviderBalanceService {
	return NewCNProviderBalanceService(accountRepo, proxyRepo, httpUpstream, cfg)
}

// ProvideCNProviderBalanceCheckService 构造并启动周期余额/额度检测任务。
// payg 账号探余额（低余额停调）；coding plan 账号探 5h/weekly 滚动窗口
// （落 extra 快照供调度阈值评估自动停调）。
// 间隔取自 gateway.cn_providers.balance_check_interval_minutes；<=0 或关闭时不启动。
func ProvideCNProviderBalanceCheckService(
	accountRepo AccountRepository,
	balanceService *CNProviderBalanceService,
	quotaService *CNProviderQuotaService,
	cfg *config.Config,
) *CNProviderBalanceCheckService {
	minutes := 10
	if cfg != nil && cfg.Gateway.CNProviders.BalanceCheckIntervalMinutes > 0 {
		minutes = cfg.Gateway.CNProviders.BalanceCheckIntervalMinutes
	}
	svc := NewCNProviderBalanceCheckService(accountRepo, balanceService, quotaService, cfg, time.Duration(minutes)*time.Minute)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideGeminiTokenProvider creates GeminiTokenProvider with OAuthRefreshAPI injection
func ProvideGeminiTokenProvider(
	accountRepo AccountRepository,
	tokenCache GeminiTokenCache,
	geminiOAuthService *GeminiOAuthService,
	refreshAPI *OAuthRefreshAPI,
) *GeminiTokenProvider {
	p := NewGeminiTokenProvider(accountRepo, tokenCache, geminiOAuthService)
	executor := NewGeminiTokenRefresher(geminiOAuthService)
	p.SetRefreshAPI(refreshAPI, executor)
	p.SetRefreshPolicy(GeminiProviderRefreshPolicy())
	return p
}

// ProvideAntigravityTokenProvider creates AntigravityTokenProvider with OAuthRefreshAPI injection
func ProvideAntigravityTokenProvider(
	accountRepo AccountRepository,
	tokenCache GeminiTokenCache,
	antigravityOAuthService *AntigravityOAuthService,
	refreshAPI *OAuthRefreshAPI,
	tempUnschedCache TempUnschedCache,
) *AntigravityTokenProvider {
	p := NewAntigravityTokenProvider(accountRepo, tokenCache, antigravityOAuthService)
	executor := NewAntigravityTokenRefresher(antigravityOAuthService)
	p.SetRefreshAPI(refreshAPI, executor)
	p.SetRefreshPolicy(AntigravityProviderRefreshPolicy())
	p.SetTempUnschedCache(tempUnschedCache)
	return p
}

// ProvideGrokTokenProvider creates GrokTokenProvider with OAuthRefreshAPI injection.
func ProvideGrokTokenProvider(
	accountRepo AccountRepository,
	tokenCache GeminiTokenCache,
	grokOAuthService *GrokOAuthService,
	refreshAPI *OAuthRefreshAPI,
	tempUnschedCache TempUnschedCache,
) *GrokTokenProvider {
	p := NewGrokTokenProvider(accountRepo, tokenCache)
	executor := NewGrokTokenRefresher(grokOAuthService)
	p.SetRefreshAPI(refreshAPI, executor)
	p.SetRefreshPolicy(GrokProviderRefreshPolicy())
	p.SetTempUnschedCache(tempUnschedCache)
	return p
}

// ProvideDashboardAggregationService 创建并启动仪表盘聚合服务
func ProvideDashboardAggregationService(repo DashboardAggregationRepository, timingWheel *TimingWheelService, lockCache LeaderLockCache, db *sql.DB, cfg *config.Config, settingRepo SettingRepository) *DashboardAggregationService {
	svc := NewDashboardAggregationService(repo, timingWheel, cfg)
	svc.settingRepo = settingRepo
	svc.SetLeaderLock(lockCache, db)
	startReleaseActivatedTask(svc.Start)
	startReleaseActivatedTask(func() { NewRateDiscountService(db).start(timingWheel, repo) })
	return svc
}

// ProvideUsageCleanupService 创建并启动使用记录清理任务服务
func ProvideUsageCleanupService(repo UsageCleanupRepository, timingWheel *TimingWheelService, dashboardAgg *DashboardAggregationService, cfg *config.Config) *UsageCleanupService {
	svc := NewUsageCleanupService(repo, timingWheel, dashboardAgg, cfg)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideAccountExpiryService creates and starts AccountExpiryService.
func ProvideAccountExpiryService(accountRepo AccountRepository) *AccountExpiryService {
	svc := NewAccountExpiryService(accountRepo, time.Minute)
	startReleaseActivatedTask(svc.Start)
	return svc
}

func ProvideSub2APIUpstreamRateSyncService(accountRepo AccountRepository, upstreamConfigRepo UpstreamConfigRepository, proxyRepo ProxyRepository, upstreamConfigSvc *UpstreamConfigService, cfg *config.Config) *Sub2APIUpstreamRateSyncService {
	interval := 10 * time.Minute
	if cfg != nil && cfg.UpstreamSync.IntervalSeconds > 0 {
		// Keep the polling cadence within upstream verification rate limits.
		interval = time.Duration(max(60, min(cfg.UpstreamSync.IntervalSeconds, 86400))) * time.Second
	}
	svc := NewSub2APIUpstreamRateSyncService(accountRepo, proxyRepo, interval)
	svc.SetUpstreamConfigRepository(upstreamConfigRepo)
	svc.SetUpstreamConfigService(upstreamConfigSvc)
	if cfg != nil {
		svc.SetAutoSyncEnabled(cfg.UpstreamSync.AutoEnabled)
	}
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideOpenAICodexVersionSyncService creates and starts OpenAICodexVersionSyncService.
// 出站 Codex 身份的版本号靠它跟随官方发布，无需为了跟版本而发新版本；面板可关闭。
func ProvideOpenAICodexVersionSyncService(
	settingRepo SettingRepository,
	settingService *SettingService,
	githubClient GitHubReleaseClient,
) *OpenAICodexVersionSyncService {
	svc := NewOpenAICodexVersionSyncService(settingRepo, settingService, githubClient, openAICodexVersionSyncInterval)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideClaudeCodeVersionSyncService creates and starts ClaudeCodeVersionSyncService.
// 出站 Claude Code 身份的版本号靠它跟随官方发布，无需为了跟版本而发新版本；面板可关闭。
func ProvideClaudeCodeVersionSyncService(
	settingRepo SettingRepository,
	settingService *SettingService,
	githubClient GitHubReleaseClient,
) *ClaudeCodeVersionSyncService {
	svc := NewClaudeCodeVersionSyncService(settingRepo, settingService, githubClient, claudeCodeVersionSyncInterval)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideProxyExpiryService creates and starts ProxyExpiryService.
func ProvideProxyExpiryService(proxyRepo ProxyRepository) *ProxyExpiryService {
	svc := NewProxyExpiryService(proxyRepo, time.Minute)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideSubscriptionExpiryService creates and starts SubscriptionExpiryService.
func ProvideSubscriptionExpiryService(userSubRepo UserSubscriptionRepository, settingRepo SettingRepository, notificationEmailService *NotificationEmailService, lockCache LeaderLockCache, db *sql.DB) *SubscriptionExpiryService {
	svc := NewSubscriptionExpiryService(userSubRepo, time.Minute)
	svc.SetSettingRepository(settingRepo)
	svc.SetNotificationEmailService(notificationEmailService)
	svc.SetLeaderLock(lockCache, db)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideTimingWheelService creates and starts TimingWheelService
func ProvideTimingWheelService() (*TimingWheelService, error) {
	svc, err := NewTimingWheelService()
	if err != nil {
		return nil, err
	}
	svc.Start()
	return svc, nil
}

// ProvideDeferredService creates and starts DeferredService
func ProvideDeferredService(accountRepo AccountRepository, timingWheel *TimingWheelService) *DeferredService {
	svc := NewDeferredService(accountRepo, timingWheel, 10*time.Second)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// SkipStartupSlotCleanupEnv is set automatically by the graceful supervisor when
// spawning a replacement worker while the retiring worker still serves live requests.
const SkipStartupSlotCleanupEnv = "SUB2API_SKIP_STARTUP_SLOT_CLEANUP"

// ProvideConcurrencyService creates ConcurrencyService and starts slot cleanup worker.
func ProvideConcurrencyService(cache ConcurrencyCache, accountRepo AccountRepository, cfg *config.Config) *ConcurrencyService {
	svc := NewConcurrencyService(cache)
	skipCleanup := (cfg != nil && cfg.Gateway.Scheduling.SkipStartupSlotCleanup) ||
		os.Getenv(SkipStartupSlotCleanupEnv) == "1" ||
		strings.TrimSpace(os.Getenv("SUB2API_BACKGROUND_ACTIVATION_FILE")) != ""
	if cfg != nil {
		svc.SetAccountLoadBatchCacheTTL(time.Duration(cfg.Gateway.Scheduling.LoadBatchCacheTTLMS) * time.Millisecond)
	}
	startReleaseActivatedTask(func() {
		// During blue/green overlap another healthy process still owns live
		// slots. Never perform process-prefix cleanup in that mode; TTL cleanup
		// remains safe and starts below. A normal single-process boot retains the
		// legacy stale-process cleanup.
		if !skipCleanup {
			if err := svc.CleanupStaleProcessSlots(context.Background()); err != nil {
				logger.LegacyPrintf("service.concurrency", "Warning: startup cleanup stale process slots failed: %v", err)
			}
		}
		if cfg != nil {
			svc.StartSlotCleanupWorker(accountRepo, cfg.Gateway.Scheduling.SlotCleanupInterval)
		}
	})
	return svc
}

// ProvideUserMessageQueueService 创建用户消息串行队列服务并启动清理 worker
func ProvideUserMessageQueueService(cache UserMsgQueueCache, rpmCache RPMCache, cfg *config.Config) *UserMessageQueueService {
	svc := NewUserMessageQueueService(cache, rpmCache, &cfg.Gateway.UserMessageQueue)
	if cfg.Gateway.UserMessageQueue.CleanupIntervalSeconds > 0 {
		startReleaseActivatedTask(func() {
			svc.StartCleanupWorker(time.Duration(cfg.Gateway.UserMessageQueue.CleanupIntervalSeconds) * time.Second)
		})
	}
	return svc
}

// ProvideSchedulerSnapshotService creates and starts SchedulerSnapshotService.
func ProvideSchedulerSnapshotService(
	cache SchedulerCache,
	outboxRepo SchedulerOutboxRepository,
	accountRepo AccountRepository,
	groupRepo GroupRepository,
	cfg *config.Config,
	policyService *GroupTTFTGuardPolicyService,
) *SchedulerSnapshotService {
	svc := NewSchedulerSnapshotService(cache, outboxRepo, accountRepo, groupRepo, cfg)
	svc.groupTTFTGuardPolicies = policyService
	// Scheduler snapshots use Redis fencing and distributed cleanup locks, so
	// they can safely overlap with the active slot. Starting this service while
	// the candidate is still gated lets migration outbox events reach Redis
	// before switch.sh performs its runtime consistency assertion.
	startReleasePreactivatedCheckedTask(func() error {
		svc.Start()
		ctx, cancel := context.WithTimeout(context.Background(), 150*time.Second)
		defer cancel()
		return svc.WaitInitialReady(ctx)
	})
	return svc
}

// ProvideOpenAIGatewayService attaches the fork-owned group TTFT guard policy
// boundary without changing the upstream constructor signature.
func ProvideOpenAIGatewayService(
	accountRepo AccountRepository,
	proxyRepo ProxyRepository,
	proxyIPGroupRepo ProxyIPGroupRepository,
	usageLogRepo UsageLogRepository,
	usageBillingRepo UsageBillingRepository,
	userRepo UserRepository,
	userSubRepo UserSubscriptionRepository,
	userGroupRateRepo UserGroupRateRepository,
	cache GatewayCache,
	cfg *config.Config,
	schedulerSnapshot *SchedulerSnapshotService,
	concurrencyService *ConcurrencyService,
	billingService *BillingService,
	rateLimitService *RateLimitService,
	billingCacheService *BillingCacheService,
	httpUpstream HTTPUpstream,
	deferredService *DeferredService,
	openAITokenProvider *OpenAITokenProvider,
	grokTokenProvider *GrokTokenProvider,
	resolver *ModelPricingResolver,
	channelService *ChannelService,
	balanceNotifyService *BalanceNotifyService,
	settingService *SettingService,
	userPlatformQuotaRepo UserPlatformQuotaRepository,
	policyService *GroupTTFTGuardPolicyService,
	protectionPolicies *GroupSchedulingProtectionPolicyService,
) *OpenAIGatewayService {
	gateway := NewOpenAIGatewayService(
		accountRepo,
		usageLogRepo,
		usageBillingRepo,
		userRepo,
		userSubRepo,
		userGroupRateRepo,
		cache,
		cfg,
		schedulerSnapshot,
		concurrencyService,
		billingService,
		rateLimitService,
		billingCacheService,
		httpUpstream,
		deferredService,
		openAITokenProvider,
		grokTokenProvider,
		resolver,
		channelService,
		balanceNotifyService,
		settingService,
		userPlatformQuotaRepo,
	)
	gateway.SetOpenAIProxyGroupRepositories(proxyIPGroupRepo, proxyRepo)
	gateway.SetGroupTTFTGuardPolicyResolver(policyService)
	gateway.SetGroupSchedulingProtectionPolicyResolver(protectionPolicies)
	policyService.SetRuntimeInvalidator(gateway.InvalidateGroupTTFTGuardRuntime)
	policyService.SetGlobalRuntimeInvalidator(gateway.InvalidateInheritedOpenAITTFTGuardRuntime)
	return gateway
}

// ProvideRateLimitService creates RateLimitService with optional dependencies.
func ProvideRateLimitService(
	accountRepo AccountRepository,
	usageRepo UsageLogRepository,
	cfg *config.Config,
	geminiQuotaService *GeminiQuotaService,
	tempUnschedCache TempUnschedCache,
	timeoutCounterCache TimeoutCounterCache,
	openAI403CounterCache OpenAI403CounterCache,
	settingService *SettingService,
	tokenCacheInvalidator TokenCacheInvalidator,
	ollamaCloudUsage *OllamaCloudUsageService,
) *RateLimitService {
	svc := NewRateLimitService(accountRepo, usageRepo, cfg, geminiQuotaService, tempUnschedCache)
	if healthCache, ok := tempUnschedCache.(OpenAIAPIKeyHealthCache); ok {
		svc.SetOpenAIAPIKeyHealthCache(healthCache)
	}
	svc.SetTimeoutCounterCache(timeoutCounterCache)
	svc.SetOpenAI403CounterCache(openAI403CounterCache)
	svc.SetSettingService(settingService)
	svc.SetTokenCacheInvalidator(tokenCacheInvalidator)
	svc.SetOllamaCloudUsageProbeScheduler(ollamaCloudUsage)
	return svc
}

// ProvideOpsMetricsCollector creates and starts OpsMetricsCollector.
func ProvideOpsMetricsCollector(
	opsRepo OpsRepository,
	settingRepo SettingRepository,
	accountRepo AccountRepository,
	concurrencyService *ConcurrencyService,
	db *sql.DB,
	redisClient *redis.Client,
	cfg *config.Config,
) *OpsMetricsCollector {
	collector := NewOpsMetricsCollector(opsRepo, settingRepo, accountRepo, concurrencyService, db, redisClient, cfg)
	startReleaseActivatedTask(collector.Start)
	return collector
}

// ProvideOpsAggregationService creates and starts OpsAggregationService (hourly/daily pre-aggregation).
func ProvideOpsAggregationService(
	opsRepo OpsRepository,
	settingRepo SettingRepository,
	db *sql.DB,
	redisClient *redis.Client,
	cfg *config.Config,
) *OpsAggregationService {
	svc := NewOpsAggregationService(opsRepo, settingRepo, db, redisClient, cfg)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideOpsAlertEvaluatorService creates and starts OpsAlertEvaluatorService.
func ProvideOpsAlertEvaluatorService(
	opsService *OpsService,
	opsRepo OpsRepository,
	emailService *EmailService,
	redisClient *redis.Client,
	cfg *config.Config,
	proxyRepo ProxyRepository,
) *OpsAlertEvaluatorService {
	svc := NewOpsAlertEvaluatorService(opsService, opsRepo, emailService, redisClient, cfg, proxyRepo)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideOpsCleanupService creates and starts OpsCleanupService (cron scheduled).
// channelMonitorSvc 让维护任务（聚合 + 历史/聚合软删）跟随 ops 清理 cron 一起跑，
// 共享 leader lock + heartbeat。
// settingRepo 让 cleanup service 自己读 ops_advanced_settings.data_retention 覆盖 cfg；
// opsService 用来反向注入 cleanup hook，以便 UI 改清理设置时能 Reload cron。
func ProvideOpsCleanupService(
	opsRepo OpsRepository,
	db *sql.DB,
	redisClient *redis.Client,
	cfg *config.Config,
	channelMonitorSvc *ChannelMonitorService,
	settingRepo SettingRepository,
	opsService *OpsService,
) *OpsCleanupService {
	svc := NewOpsCleanupService(opsRepo, db, redisClient, cfg, channelMonitorSvc, settingRepo)
	startReleaseActivatedCheckedTaskNamed("ops_cleanup", svc.StartChecked)
	if opsService != nil {
		opsService.SetCleanupReloader(svc)
	}
	return svc
}

func ProvideOpsSystemLogSink(opsRepo OpsRepository) *OpsSystemLogSink {
	sink := NewOpsSystemLogSink(opsRepo)
	sink.Start()
	logger.SetSink(sink)
	return sink
}

// ProvideAuditLogService 创建操作审计日志服务并启动异步写入与保留期清理协程。
// 停止逻辑挂在 cmd/server 的 provideCleanup。
func ProvideAuditLogService(repo AuditLogRepository, settingService *SettingService) *AuditLogService {
	svc := NewAuditLogService(repo, settingService)
	svc.Start()
	return svc
}

func buildIdempotencyConfig(cfg *config.Config) IdempotencyConfig {
	idempotencyCfg := DefaultIdempotencyConfig()
	if cfg != nil {
		if cfg.Idempotency.DefaultTTLSeconds > 0 {
			idempotencyCfg.DefaultTTL = time.Duration(cfg.Idempotency.DefaultTTLSeconds) * time.Second
		}
		if cfg.Idempotency.SystemOperationTTLSeconds > 0 {
			idempotencyCfg.SystemOperationTTL = time.Duration(cfg.Idempotency.SystemOperationTTLSeconds) * time.Second
		}
		if cfg.Idempotency.ProcessingTimeoutSeconds > 0 {
			idempotencyCfg.ProcessingTimeout = time.Duration(cfg.Idempotency.ProcessingTimeoutSeconds) * time.Second
		}
		if cfg.Idempotency.FailedRetryBackoffSeconds > 0 {
			idempotencyCfg.FailedRetryBackoff = time.Duration(cfg.Idempotency.FailedRetryBackoffSeconds) * time.Second
		}
		if cfg.Idempotency.MaxStoredResponseLen > 0 {
			idempotencyCfg.MaxStoredResponseLen = cfg.Idempotency.MaxStoredResponseLen
		}
		idempotencyCfg.ObserveOnly = cfg.Idempotency.ObserveOnly
	}
	return idempotencyCfg
}

func ProvideIdempotencyCoordinator(repo IdempotencyRepository, cfg *config.Config) *IdempotencyCoordinator {
	coordinator := NewIdempotencyCoordinator(repo, buildIdempotencyConfig(cfg))
	SetDefaultIdempotencyCoordinator(coordinator)
	return coordinator
}

func ProvideSystemOperationLockService(repo IdempotencyRepository, cfg *config.Config) *SystemOperationLockService {
	return NewSystemOperationLockService(repo, buildIdempotencyConfig(cfg))
}

func ProvideIdempotencyCleanupService(repo IdempotencyRepository, cfg *config.Config) *IdempotencyCleanupService {
	svc := NewIdempotencyCleanupService(repo, cfg)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideGeminiCachedContentService creates GeminiCachedContentService and starts its mutation recovery loop.
func ProvideGeminiCachedContentService(repo GeminiCachedContentRepository, compat *GeminiMessagesCompatService, cfg *config.Config) *GeminiCachedContentService {
	svc := NewGeminiCachedContentService(repo, compat, cfg)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideScheduledTestService creates ScheduledTestService.
func ProvideScheduledTestService(
	planRepo ScheduledTestPlanRepository,
	resultRepo ScheduledTestResultRepository,
) *ScheduledTestService {
	return NewScheduledTestService(planRepo, resultRepo)
}

// ProvideScheduledTestRunnerService creates and starts ScheduledTestRunnerService.
func ProvideScheduledTestRunnerService(
	planRepo ScheduledTestPlanRepository,
	scheduledSvc *ScheduledTestService,
	accountTestSvc *AccountTestService,
	rateLimitSvc *RateLimitService,
	lockCache LeaderLockCache,
	db *sql.DB,
	cfg *config.Config,
) *ScheduledTestRunnerService {
	svc := NewScheduledTestRunnerService(planRepo, scheduledSvc, accountTestSvc, rateLimitSvc, cfg)
	svc.SetLeaderLock(lockCache, db)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideOpsScheduledReportService creates and starts OpsScheduledReportService.
func ProvideOpsScheduledReportService(
	opsService *OpsService,
	userService *UserService,
	emailService *EmailService,
	redisClient *redis.Client,
	cfg *config.Config,
) *OpsScheduledReportService {
	svc := NewOpsScheduledReportService(opsService, userService, emailService, redisClient, cfg)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideAPIKeyAuthCacheInvalidator 提供 API Key 认证缓存失效能力
func ProvideAPIKeyAuthCacheInvalidator(apiKeyService *APIKeyService) APIKeyAuthCacheInvalidator {
	// Start Pub/Sub subscriber for L1 cache invalidation across instances
	apiKeyService.StartAuthCacheInvalidationSubscriber(context.Background())
	return apiKeyService
}

// ProvideImageStorageSettingService 构造异步生图对象存储的后台设置服务。
//
// config.yaml 里的 image_storage 作为回落：后台从未保存过设置时沿用它，
// 使升级前已通过配置文件开启该功能的部署不被打断。
func ProvideImageStorageSettingService(
	settingRepo SettingRepository,
	encryptor SecretEncryptor,
	backup *BackupService,
	factory ImageStorageFactory,
	cfg *config.Config,
) *ImageStorageSettingService {
	if cfg.ImageStorage.Enabled && !cfg.ImageStorage.Active() {
		// 列出具体缺失的键。若这些键其实已在环境变量里设过，说明它们没被读进来，
		// 请确认 setDefaults 中已为其注册默认值（见 config.setEnvReachableDefaults）。
		logger.L().Warn("image_storage.enabled is true in config but object storage is not fully configured; configure it in the admin UI or complete the config file",
			zap.Strings("missing_keys", cfg.ImageStorage.MissingCredentialKeys()))
	}
	return NewImageStorageSettingService(settingRepo, encryptor, backup, factory, cfg.ImageStorage)
}

// ProvideImageTaskService 构造异步图片任务服务。
//
// 对象存储是异步图片任务的启用前提：仅当开关打开且凭证齐全时功能才可用，否则整体禁用
// （handler 返回 404，不创建任务、不写 Redis），从而避免大 base64 结果撑爆 Redis。
// 启用状态由 settings 服务在运行时解析，因此后台改开关后无需重启即可生效。
func ProvideImageTaskService(store ImageTaskStore, settings *ImageStorageSettingService, cfg *config.Config) *ImageTaskService {
	resultTTL := defaultImageTaskTTL
	if cfg.ImageTaskResultTTLSeconds > 0 {
		resultTTL = time.Duration(cfg.ImageTaskResultTTLSeconds) * time.Second
	}
	return NewImageTaskServiceWithResolverAndResultTTL(store, settings.Resolver(), defaultImageTaskTTL, defaultImageTaskExecutionTimeout, resultTTL)
}

// ProvideBackupService creates and starts BackupService
func ProvideBackupService(
	settingRepo SettingRepository,
	cfg *config.Config,
	encryptor SecretEncryptor,
	storeFactory BackupObjectStoreFactory,
	dumper DBDumper,
	lockCache LeaderLockCache,
	db *sql.DB,
) *BackupService {
	svc := NewBackupService(settingRepo, cfg, encryptor, storeFactory, dumper)
	svc.SetLeaderLock(lockCache, db)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideOpsService constructs OpsService and wires the SettingService-backed quota
// auto-pause cache sink. Mirrors the SetCleanupReloader pattern: OpsService doesn't
// hold a *SettingService reference, but wire injects a tiny callback so writes to
// ops_advanced_settings immediately propagate into the scheduler hot-path cache.
func ProvideOpsService(
	opsRepo OpsRepository,
	settingRepo SettingRepository,
	cfg *config.Config,
	accountRepo AccountRepository,
	userRepo UserRepository,
	concurrencyService *ConcurrencyService,
	gatewayService *GatewayService,
	openAIGatewayService *OpenAIGatewayService,
	geminiCompatService *GeminiMessagesCompatService,
	antigravityGatewayService *AntigravityGatewayService,
	systemLogSink *OpsSystemLogSink,
	settingService *SettingService,
	authCacheInvalidationWorker *AuthCacheInvalidationWorker,
	apiKeyService *APIKeyService,
) *OpsService {
	svc := NewOpsService(
		opsRepo,
		settingRepo,
		cfg,
		accountRepo,
		userRepo,
		concurrencyService,
		gatewayService,
		openAIGatewayService,
		geminiCompatService,
		antigravityGatewayService,
		systemLogSink,
	)
	if settingService != nil {
		svc.SetOpenAIQuotaAutoPauseSettingsSink(settingService.SetOpenAIQuotaAutoPauseSettings)
		// Optional warm-up so the first scheduled request after process start observes
		// a populated cache rather than zero defaults. Best-effort, sync-bounded.
		settingService.WarmOpenAIQuotaAutoPauseSettings(context.Background())
	}
	svc.authCacheInvalidationWorker = authCacheInvalidationWorker
	svc.apiKeyService = apiKeyService
	svc.StartRuntimeSettingsRefresh(context.Background())
	return svc
}

// ProvideOpsIngressRejectAggregator starts the bounded security aggregation
// runtime and attaches it to OpsService, which is the middleware recorder.
func ProvideOpsIngressRejectAggregator(opsRepo OpsRepository, opsService *OpsService) *OpsIngressRejectAggregator {
	repo, ok := opsRepo.(OpsIngressRejectRepository)
	if !ok {
		return nil
	}
	aggregator := NewOpsIngressRejectAggregator(repo)
	aggregator.Start()
	opsService.SetIngressRejectAggregator(aggregator)
	return aggregator
}

// ProvideSettingService wires SettingService with group reader and proxy repo.
func ProvideSettingService(scopedKeys ScopedAdminKeyRepository, settingRepo SettingRepository, groupRepo GroupRepository, proxyRepo ProxyRepository, cfg *config.Config) *SettingService {
	svc := NewSettingService(settingRepo, cfg)
	// Upstream retry status codes are a single process-wide policy. Warm it once
	// at startup so newly-created upstream accounts automatically inherit the
	// current setting without copying anything into account credentials.
	svc.WarmUpstreamPoolModeRetryStatusCodes(context.Background())
	// Warm the standalone TTFT guard at its owning service boundary.
	svc.WarmOpenAITTFTGuardConfig(context.Background())
	// Warm DB-backed gateway capacity failover settings before request traffic;
	// deployment config remains the fallback when no override exists.
	svc.WarmGatewayCapacityFailoverSettings(context.Background())
	svc.scopedAdminKeyRepo = scopedKeys
	svc.SetDefaultSubscriptionGroupReader(groupRepo)
	svc.SetProxyRepository(proxyRepo)
	if err := svc.LoadForwardedClientIPSettings(context.Background()); err != nil {
		logger.LegacyPrintf("service.setting", "Warning: load forwarded client IP settings failed: %v", err)
	}
	if err := svc.MigrateOpenAIAllowClaudeCodeCodexPluginSetting(context.Background()); err != nil {
		logger.LegacyPrintf("service.setting", "Warning: migrate openai allow Claude Code Codex plugin setting failed: %v", err)
	}
	if err := svc.MigrateCodexBodyFingerprintToSignals(context.Background()); err != nil {
		logger.LegacyPrintf("service.setting", "Warning: migrate codex body fingerprint to signals failed: %v", err)
	}
	if err := svc.MigrateGrokDefaultTextModel(context.Background()); err != nil {
		logger.LegacyPrintf("service.setting", "Warning: migrate Grok default text model failed: %v", err)
	}
	antigravity.SetUserAgentVersionResolver(svc.GetAntigravityUserAgentVersion)
	// enforceCodexIdentityHeaders 是所有 Codex 出站路径共用的纯函数收口点，拿不到 ctx，
	// 故注入无参解析器；解析器内部自带 60s TTL 缓存，热路径不触库。
	SetCodexCanonicalUserAgentResolver(func() string {
		return svc.GetOpenAICodexCanonicalUserAgent(context.Background())
	})
	// Claude CLI 伪装版本号同理：运行期解析（面板手动值 → 后台同步值 → 内置基线），
	// 解析器内部自带 60s TTL 缓存，热路径不触库。
	claude.SetCLIVersionResolver(func() string {
		return svc.GetClaudeCodeClientVersion(context.Background())
	})
	return svc
}

// ProvideBillingCacheService wires BillingCacheService with its RPM dependencies.
func ProvideBillingCacheService(
	cache BillingCache,
	userRepo UserRepository,
	subRepo UserSubscriptionRepository,
	apiKeyRepo APIKeyRepository,
	rpmCache UserRPMCache,
	rateRepo UserGroupRateRepository,
	cfg *config.Config,
	userPlatformQuotaRepo UserPlatformQuotaRepository,
) *BillingCacheService {
	return NewBillingCacheService(cache, userRepo, subRepo, apiKeyRepo, rpmCache, rateRepo, cfg, userPlatformQuotaRepo)
}

// ProvideAPIKeyService wires APIKeyService and connects rate-limit cache invalidation.
func ProvideAPIKeyService(
	apiKeyRepo APIKeyRepository,
	userRepo UserRepository,
	groupRepo GroupRepository,
	userSubRepo UserSubscriptionRepository,
	userGroupRateRepo UserGroupRateRepository,
	cache APIKeyCache,
	cfg *config.Config,
	billingCacheService *BillingCacheService,
	concurrencyService *ConcurrencyService,
) *APIKeyService {
	svc := NewAPIKeyService(apiKeyRepo, userRepo, groupRepo, userSubRepo, userGroupRateRepo, cache, cfg)
	svc.SetRateLimitCacheInvalidator(billingCacheService)
	svc.SetConcurrencyService(concurrencyService)
	return svc
}

// ProvidePluginManager wires host account and durable state services before
// any plugin runtime can start.
func ProvidePluginManager(
	repo PluginRepository,
	encryptor SecretEncryptor,
	cfg *config.Config,
	hostInfo PluginHostInfo,
	kvStore PluginKVStore,
	accountDirectory PluginAccountDirectory,
	stateStore PluginStateStore,
) *PluginManager {
	manager := NewPluginManager(repo, encryptor, cfg, hostInfo, kvStore)
	manager.SetAccountDirectory(accountDirectory)
	manager.SetStateStore(stateStore)
	return manager
}

// ProviderSet is the Wire provider set for all services
var ProviderSet = wire.NewSet(
	ProvideUpstreamCacheGuardRunner,
	// Core services
	ProvideAuthService,
	NewPasskeyService,
	NewUserService,
	NewMCPOAuthService,
	ProvideAPIKeyService,
	ProvideAPIKeyAuthCacheInvalidator,
	ProvideAuthCacheInvalidationWorker,
	NewGroupService,
	NewGroupTTFTGuardPolicyService,
	NewGroupSchedulingProtectionPolicyService,
	NewCompositeRouteResolver,
	NewAccountService,
	NewProxyService,
	NewProxyIPGroupAdminService,
	ProvideRedeemService,
	NewPromoService,
	NewUsageService,
	ProvideUsageExportService,
	NewDashboardService,
	ProvidePricingService,
	NewBillingService,
	ProvideBillingCacheService,
	NewAnnouncementService,
	ProvideAdminService,
	NewGatewayService,
	ProvideOpenAIGatewayService,
	wire.Bind(new(PluginAccountDirectory), new(*OpenAIGatewayService)),
	ProvideImageStorageSettingService,
	ProvideImageTaskService,
	ProvideBatchImageModelPricingResolver,
	NewBatchImagePublicService,
	NewBatchImageDownloadService,
	ProvideBatchImageCleanupService,
	ProvideBatchImageWorkerRuntime,
	wire.Bind(new(AccountRuntimeBlocker), new(*OpenAIGatewayService)),
	NewOAuthService,
	ProvideClaudeResetCreditService,
	ProvideOpenAIOAuthService,
	ProvideGrokOAuthService,
	wire.Bind(new(GrokOAuthTokenService), new(*GrokOAuthService)),
	NewGeminiOAuthService,
	ProvideGeminiCachedContentService,
	NewGeminiQuotaService,
	NewCompositeTokenCacheInvalidator,
	wire.Bind(new(TokenCacheInvalidator), new(*CompositeTokenCacheInvalidator)),
	NewAntigravityOAuthService,
	ProvideOAuthRefreshAPI,
	ProvideGeminiTokenProvider,
	NewGeminiMessagesCompatService,
	ProvideAntigravityTokenProvider,
	ProvideGrokTokenProvider,
	ProvideOpenAITokenProvider,
	ProvideOpenAIQuotaService,
	ProvideOpenAIQuotaAutoResetService,
	ProvideGrokQuotaService,
	ProvideCNProviderQuotaService,
	ProvideCNProviderBalanceService,
	ProvideCNProviderBalanceCheckService,
	ProvideClaudeTokenProvider,
	NewAntigravityGatewayService,
	ProvideRateLimitService,
	ProvideAccountUsageService,
	ProvideAccountTestService,
	ProvideUpstreamBillingProbeService,
	ProvideOllamaCloudUsageService,
	ProvideOpenCodeGoUsageService,
	ProvideSettingService,
	NewDataManagementService,
	ProvideBackupService,
	ProvideOpsSystemLogSink,
	ProvideOpsService,
	ProvideOpsIngressRejectAggregator,
	ProvideAuditLogService,
	ProvideOpsMetricsCollector,
	ProvideOpsAggregationService,
	ProvideOpsAlertEvaluatorService,
	ProvideOpsCleanupService,
	ProvideOpsScheduledReportService,
	NewEmailService,
	NewNotificationEmailService,
	ProvideEmailQueueService,
	NewTurnstileService,
	NewTencentCaptchaService,
	NewAliyunCaptchaService,
	NewSubscriptionService,
	wire.Bind(new(DefaultSubscriptionAssigner), new(*SubscriptionService)),
	ProvideConcurrencyService,
	ProvideUserMessageQueueService,
	NewUsageRecordWorkerPool,
	ProvideSchedulerSnapshotService,
	NewIdentityService,
	NewCRSSyncService,
	ProvideUpdateService,
	ProvideTokenRefreshService,
	wire.Bind(new(GrokOAuthReconciler), new(*TokenRefreshService)),
	ProvideAccountExpiryService,
	ProvideSub2APIUpstreamRateSyncService,
	wire.Bind(new(Sub2APIUpstreamRateSyncTrigger), new(*Sub2APIUpstreamRateSyncService)),
	ProvideOpenAICodexVersionSyncService,
	ProvideClaudeCodeVersionSyncService,
	ProvideProxyExpiryService,
	ProvideSubscriptionExpiryService,
	ProvideTimingWheelService,
	ProvideDashboardAggregationService,
	ProvideUsageCleanupService,
	ProvideDeferredService,
	NewAntigravityQuotaFetcher,
	NewGrokQuotaFetcher,
	NewUserAttributeService,
	NewUsageCache,
	NewTotpService,
	NewErrorPassthroughService,
	NewTLSFingerprintProfileService,
	ProvideUpstreamConfigService,
	ProvideUpstreamHealthProbeRunner,
	ProvideUpstreamConfidenceProbeRunner,
	ProvidePluginManager,
	NewDigestSessionStore,
	ProvideIdempotencyCoordinator,
	ProvideSystemOperationLockService,
	ProvideIdempotencyCleanupService,
	ProvideScheduledTestService,
	ProvideScheduledTestRunnerService,
	NewGroupCapacityService,
	NewChannelService,
	wire.Bind(new(ChannelCacheInvalidator), new(*ChannelService)),
	NewModelPricingResolver,
	NewModelPlazaService,
	NewContentModerationService,
	NewAffiliateService,
	ProvideDailyActivityService,
	ProvidePaymentConfigService,
	ProvidePaymentService,
	ProvidePaymentOrderExpiryService,
	ProvideBalanceNotifyService,
	ProvideChannelMonitorService,
	ProvideChannelMonitorRunner,
	NewChannelMonitorQuotaFetcher,
	ProvideChannelMonitorV2Service,
	ProvideChannelMonitorV2Aggregator,
	NewChannelMonitorRequestTemplateService,
	ProvideUserPlatformQuotaUsageFlusher,
	NewUsageBillingLaneCombiner,
	ProvideUsageBillingRepository,
)

// ProvideUsageBillingRepository 以按用户合并结算的通道作为各服务使用的计费仓储。
func ProvideUsageBillingRepository(lanes *UsageBillingLaneCombiner) UsageBillingRepository {
	return lanes
}

// ProvideUserPlatformQuotaUsageFlusher 创建并启动 UserPlatformQuotaUsageFlusher。
func ProvideUserPlatformQuotaUsageFlusher(cfg *config.Config, cache BillingCache, quotaRepo UserPlatformQuotaRepository, tw *TimingWheelService, billing *BillingCacheService) *UserPlatformQuotaUsageFlusher {
	svc := NewUserPlatformQuotaUsageFlusher(cfg, cache, quotaRepo, tw)
	svc.billing = billing
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvidePaymentConfigService wraps NewPaymentConfigService to accept the named
// payment.EncryptionKey type instead of raw []byte, avoiding Wire ambiguity.
func ProvidePaymentConfigService(entClient *dbent.Client, settingRepo SettingRepository, key payment.EncryptionKey) *PaymentConfigService {
	return NewPaymentConfigService(entClient, settingRepo, []byte(key))
}

// ProvideBalanceNotifyService creates BalanceNotifyService
func ProvideBalanceNotifyService(emailService *EmailService, settingRepo SettingRepository, accountRepo AccountRepository, userRepo UserRepository, notificationEmailService *NotificationEmailService) *BalanceNotifyService {
	svc := NewBalanceNotifyService(emailService, settingRepo, accountRepo, userRepo)
	svc.SetNotificationEmailService(notificationEmailService)
	return svc
}

// ProvideAdminService creates the admin service with its wallet and cost dual writes.
func ProvideAdminService(
	cfg *config.Config,
	userRepo UserRepository,
	groupRepo AdminGroupRepository,
	accountRepo AdminAccountRepository,
	upstreamConfigRepo UpstreamConfigRepository,
	proxyRepo ProxyRepository,
	apiKeyRepo APIKeyRepository,
	redeemCodeRepo RedeemCodeRepository,
	userGroupRateRepo UserGroupRateRepository,
	userRPMCache UserRPMCache,
	billingCacheService *BillingCacheService,
	proxyProber ProxyExitInfoProber,
	proxyLatencyCache ProxyLatencyCache,
	authCacheInvalidator APIKeyAuthCacheInvalidator,
	entClient *dbent.Client,
	settingService *SettingService,
	defaultSubAssigner DefaultSubscriptionAssigner,
	userSubRepo UserSubscriptionRepository,
	privacyClientFactory PrivacyClientFactory,
	runtimeBlocker AccountRuntimeBlocker,
	sub2APIRateSync Sub2APIUpstreamRateSyncTrigger,
	affiliateService *AffiliateService,
	dailyActivityService *DailyActivityService,
	compositeRouteRepo CompositeModelRouteRepository,
	compositeResolver *CompositeRouteResolver,
	channelCacheInvalidator ChannelCacheInvalidator,
	proxyIPGroupRepo ProxyIPGroupRepository,
	billingService *BillingService,
	userPlatformQuotaRepo UserPlatformQuotaRepository,
	ledgerWriter FinancialLedgerWriter,
	extraCostService *ExtraCostService,
) AdminService {
	// NewAdminService always returns an *adminServiceImpl.
	svc := NewAdminService(
		cfg,
		userRepo,
		groupRepo,
		accountRepo,
		upstreamConfigRepo,
		proxyRepo,
		apiKeyRepo,
		redeemCodeRepo,
		userGroupRateRepo,
		userRPMCache,
		billingCacheService,
		proxyProber,
		proxyLatencyCache,
		authCacheInvalidator,
		entClient,
		settingService,
		defaultSubAssigner,
		userSubRepo,
		privacyClientFactory,
		runtimeBlocker,
		sub2APIRateSync,
		affiliateService,
		dailyActivityService,
		compositeRouteRepo,
		compositeResolver,
		channelCacheInvalidator,
		proxyIPGroupRepo,
		billingService,
		userPlatformQuotaRepo,
	).(*adminServiceImpl)
	svc.SetWalletLedgerWriter(ledgerWriter)
	svc.SetExtraCostService(extraCostService)
	return svc
}

// ProvideRedeemService creates the redeem service with its wallet and subscription ledger writer.
func ProvideRedeemService(
	redeemRepo RedeemCodeRepository,
	userRepo UserRepository,
	subscriptionService *SubscriptionService,
	cache RedeemCache,
	billingCacheService *BillingCacheService,
	entClient *dbent.Client,
	authCacheInvalidator APIKeyAuthCacheInvalidator,
	affiliateService *AffiliateService,
	ledgerWriter FinancialLedgerWriter,
) *RedeemService {
	svc := NewRedeemService(redeemRepo, userRepo, subscriptionService, cache, billingCacheService, entClient, authCacheInvalidator, affiliateService)
	svc.SetWalletLedgerWriter(ledgerWriter)
	return svc
}

// ProvideDailyActivityService creates the activity service with its reward ledger writer.
func ProvideDailyActivityService(db *sql.DB, settings *SettingService, ledgerWriter FinancialLedgerWriter) *DailyActivityService {
	svc := NewDailyActivityService(db, settings)
	svc.SetWalletLedgerWriter(ledgerWriter)
	return svc
}

// ProvidePaymentService creates PaymentService and attaches notification email delivery.
func ProvidePaymentService(entClient *dbent.Client, registry *payment.Registry, loadBalancer payment.LoadBalancer, redeemService *RedeemService, subscriptionSvc *SubscriptionService, configService *PaymentConfigService, userRepo UserRepository, groupRepo GroupRepository, affiliateService *AffiliateService, notificationEmailService *NotificationEmailService, dailyActivityService *DailyActivityService, ledgerWriter FinancialLedgerWriter) *PaymentService {
	svc := NewPaymentService(entClient, registry, loadBalancer, redeemService, subscriptionSvc, configService, userRepo, groupRepo, affiliateService)
	svc.SetNotificationEmailService(notificationEmailService)
	svc.SetDailyActivityService(dailyActivityService)
	svc.SetFinancialLedgerWriter(ledgerWriter)
	return svc
}

// ProvidePaymentOrderExpiryService creates and starts PaymentOrderExpiryService.
func ProvidePaymentOrderExpiryService(paymentSvc *PaymentService, lockCache LeaderLockCache, db *sql.DB) *PaymentOrderExpiryService {
	svc := NewPaymentOrderExpiryService(paymentSvc, 60*time.Second)
	svc.SetLeaderLock(lockCache, db)
	startReleaseActivatedTask(svc.Start)
	return svc
}

// ProvideChannelMonitorService 创建渠道监控服务（CRUD + RunCheck + 用户视图聚合）。
// 加密器复用 wire 中已注入的 SecretEncryptor（AES-256-GCM）。
// settingService gates RunCheck via channel_monitor_enabled + channel_monitor_mode.
func ProvideChannelMonitorService(
	repo ChannelMonitorRepository,
	encryptor SecretEncryptor,
	apiKeyService *APIKeyService,
	settingService *SettingService,
	accountRepo AccountRepository,
	channelService *ChannelService,
) *ChannelMonitorService {
	svc := NewChannelMonitorService(repo, encryptor)
	svc.SetManagedMonitorDependencies(apiKeyService, settingService)
	svc.probeAccounts = accountRepo
	svc.probeChannels = channelService
	svc.SetRuntimeReader(settingService)
	return svc
}

// ProvideChannelMonitorRunner 创建并启动渠道监控调度器。
// 通过 SetScheduler 注入回 service 后再 Start，确保启动时加载所有 enabled monitor，
// 后续 CRUD 也能即时同步任务表。Runner.Stop 由 cleanup function 调用。
// settingService 用于 runner 每次 fire 读取功能开关。
// quotaFetcher（账号侧用量聚合）也在此注入：accountUsage/CN 服务在 wire 图中
// 晚于 channelMonitorService 构造，走 setter 注入避免调整既有构造顺序。
func ProvideChannelMonitorRunner(
	svc *ChannelMonitorService,
	settingService *SettingService,
	quotaFetcher *ChannelMonitorQuotaFetcher,
	lockCache LeaderLockCache,
) *ChannelMonitorRunner {
	r := NewChannelMonitorRunner(svc, settingService)
	r.SetLeaderLock(lockCache)
	if svc != nil {
		// Ensure runtime reader is set even if ProvideChannelMonitorService
		// was constructed without settings (tests / alternate providers).
		svc.SetRuntimeReader(settingService)
		svc.SetScheduler(r)
		svc.SetQuotaFetcher(quotaFetcher)
	}
	startReleaseActivatedCheckedTaskNamed("channel_monitor", r.StartChecked)
	return r
}

// ProvideChannelMonitorV2Service wires settings for user-facing privacy flags
// (e.g. hide RPM/TPM throughput).
func ProvideChannelMonitorV2Service(repo ChannelMonitorV2Repository, settingService *SettingService) *ChannelMonitorV2Service {
	svc := NewChannelMonitorV2Service(repo)
	svc.SetRuntimeReader(settingService)
	return svc
}

// ProvideChannelMonitorV2Aggregator starts the passive minute-rollup worker.
// Aggregation runs in V1 and V2 when monitoring and the V2 rollup config are enabled.
// Set CHANNEL_MONITOR_V2_DISABLE_AGGREGATOR=1 to skip Start (local demo with seeded facts).
func ProvideChannelMonitorV2Aggregator(repo ChannelMonitorV2Repository, db *sql.DB, settingService *SettingService) *ChannelMonitorV2Aggregator {
	aggregator := NewChannelMonitorV2Aggregator(repo, db, settingService)
	if os.Getenv("CHANNEL_MONITOR_V2_DISABLE_AGGREGATOR") == "1" {
		return aggregator
	}
	startReleaseActivatedTask(aggregator.Start)
	return aggregator
}

// ProvideClaudeResetCreditService wires the Claude reset query and, with the
// idempotency store and Redis leases, manual redemption.
func ProvideClaudeResetCreditService(accounts AccountRepository, tokens *ClaudeTokenProvider, proxies ProxyRepository, settings *SettingService, idem *IdempotencyCoordinator, locks LeaderLockCache) *ClaudeResetCreditService {
	s := NewClaudeResetCreditService(accounts, tokens, proxies, settings)
	s.ConfigureRedemption(idem, locks)
	return s
}
