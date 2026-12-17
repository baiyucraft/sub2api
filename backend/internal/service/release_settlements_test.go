//go:build unit

package service

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/stretchr/testify/require"
)

type releaseBillingRepo struct {
	UsageBillingRepository
	debits      int
	calls       int
	fingerprint string
}

type failedReservationCache struct{ *memInflightCache }

func (cache failedReservationCache) ReleaseInflightBalance(context.Context, int64, string) error {
	return context.DeadlineExceeded
}

func TestReleaseSettlementFailedReservationSurvivesBoot(t *testing.T) {
	directory := t.TempDir()
	gateway := &GatewayService{}
	startTestLedger(t, gateway, directory, "first")
	billing := newInflightSvc(t, failedReservationCache{newMemInflightCache(1)}, 60)
	billing.userRepo = &balanceLoadUserRepoStub{balance: 1}
	reservation, err := billing.ReserveInflight(context.Background(), &User{ID: 10}, nil, nil, 0.4)
	require.NoError(t, err)
	require.NotNil(t, reservation)
	reservation.HandlerDone()
	reservation.Release()
	startTestLedger(t, gateway, directory, "second")
	state := PendingReleaseSettlements()
	require.EqualValues(t, 1, state.PendingDurable)
	require.False(t, state.SettlementVerified)
	require.True(t, state.Unavailable)
	require.Nil(t, BeginReleaseRequest())
}

func TestReleaseSettlementGatewayRequiresCommittedBillingAndLog(t *testing.T) {
	directory := t.TempDir()
	logs := &openAIRecordUsageLogRepoStub{inserted: true}
	billing := &openAIRecordUsageBillingRepoStub{err: context.DeadlineExceeded}
	gateway := newGatewayRecordUsageServiceWithBillingRepoForTest(logs, billing, &openAIRecordUsageUserRepoStub{}, &openAIRecordUsageSubRepoStub{})
	startTestLedger(t, gateway, directory, "first")
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	input := &RecordUsageInput{Result: &ForwardResult{RequestID: "gateway-failed-billing", Usage: ClaudeUsage{InputTokens: 20, OutputTokens: 5}, Model: "claude-sonnet-4"}, APIKey: &APIKey{ID: 100}, User: &User{ID: 200}, Account: &Account{ID: 300}}
	require.ErrorIs(t, gateway.RecordUsage(ctx, input), context.DeadlineExceeded)
	require.EqualValues(t, 1, PendingReleaseSettlements().PendingDurable)
	require.Zero(t, logs.calls)
	require.NoError(t, billing.lastCtxErr)
	fingerprint := billing.lastCmd.RequestFingerprint
	billing.err = nil
	startTestLedger(t, gateway, directory, "second")
	require.Equal(t, fingerprint, billing.lastCmd.RequestFingerprint)
	require.Equal(t, 1, logs.calls)
	require.Positive(t, logs.lastLog.ActualCost)
	require.True(t, PendingReleaseSettlements().SettlementVerified)
}

func (repo *releaseBillingRepo) Apply(_ context.Context, cmd *UsageBillingCommand) (*UsageBillingApplyResult, error) {
	repo.calls++
	if repo.fingerprint == "" {
		repo.fingerprint = cmd.RequestFingerprint
		repo.debits++
		return nil, context.DeadlineExceeded
	}
	if repo.fingerprint != cmd.RequestFingerprint {
		return nil, ErrUsageBillingRequestConflict
	}
	return &UsageBillingApplyResult{Applied: false}, nil
}

type releaseLogRepo struct {
	UsageLogRepository
	fail   bool
	writes int
	cost   float64
}

func (repo *releaseLogRepo) Create(_ context.Context, log *UsageLog) (bool, error) {
	if repo.fail {
		return false, errors.New("log storage unavailable")
	}
	repo.writes++
	repo.cost = log.ActualCost
	return true, nil
}

func startTestLedger(t *testing.T, gateway *GatewayService, directory, boot string) *settlementJournal {
	t.Helper()
	if previous := releaseLedger.Swap(nil); previous != nil {
		require.NoError(t, previous.lock.Close())
	}
	require.NoError(t, gateway.StartReleaseSettlements(directory, "blue", boot))
	t.Cleanup(func() {
		if current := releaseLedger.Swap(nil); current != nil {
			require.NoError(t, current.lock.Close())
		}
	})
	return releaseLedger.Load()
}

func TestReleaseSettlementReplaysCommitAndFailedLog(t *testing.T) {
	directory := t.TempDir()
	repo := &releaseBillingRepo{}
	logs := &releaseLogRepo{fail: true}
	gateway := &GatewayService{usageBillingRepo: repo, usageLogRepo: logs, billingCacheService: &BillingCacheService{}}
	startTestLedger(t, gateway, directory, "one")
	pool := NewUsageRecordWorkerPoolWithOptions(UsageRecordWorkerPoolOptions{WorkerCount: 1, QueueSize: 1})
	pool.Stop()
	mode := pool.Submit(func(ctx context.Context) {
		params := &postUsageBillingParams{User: &User{ID: 1}, APIKey: &APIKey{ID: 2}, Account: &Account{ID: 3}, Cost: &CostBreakdown{ActualCost: 0.5}}
		_, err := applyUsageBilling(ctx, "unique", &UsageLog{RequestID: "unique", APIKeyID: 2, ActualCost: 0.5}, params, gateway.billingDeps(), repo)
		require.ErrorIs(t, err, context.DeadlineExceeded)
	})
	require.Equal(t, UsageRecordSubmitModeSync, mode)
	require.EqualValues(t, 1, PendingReleaseSettlements().PendingDurable)
	require.False(t, PendingReleaseSettlements().SettlementVerified)
	startTestLedger(t, gateway, directory, "two")
	require.Equal(t, 2, repo.calls)
	require.EqualValues(t, 1, PendingReleaseSettlements().PendingDurable)
	logs.fail = false
	ledger := startTestLedger(t, gateway, directory, "three")
	status := PendingReleaseSettlements()
	require.True(t, status.SettlementVerified)
	require.Zero(t, status.PendingDurable)
	require.Equal(t, 1, repo.debits)
	require.Equal(t, 2, repo.calls)
	require.Equal(t, 1, logs.writes)
	require.Equal(t, 0.5, logs.cost)
	require.Equal(t, "three", ledger.receipt.BootID)
	require.Equal(t, ledger.receipt.Accepted, ledger.receipt.Completed)
	path := filepath.Join(ledger.directory, "receipt.json")
	data, err := os.ReadFile(path)
	require.NoError(t, err)
	require.Equal(t, fmt.Sprintf("%x", sha256.Sum256(data)), status.ReceiptSHA256)
	require.NoError(t, os.WriteFile(path, []byte("{}"), 0600))
	require.False(t, PendingReleaseSettlements().SettlementVerified)
	require.NoError(t, releaseLedger.Swap(nil).lock.Close())
	_, err = openSettlementJournal(directory, "blue", "four")
	require.Error(t, err)
}

func TestReleaseSettlementPanicOverflowAndUnknownRestart(t *testing.T) {
	directory := t.TempDir()
	gateway := &GatewayService{}
	startTestLedger(t, gateway, directory, "first")
	pool := NewUsageRecordWorkerPoolWithOptions(UsageRecordWorkerPoolOptions{WorkerCount: 1, QueueSize: 1, OverflowPolicy: config.UsageRecordOverflowPolicyDrop})
	started, finish := make(chan struct{}), make(chan struct{})
	pool.Submit(func(context.Context) { close(started); <-finish })
	<-started
	pool.Submit(func(context.Context) { panic("usage task failed") })
	mode := pool.Submit(func(context.Context) {})
	close(finish)
	pool.Stop()
	require.Equal(t, UsageRecordSubmitModeSync, mode)
	_ = BeginReleaseRequest()
	startTestLedger(t, gateway, directory, "second")
	state := PendingReleaseSettlements()
	require.False(t, state.SettlementVerified)
	require.EqualValues(t, 4, state.PendingDurable)
	require.Nil(t, BeginReleaseRequest())
	require.Zero(t, releaseLedger.Load().receipt.Completed)
	require.Equal(t, state.PendingSettlements, state.PendingUsageTasks+state.PendingReservations+state.PendingCacheWrites+state.PendingDurable)
}

func TestReleaseSettlementsSurviveCanceledHandler(t *testing.T) {
	initial := PendingReleaseSettlements()
	cache := newMemInflightCache(1)
	billing := newInflightSvc(t, cache, 60)
	pool := NewUsageRecordWorkerPoolWithOptions(UsageRecordWorkerPoolOptions{WorkerCount: 1, QueueSize: 2})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	hold, err := billing.ReserveInflight(ctx, &User{ID: 7}, nil, nil, 0.4)
	require.NoError(t, err)
	require.NotNil(t, hold)
	done := hold.Acquire()
	finish := make(chan struct{})
	require.Equal(t, UsageRecordSubmitModeEnqueued, pool.Submit(func(taskCtx context.Context) {
		defer done()
		<-finish
		if taskCtx.Err() != nil {
			t.Error("worker inherited canceled request")
		}
	}))
	cancel()
	hold.HandlerDone()
	state := PendingReleaseSettlements()
	close(finish)
	pool.Stop()
	require.Equal(t, initial.PendingUsageTasks+1, state.PendingUsageTasks)
	require.Equal(t, initial.PendingReservations+1, state.PendingReservations)
	require.Equal(t, initial.PendingSettlements+2, state.PendingSettlements)
	noTask := pool.Submit(func(context.Context) { t.Error("unexpected task") })
	require.True(t, noTask.Dropped())
	require.Eventually(t, func() bool { return initial == PendingReleaseSettlements() }, time.Second, time.Millisecond)
}
