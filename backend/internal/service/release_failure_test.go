//go:build unit

package service

import (
	"context"
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/stretchr/testify/require"
)

func TestReleaseSettlementFirstWriteRejectsAllWork(t *testing.T) {
	journal := startTestLedger(t, &GatewayService{}, t.TempDir(), "first")
	require.NoError(t, os.Remove(filepath.Join(journal.directory, "receipt.json")))
	require.Nil(t, BeginReleaseRequest())
	pool := NewUsageRecordWorkerPoolWithOptions(UsageRecordWorkerPoolOptions{WorkerCount: 1})
	mode := pool.Submit(func(context.Context) { t.Error("usage ran without admission") })
	pool.Stop()
	require.True(t, mode.Dropped())
	cache := newMemInflightCache(10)
	billing := newInflightSvc(t, cache, 60)
	billing.userRepo = &balanceLoadUserRepoStub{balance: 10}
	hold, err := billing.ReserveInflight(context.Background(), &User{ID: 1}, nil, nil, 1)
	require.Error(t, err)
	require.Nil(t, hold)
	require.Empty(t, cache.res)
	require.False(t, PendingReleaseSettlements().SettlementVerified)
}

func TestReleaseSettlementReconcilesFilesAcrossBoot(t *testing.T) {
	for _, name := range []string{"orphan.json", ".stage-leftover"} {
		t.Run(name, func(t *testing.T) {
			directory := t.TempDir()
			journal := startTestLedger(t, &GatewayService{}, directory, "first")
			require.NoError(t, os.WriteFile(filepath.Join(journal.directory, name), []byte("{}"), 0600))
			require.False(t, PendingReleaseSettlements().SettlementVerified)
			require.NoError(t, releaseLedger.Swap(nil).lock.Close())
			_, err := openSettlementJournal(directory, "blue", "second")
			require.ErrorContains(t, err, "unaccounted")
		})
	}
	for _, phase := range []string{"done", "missing", "tampered", "deleted"} {
		t.Run(phase, func(t *testing.T) {
			directory := t.TempDir()
			journal := startTestLedger(t, &GatewayService{}, directory, "first")
			payload := []byte("{}")
			marker := "done:"
			if phase == "missing" || phase == "tampered" {
				marker = "log:"
			}
			ticket, err := beginSettlement(fmt.Sprintf("%s%x", marker, sha256.Sum256(payload)))
			require.NoError(t, err)
			path := filepath.Join(journal.directory, ticket.id+".json")
			if phase == "done" || phase == "tampered" {
				if phase == "tampered" {
					payload = []byte("wrong")
				}
				require.NoError(t, os.WriteFile(path, payload, 0600))
			}
			require.NoError(t, releaseLedger.Swap(nil).lock.Close())
			if marker == "log:" {
				_, err = openSettlementJournal(directory, "blue", "second")
				require.Error(t, err)
				return
			}
			startTestLedger(t, &GatewayService{}, directory, "second")
			require.True(t, PendingReleaseSettlements().SettlementVerified)
			require.NoFileExists(t, path)
		})
	}
}

type timeoutReservationCache struct {
	*memInflightCache
	journal        *settlementJournal
	balanceTimeout bool
	recorded       bool
	scopeReleased  string
}

func (cache *timeoutReservationCache) checkReceipt(id, scope string) {
	data, err := os.ReadFile(filepath.Join(cache.journal.directory, "receipt.json"))
	cache.recorded = err == nil && strings.Contains(string(data), "reservation:"+id+":7:"+scope)
}

func (cache *timeoutReservationCache) ReserveInflightBalance(ctx context.Context, userID int64, id string, amount, balance float64, ttl time.Duration) (bool, float64, error) {
	cache.checkReceipt(id, "balance")
	allowed, pending, err := cache.memInflightCache.ReserveInflightBalance(ctx, userID, id, amount, balance, ttl)
	if cache.balanceTimeout {
		return false, 0, context.DeadlineExceeded
	}
	return allowed, pending, err
}

func (cache *timeoutReservationCache) ReserveInflightScope(_ context.Context, scope, id string, _ float64, _ time.Duration) (float64, error) {
	cache.checkReceipt(id, scope)
	return 0, context.DeadlineExceeded
}

func (cache *timeoutReservationCache) ReleaseInflightScope(_ context.Context, scope, _ string) error {
	cache.scopeReleased = scope
	return nil
}

func TestReleaseReservationTimeoutAfterWrite(t *testing.T) {
	for _, scope := range []string{"balance", "sub:10", "apikey:11", "platform:7:openai"} {
		t.Run(scope, func(t *testing.T) {
			directory := t.TempDir()
			journal := startTestLedger(t, &GatewayService{}, directory, "first")
			cache := &timeoutReservationCache{memInflightCache: newMemInflightCache(10), journal: journal, balanceTimeout: scope == "balance"}
			billing := newInflightSvc(t, cache, 60)
			billing.userRepo = &balanceLoadUserRepoStub{balance: 10}
			var hold *InflightReservation
			var err error
			if scope == "balance" || scope == "apikey:11" {
				hold, err = billing.reserveInflight(context.Background(), &User{ID: 7}, nil, nil, 1, false, false)
				require.True(t, cache.recorded)
			}
			if scope != "balance" {
				require.NoError(t, err)
				hold, _, err = billing.reserveInflightScope(context.Background(), hold, 7, scope, 1)
				require.Equal(t, scope, cache.scopeReleased)
			}
			require.Error(t, err)
			require.Nil(t, hold)
			require.True(t, cache.recorded)
			require.Empty(t, cache.res)
			startTestLedger(t, &GatewayService{}, directory, "second")
			require.EqualValues(t, 1, PendingReleaseSettlements().PendingDurable)
			require.False(t, PendingReleaseSettlements().SettlementVerified)
		})
	}
}

type releaseBalanceReader struct {
	UserRepository
	entered chan struct{}
	resume  chan struct{}
	reads   atomic.Int64
}

func (repo *releaseBalanceReader) GetByID(context.Context, int64) (*User, error) {
	if repo.reads.Add(1) == 1 {
		close(repo.entered)
		<-repo.resume
		return &User{Balance: 10}, nil
	}
	return &User{Balance: 0}, nil
}

func TestReleaseBalanceReadDoesNotRefillAfterInvalidation(t *testing.T) {
	startTestLedger(t, &GatewayService{}, t.TempDir(), "first")
	reader := &releaseBalanceReader{entered: make(chan struct{}), resume: make(chan struct{})}
	cache := &billingCacheMissStub{}
	billing := NewBillingCacheService(cache, reader, nil, nil, nil, nil, &config.Config{}, nil)
	defer billing.Stop()
	ctx := context.Background()
	done := make(chan error, 1)
	go func() {
		_, err := billing.GetUserBalance(ctx, 7)
		done <- err
	}()
	<-reader.entered
	intent := &releaseUsageIntent{Command: &UsageBillingCommand{UserID: 7, BalanceCost: 10}}
	failure := intent.refreshCaches(ctx, billing)
	close(reader.resume)
	require.NoError(t, <-done)
	require.NoError(t, failure)
	billing.Stop()
	require.Zero(t, cache.setBalanceCalls.Load())
	require.ErrorIs(t, billing.checkBalanceEligibility(ctx, 7), ErrInsufficientBalance)
}

func TestReleaseSettlementConcurrentReceipts(t *testing.T) {
	journal := startTestLedger(t, &GatewayService{}, t.TempDir(), "first")
	var wait sync.WaitGroup
	for index := 0; index < 12; index++ {
		wait.Add(1)
		go func() {
			defer wait.Done()
			finish := BeginReleaseRequest()
			if finish == nil {
				t.Error("request not admitted")
				return
			}
			if state := PendingReleaseSettlements(); state.SettlementVerified || state.PendingDurable < 1 {
				t.Error("live request observed as settled")
			}
			finish()
			finish()
		}()
	}
	wait.Wait()
	require.True(t, PendingReleaseSettlements().SettlementVerified)
	require.EqualValues(t, 12, journal.receipt.Completed)
}

type releaseQuotaCache struct {
	*billingCacheMissStub
	dirty   atomic.Int64
	writes  atomic.Int64
	failure error
}

func (cache *releaseQuotaCache) PendingPlatformQuotaWrites(context.Context) (int64, error) {
	return cache.dirty.Load(), nil
}

func (cache *releaseQuotaCache) IncrUserPlatformQuotaUsageCache(context.Context, int64, string, float64, time.Duration, bool) error {
	cache.writes.Add(1)
	return cache.failure
}

func ordinaryQuotaGateway(cache *releaseQuotaCache) *GatewayService {
	cfg := &config.Config{}
	cfg.Database.UserPlatformQuotaFlusherEnabled = true
	billing := &BillingCacheService{cfg: cfg, cache: cache}
	return &GatewayService{cfg: cfg, billingCacheService: billing, userPlatformQuotaRepo: &releaseQuotaRepo{}, deferredService: &DeferredService{}}
}

func ordinaryQuotaParams() *postUsageBillingParams {
	return &postUsageBillingParams{User: &User{ID: 9}, APIKey: &APIKey{ID: 2}, Account: &Account{ID: 3}, Cost: &CostBreakdown{ActualCost: 1}, Platform: PlatformOpenAI}
}

func TestReleaseQuotaPreRedisFailure(t *testing.T) {
	directory := t.TempDir()
	cache := &releaseQuotaCache{billingCacheMissStub: &billingCacheMissStub{}}
	gateway := ordinaryQuotaGateway(cache)
	billing := gateway.billingCacheService
	require.NoError(t, gateway.StartOrdinaryQuotaJournal(directory))
	billing.IncrementUserPlatformQuotaUsage(9, "openai", 1)
	require.Error(t, VerifyBillingHandoffReceipts(directory, "blue", false))
	gateway.ConfirmOrdinaryQuotaDrain()
	require.NoError(t, billing.FinishOrdinaryQuotaJournal(context.Background()))
	require.NoError(t, VerifyBillingHandoffReceipts(directory, "blue", false))
	require.NoError(t, gateway.StartOrdinaryQuotaJournal(directory))
	cache.failure = context.DeadlineExceeded
	billing.IncrementUserPlatformQuotaUsage(9, "openai", 1)
	require.Zero(t, cache.dirty.Load())
	require.EqualValues(t, 2, cache.writes.Load())
	require.ErrorIs(t, billing.checkUserPlatformQuotaEligibility(context.Background(), 9, "openai"), ErrBillingServiceUnavailable)
	gateway.ConfirmOrdinaryQuotaDrain()
	require.Error(t, billing.FinishOrdinaryQuotaJournal(context.Background()))
	require.Error(t, VerifyBillingHandoffReceipts(directory, "blue", false))
	require.Error(t, gateway.StartOrdinaryQuotaJournal(directory))
}

func TestReleaseOrdinaryQuotaMissingWrite(t *testing.T) {
	for _, mode := range []string{"increment", "apply", "legacy"} {
		t.Run(mode, func(t *testing.T) {
			directory := t.TempDir()
			cache := &releaseQuotaCache{billingCacheMissStub: &billingCacheMissStub{}}
			gateway := ordinaryQuotaGateway(cache)
			require.NoError(t, gateway.StartOrdinaryQuotaJournal(directory))
			root := filepath.Join(directory, ".sub2api-settlements")
			parked := filepath.Join(directory, "unavailable")
			require.NoError(t, os.Rename(root, parked))
			billing := gateway.billingCacheService
			ctx := context.Background()
			switch mode {
			case "increment":
				billing.IncrementUserPlatformQuotaUsage(9, PlatformOpenAI, 1)
			case "apply":
				repo := &releaseBillingRepo{}
				applied, err := applyUsageBilling(ctx, "first", nil, ordinaryQuotaParams(), gateway.billingDeps(), repo)
				require.Error(t, err)
				require.False(t, applied)
				require.Zero(t, repo.calls)
				require.Zero(t, repo.debits)
			case "legacy":
				repo := &openAIRecordUsageUserRepoStub{}
				gateway.userRepo = repo
				applied, err := applyUsageBilling(ctx, "first", nil, ordinaryQuotaParams(), gateway.billingDeps(), nil)
				require.Error(t, err)
				require.False(t, applied)
				require.Zero(t, repo.deductCalls)
			}
			require.NoError(t, os.Rename(parked, root))
			require.Zero(t, cache.writes.Load())
			require.ErrorIs(t, billing.checkUserPlatformQuotaEligibility(ctx, 9, PlatformOpenAI), ErrBillingServiceUnavailable)
			gateway.ConfirmOrdinaryQuotaDrain()
			require.Error(t, billing.FinishOrdinaryQuotaJournal(ctx))
			require.Error(t, VerifyBillingHandoffReceipts(directory, "blue", false))
			require.Error(t, ordinaryQuotaGateway(cache).StartOrdinaryQuotaJournal(directory))
		})
	}
}

func TestReleaseOrdinaryQuotaFirstBootAndCleanRestart(t *testing.T) {
	directory := t.TempDir()
	cache := &releaseQuotaCache{billingCacheMissStub: &billingCacheMissStub{}}
	ctx := context.Background()
	repo := &simpleModeUsageBillingRepoStub{}
	for attempt := 0; attempt < 2; attempt++ {
		gateway := ordinaryQuotaGateway(cache)
		require.NoError(t, gateway.StartOrdinaryQuotaJournal(directory))
		require.Error(t, ordinaryQuotaGateway(cache).StartOrdinaryQuotaJournal(directory))
		applied, err := applyUsageBilling(ctx, "same", nil, ordinaryQuotaParams(), gateway.billingDeps(), repo)
		require.NoError(t, err)
		require.Equal(t, attempt == 0, applied)
		require.EqualValues(t, 1, cache.writes.Load())
		gateway.ConfirmOrdinaryQuotaDrain()
		require.NoError(t, gateway.billingCacheService.FinishOrdinaryQuotaJournal(ctx))
		require.NoError(t, VerifyBillingHandoffReceipts(directory, "blue", false))
	}
}

func TestReleaseOrdinaryQuotaUnconfirmed(t *testing.T) {
	for _, mode := range []string{"debit-timeout", "redis-timeout", "dirty", "draining", "wrong-boot", "orphan"} {
		t.Run(mode, func(t *testing.T) {
			directory := t.TempDir()
			cache := &releaseQuotaCache{billingCacheMissStub: &billingCacheMissStub{}}
			gateway := ordinaryQuotaGateway(cache)
			ctx := context.Background()
			require.NoError(t, gateway.StartOrdinaryQuotaJournal(directory))
			root := filepath.Join(directory, ".sub2api-settlements")
			switch mode {
			case "debit-timeout", "redis-timeout":
				var repo UsageBillingRepository = &releaseBillingRepo{}
				if mode == "redis-timeout" {
					cache.failure = context.DeadlineExceeded
					repo = appliedUsageRepo{}
				}
				applied, err := applyUsageBilling(ctx, "unknown", nil, ordinaryQuotaParams(), gateway.billingDeps(), repo)
				require.ErrorIs(t, err, context.DeadlineExceeded)
				require.Equal(t, mode == "redis-timeout", applied)
				files, err := os.ReadDir(root)
				require.NoError(t, err)
				require.Len(t, files, 1)
				data, err := os.ReadFile(filepath.Join(root, files[0].Name()))
				require.NoError(t, err)
				require.Contains(t, string(data), `"unknown" 2 9 "openai" 1`)
			case "dirty":
				cache.dirty.Store(1)
			case "wrong-boot":
				require.NoError(t, os.WriteFile(filepath.Join(directory, ordinaryQuotaMarker), []byte("other"), 0600))
			case "orphan":
				require.NoError(t, os.WriteFile(filepath.Join(root, ".quota-orphan"), nil, 0600))
			}
			if mode != "draining" {
				gateway.ConfirmOrdinaryQuotaDrain()
			}
			require.Error(t, gateway.billingCacheService.FinishOrdinaryQuotaJournal(ctx))
			cache.dirty.Store(0)
			require.Error(t, VerifyBillingHandoffReceipts(directory, "blue", false))
			require.Error(t, ordinaryQuotaGateway(cache).StartOrdinaryQuotaJournal(directory))
		})
	}
}

func TestReleaseOrdinaryQuotaUnknownFlush(t *testing.T) {
	for _, mode := range []string{"requeue-timeout", "write-timeout", "missing"} {
		t.Run(mode, func(t *testing.T) {
			directory := t.TempDir()
			gateway := ordinaryQuotaGateway(&releaseQuotaCache{billingCacheMissStub: &billingCacheMissStub{}})
			require.NoError(t, gateway.StartOrdinaryQuotaJournal(directory))
			cache := &mockQuotaDirtyCache{popSequence: [][]UserPlatformQuotaKey{{{UserID: 9, Platform: PlatformOpenAI}}}, getEntries: []*UserPlatformQuotaCacheEntry{makeEntry(6, 6, 6)}}
			writer := &mockQuotaSnapshotWriter{}
			switch mode {
			case "requeue-timeout":
				cache.getErr = context.DeadlineExceeded
				cache.readdErr = context.DeadlineExceeded
			case "write-timeout":
				writer.returnErr = context.DeadlineExceeded
			case "missing":
				cache.getEntries[0] = nil
			}
			flusher := newTestFlusher(cache, writer)
			flusher.billing = gateway.billingCacheService
			flusher.tick()
			require.Equal(t, 1, cache.claimed)
			require.ErrorIs(t, flusher.billing.checkUserPlatformQuotaEligibility(context.Background(), 9, PlatformOpenAI), ErrBillingServiceUnavailable)
			gateway.ConfirmOrdinaryQuotaDrain()
			require.Error(t, flusher.billing.FinishOrdinaryQuotaJournal(context.Background()))
			require.Error(t, VerifyBillingHandoffReceipts(directory, "blue", false))
		})
	}
}

func TestReleaseQuotaDirtyKeysStayPending(t *testing.T) {
	directory := t.TempDir()
	cache := &releaseQuotaCache{billingCacheMissStub: &billingCacheMissStub{}}
	cfg := &config.Config{}
	cfg.Database.UserPlatformQuotaFlusherEnabled = true
	gateway := &GatewayService{billingCacheService: &BillingCacheService{cfg: cfg, cache: cache}}
	cache.dirty.Store(1)
	require.ErrorContains(t, gateway.StartReleaseSettlements(directory, "blue", "first"), "reconciliation")
	cache.dirty.Store(0)
	require.ErrorContains(t, gateway.StartReleaseSettlements(directory, "blue", "second"), "reconciliation")
	require.ErrorContains(t, gateway.StartReleaseSettlements(directory, "green", "other"), "reconciliation")
	startTestLedger(t, gateway, t.TempDir(), "clean")
	dirty := &mockQuotaDirtyCache{}
	flusher := newTestFlusher(dirty, &mockQuotaSnapshotWriter{})
	flusher.enabled = true
	flusher.Start()
	flusher.flush()
	flusher.Stop()
	require.Zero(t, dirty.popCallIdx)
	require.False(t, flusher.started.Load())
	cache.dirty.Store(1)
	state := PendingReleaseSettlements()
	require.EqualValues(t, 1, state.PendingCacheWrites)
	require.EqualValues(t, 1, state.PendingDurable)
	require.EqualValues(t, 2, state.PendingSettlements)
	cache.dirty.Store(0)
	require.Nil(t, BeginReleaseRequest())
	state = PendingReleaseSettlements()
	require.True(t, state.Unavailable)
	require.False(t, state.SettlementVerified)
}

type releaseQuotaRepo struct {
	UserPlatformQuotaRepository
	entered chan struct{}
	resume  chan struct{}
	failure error
	calls   atomic.Int64
}

func (repo *releaseQuotaRepo) IncrementUsageWithReset(ctx context.Context, _ int64, _ string, _ float64, _ time.Time) error {
	if repo.calls.Add(1) == 1 {
		close(repo.entered)
	}
	select {
	case <-repo.resume:
		return repo.failure
	case <-ctx.Done():
		return ctx.Err()
	}
}

type appliedUsageRepo struct{ UsageBillingRepository }

func (appliedUsageRepo) Apply(context.Context, *UsageBillingCommand) (*UsageBillingApplyResult, error) {
	return &UsageBillingApplyResult{Applied: true}, nil
}

func TestReleaseQuotaWorkerOwnsDatabaseCommit(t *testing.T) {
	for _, failure := range []error{nil, context.DeadlineExceeded, ErrUserPlatformQuotaFKViolation} {
		t.Run(fmt.Sprint(failure), func(t *testing.T) {
			directory := t.TempDir()
			cfg := &config.Config{}
			cfg.Database.UserPlatformQuotaFlusherEnabled = true
			cache := &releaseQuotaCache{billingCacheMissStub: &billingCacheMissStub{}}
			quota := &releaseQuotaRepo{entered: make(chan struct{}), resume: make(chan struct{}), failure: failure}
			logs := &releaseLogRepo{}
			gateway := &GatewayService{cfg: cfg, billingCacheService: &BillingCacheService{cache: cache, cfg: cfg}, userPlatformQuotaRepo: quota, usageLogRepo: logs, usageBillingRepo: appliedUsageRepo{}}
			startTestLedger(t, gateway, directory, "first")
			result := make(chan error, 1)
			go func() {
				params := &postUsageBillingParams{User: &User{ID: 7}, APIKey: &APIKey{ID: 2}, Account: &Account{ID: 3}, Cost: &CostBreakdown{ActualCost: 1}, Platform: PlatformOpenAI}
				_, err := applyUsageBilling(context.Background(), "quota", &UsageLog{RequestID: "quota", APIKeyID: 2}, params, gateway.billingDeps(), gateway.usageBillingRepo)
				result <- err
			}()
			select {
			case <-quota.entered:
			case err := <-result:
				t.Fatalf("completed before quota write: %v", err)
			case <-time.After(10 * time.Second):
				t.Fatal("no quota write")
			}
			state := PendingReleaseSettlements()
			close(quota.resume)
			err := <-result
			require.False(t, state.SettlementVerified)
			require.EqualValues(t, 1, state.PendingDurable)
			require.ErrorIs(t, err, failure)
			require.Zero(t, cache.writes.Load())
			startTestLedger(t, gateway, directory, "second")
			require.EqualValues(t, 1, quota.calls.Load())
			require.Equal(t, failure == nil, PendingReleaseSettlements().SettlementVerified)
			require.Equal(t, failure == nil, logs.writes == 1)
		})
	}
}
