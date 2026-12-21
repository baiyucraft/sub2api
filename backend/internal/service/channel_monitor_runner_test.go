//go:build unit

package service

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

// stubMonitorSvc 实现 monitorRunnerSvc，用于隔离 runner 与真实 service/repo。
type stubMonitorSvc struct {
	enabled    []*ChannelMonitor
	runCount   atomic.Int64
	runCalled  chan int64 // 每次 RunCheck 触发时 push 一次（缓冲足够大避免阻塞）
	runErr     error
	listErr    error
	runHoldFor time.Duration // RunCheck 内额外阻塞的时长，用来测试 Stop 等待行为
	runCtx     chan context.Context
}

func (s *stubMonitorSvc) ListEnabledMonitors(_ context.Context) ([]*ChannelMonitor, error) {
	if s.listErr != nil {
		return nil, s.listErr
	}
	return s.enabled, nil
}

func (s *stubMonitorSvc) RunCheck(ctx context.Context, id int64) ([]*CheckResult, error) {
	s.runCount.Add(1)
	if s.runCalled != nil {
		select {
		case s.runCalled <- id:
		default:
		}
	}
	if s.runCtx != nil {
		select {
		case s.runCtx <- ctx:
		default:
		}
	}
	if s.runHoldFor > 0 {
		select {
		case <-time.After(s.runHoldFor):
		case <-ctx.Done():
		}
	}
	return nil, s.runErr
}

func newRunnerForTest(svc monitorRunnerSvc) *ChannelMonitorRunner {
	return newChannelMonitorRunner(svc, nil)
}

// 等待 condition 在 timeout 内变 true，否则 t.Fatalf。轮询 5ms 一次。
func waitFor(t *testing.T, timeout time.Duration, msg string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	if !cond() {
		t.Fatalf("waitFor timed out: %s", msg)
	}
}

func runnerTaskCount(r *ChannelMonitorRunner) int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return len(r.tasks)
}

func runnerTaskPtr(r *ChannelMonitorRunner, id int64) *scheduledMonitor {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.tasks[id]
}

// TestSchedule_AddsTaskAndFiresOnce 验证 Schedule 后立即触发一次首检测，并把任务记入 tasks 表。
func TestSchedule_AddsTaskAndFiresOnce(t *testing.T) {
	svc := &stubMonitorSvc{runCalled: make(chan int64, 4)}
	r := newRunnerForTest(svc)
	r.Start() // svc.enabled 为空，Start 立即完成

	r.Schedule(&ChannelMonitor{ID: 1, Name: "m1", Enabled: true, IntervalSeconds: 60})

	if got := runnerTaskCount(r); got != 1 {
		t.Fatalf("expected 1 scheduled task, got %d", got)
	}

	select {
	case id := <-svc.runCalled:
		if id != 1 {
			t.Fatalf("expected first fire for id=1, got %d", id)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("expected immediate first fire within 2s")
	}

	r.Stop()
}

// TestSchedule_ReplaceCancelsOldTask 验证对同一 id 二次 Schedule 会替换旧 task 实例。
// （旧 goroutine 通过 ctx 取消退出；这里以 task 指针不同 + Stop 不超时作为证据。）
func TestSchedule_ReplaceCancelsOldTask(t *testing.T) {
	svc := &stubMonitorSvc{runCalled: make(chan int64, 8)}
	r := newRunnerForTest(svc)
	r.Start()

	m := &ChannelMonitor{ID: 7, Name: "m7", Enabled: true, IntervalSeconds: 60}
	r.Schedule(m)
	first := runnerTaskPtr(r, 7)
	if first == nil {
		t.Fatal("first schedule did not register task")
	}

	r.Schedule(m)
	second := runnerTaskPtr(r, 7)
	if second == nil {
		t.Fatal("second schedule did not register task")
	}
	if first == second {
		t.Fatal("re-Schedule should create a new scheduledMonitor instance")
	}

	stoppedWithin(t, r, 3*time.Second)
}

// TestUnschedule_RemovesTask 验证 Unschedule 删除 task 并使对应 goroutine 退出。
func TestUnschedule_RemovesTask(t *testing.T) {
	svc := &stubMonitorSvc{runCalled: make(chan int64, 4)}
	r := newRunnerForTest(svc)
	r.Start()

	r.Schedule(&ChannelMonitor{ID: 3, Enabled: true, IntervalSeconds: 60})
	waitFor(t, time.Second, "task registered", func() bool { return runnerTaskCount(r) == 1 })

	r.Unschedule(3)
	if got := runnerTaskCount(r); got != 0 {
		t.Fatalf("expected tasks empty after Unschedule, got %d", got)
	}

	stoppedWithin(t, r, 3*time.Second)
}

func TestUnschedule_CancelsInFlightRunCheckContext(t *testing.T) {
	svc := &stubMonitorSvc{runCalled: make(chan int64, 1), runCtx: make(chan context.Context, 1)}
	r := newRunnerForTest(svc)
	r.Start()
	r.Schedule(&ChannelMonitor{ID: 31, Enabled: true, IntervalSeconds: 60})

	select {
	case <-svc.runCalled:
	case <-time.After(2 * time.Second):
		t.Fatal("first fire never happened")
	}
	var runCtx context.Context
	select {
	case runCtx = <-svc.runCtx:
	case <-time.After(2 * time.Second):
		t.Fatal("RunCheck context was not captured")
	}
	r.Unschedule(31)
	select {
	case <-runCtx.Done():
	case <-time.After(2 * time.Second):
		t.Fatal("unschedule did not cancel the in-flight RunCheck context")
	}

	stoppedWithin(t, r, 3*time.Second)
}

func TestFire_CancelledTaskDoesNotSubmitWorker(t *testing.T) {
	svc := &stubMonitorSvc{runCalled: make(chan int64, 1)}
	r := newRunnerForTest(svc)
	r.Start()
	taskCtx, cancel := context.WithCancel(context.Background())
	task := &scheduledMonitor{id: 32, name: "cancelled", interval: time.Minute, cancel: cancel}
	cancel()
	r.fire(taskCtx, task, false)
	select {
	case id := <-svc.runCalled:
		t.Fatalf("cancelled task submitted RunCheck for id=%d", id)
	case <-time.After(100 * time.Millisecond):
	}
	r.Stop()
}

// TestSchedule_DisabledRedirectsToUnschedule 验证 Enabled=false 等同于 Unschedule。
func TestSchedule_DisabledRedirectsToUnschedule(t *testing.T) {
	svc := &stubMonitorSvc{runCalled: make(chan int64, 4)}
	r := newRunnerForTest(svc)
	r.Start()

	r.Schedule(&ChannelMonitor{ID: 9, Enabled: true, IntervalSeconds: 60})
	waitFor(t, time.Second, "task registered", func() bool { return runnerTaskCount(r) == 1 })

	r.Schedule(&ChannelMonitor{ID: 9, Enabled: false, IntervalSeconds: 60})
	if got := runnerTaskCount(r); got != 0 {
		t.Fatalf("expected tasks empty after disabled re-Schedule, got %d", got)
	}

	stoppedWithin(t, r, 3*time.Second)
}

func TestSchedule_DecryptFailedRedirectsToUnschedule(t *testing.T) {
	svc := &stubMonitorSvc{runCalled: make(chan int64, 4)}
	r := newRunnerForTest(svc)
	r.Start()

	r.Schedule(&ChannelMonitor{ID: 10, Enabled: true, IntervalSeconds: 60})
	waitFor(t, time.Second, "task registered", func() bool { return runnerTaskCount(r) == 1 })

	r.Schedule(&ChannelMonitor{ID: 10, Enabled: true, IntervalSeconds: 60, APIKeyDecryptFailed: true})
	if got := runnerTaskCount(r); got != 0 {
		t.Fatalf("expected tasks empty after decrypt-failed re-Schedule, got %d", got)
	}

	stoppedWithin(t, r, 3*time.Second)
}

func TestSchedule_RepairedAPIKeyCanBeScheduled(t *testing.T) {
	svc := &stubMonitorSvc{runCalled: make(chan int64, 1)}
	r := newRunnerForTest(svc)
	r.Start()

	r.Schedule(&ChannelMonitor{ID: 11, Enabled: true, IntervalSeconds: 60, APIKeyDecryptFailed: true})
	if got := runnerTaskCount(r); got != 0 {
		t.Fatalf("expected no task for decrypt-failed monitor, got %d", got)
	}

	r.Schedule(&ChannelMonitor{ID: 11, Enabled: true, IntervalSeconds: 60, APIKey: "replacement-key"})
	if got := runnerTaskCount(r); got != 1 {
		t.Fatalf("expected repaired monitor to be scheduled, got %d tasks", got)
	}
	select {
	case id := <-svc.runCalled:
		if id != 11 {
			t.Fatalf("expected repaired monitor id=11 to fire, got %d", id)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("expected repaired monitor to fire immediately")
	}

	stoppedWithin(t, r, 3*time.Second)
}

func TestRunOne_DecryptFailureUnschedulesTask(t *testing.T) {
	svc := &stubMonitorSvc{
		runCalled: make(chan int64, 1),
		runErr:    ErrChannelMonitorAPIKeyDecryptFailed,
	}
	r := newRunnerForTest(svc)
	r.Start()

	r.Schedule(&ChannelMonitor{ID: 12, Enabled: true, IntervalSeconds: 60})
	select {
	case id := <-svc.runCalled:
		if id != 12 {
			t.Fatalf("expected failing monitor id=12 to fire, got %d", id)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("expected failing monitor to fire immediately")
	}
	waitFor(t, time.Second, "decrypt-failed task unscheduled", func() bool { return runnerTaskCount(r) == 0 })

	stoppedWithin(t, r, 3*time.Second)
}

// TestSchedule_InvalidIntervalSkipped 验证 IntervalSeconds<=0 不会注册任务（防御性检查）。
func TestSchedule_InvalidIntervalSkipped(t *testing.T) {
	svc := &stubMonitorSvc{}
	r := newRunnerForTest(svc)
	r.Start()

	r.Schedule(&ChannelMonitor{ID: 1, Enabled: true, IntervalSeconds: 0})
	if got := runnerTaskCount(r); got != 0 {
		t.Fatalf("expected no task for invalid interval, got %d", got)
	}
	r.Stop()
}

// TestSchedule_BeforeStartIsNoOp 验证 Start 之前调用 Schedule 不会注册任务。
func TestSchedule_BeforeStartIsNoOp(t *testing.T) {
	svc := &stubMonitorSvc{}
	r := newRunnerForTest(svc)
	// 故意不调用 Start

	r.Schedule(&ChannelMonitor{ID: 1, Enabled: true, IntervalSeconds: 60})
	if got := runnerTaskCount(r); got != 0 {
		t.Fatalf("expected no task before Start, got %d", got)
	}
	r.Stop()
}

// TestStart_LoadsAllEnabledMonitors 验证 Start 会为 ListEnabledMonitors 返回的每条记录建立任务。
func TestStart_LoadsAllEnabledMonitors(t *testing.T) {
	svc := &stubMonitorSvc{
		enabled: []*ChannelMonitor{
			{ID: 1, Enabled: true, IntervalSeconds: 60},
			{ID: 2, Enabled: true, IntervalSeconds: 60},
			{ID: 3, Enabled: true, IntervalSeconds: 60},
		},
	}
	r := newRunnerForTest(svc)
	r.Start()
	waitFor(t, 2*time.Second, "all 3 tasks scheduled", func() bool { return runnerTaskCount(r) == 3 })

	stoppedWithin(t, r, 3*time.Second)
}

func TestStart_SkipsDecryptFailedMonitor(t *testing.T) {
	svc := &stubMonitorSvc{
		enabled: []*ChannelMonitor{
			{ID: 4, Enabled: true, IntervalSeconds: 60, APIKeyDecryptFailed: true},
		},
	}
	r := newRunnerForTest(svc)
	r.Start()

	if got := runnerTaskCount(r); got != 0 {
		t.Fatalf("expected no task for decrypt-failed startup monitor, got %d", got)
	}
	if got := svc.runCount.Load(); got != 0 {
		t.Fatalf("expected decrypt-failed startup monitor not to run, got %d calls", got)
	}

	stoppedWithin(t, r, 3*time.Second)
}

// TestStop_DrainsAllGoroutines 验证 Stop 会等待所有调度 goroutine 退出（无游离）。
func TestStop_DrainsAllGoroutines(t *testing.T) {
	svc := &stubMonitorSvc{}
	r := newRunnerForTest(svc)
	r.Start()

	for id := int64(1); id <= 5; id++ {
		r.Schedule(&ChannelMonitor{ID: id, Enabled: true, IntervalSeconds: 60})
	}
	waitFor(t, 2*time.Second, "5 tasks scheduled", func() bool { return runnerTaskCount(r) == 5 })

	stoppedWithin(t, r, 3*time.Second)
}

// TestStop_CancelsInFlightCheck 验证 Stop 会取消正在执行的 RunCheck，
// 让其尽快退出而不是把停机时间拖到探测超时。
func TestStop_CancelsInFlightCheck(t *testing.T) {
	svc := &stubMonitorSvc{
		runCalled:  make(chan int64, 1),
		runHoldFor: 200 * time.Millisecond,
	}
	r := newRunnerForTest(svc)
	r.Start()
	r.Schedule(&ChannelMonitor{ID: 1, Enabled: true, IntervalSeconds: 60})

	select {
	case <-svc.runCalled:
	case <-time.After(2 * time.Second):
		t.Fatal("first fire never happened")
	}

	start := time.Now()
	stoppedWithin(t, r, 3*time.Second)
	elapsed := time.Since(start)
	// Stop 取消 task context 后，stub 应立即从 runHoldFor 等待中退出。
	if elapsed >= 200*time.Millisecond {
		t.Fatalf("Stop did not cancel in-flight check promptly (%v)", elapsed)
	}
}

// TestQuiesce_CancelsInFlightAndBlocksNewProbes 验证停机前静默阶段不等待 worker，
// 但会取消在途任务并拒绝新的调度提交。
func TestQuiesce_CancelsInFlightAndBlocksNewProbes(t *testing.T) {
	svc := &stubMonitorSvc{
		runCalled:  make(chan int64, 2),
		runCtx:     make(chan context.Context, 1),
		runHoldFor: 5 * time.Second,
	}
	r := newRunnerForTest(svc)
	r.Start()
	r.Schedule(&ChannelMonitor{ID: 41, Enabled: true, IntervalSeconds: 60})

	select {
	case <-svc.runCalled:
	case <-time.After(2 * time.Second):
		t.Fatal("first fire never happened")
	}
	var runCtx context.Context
	select {
	case runCtx = <-svc.runCtx:
	case <-time.After(2 * time.Second):
		t.Fatal("RunCheck context was not captured")
	}

	before := svc.runCount.Load()
	start := time.Now()
	r.Quiesce()
	if elapsed := time.Since(start); elapsed > 250*time.Millisecond {
		t.Fatalf("Quiesce must be non-blocking, took %v", elapsed)
	}
	select {
	case <-runCtx.Done():
	case <-time.After(2 * time.Second):
		t.Fatal("Quiesce did not cancel in-flight RunCheck")
	}

	r.Schedule(&ChannelMonitor{ID: 42, Enabled: true, IntervalSeconds: 60})
	time.Sleep(100 * time.Millisecond)
	if got := svc.runCount.Load(); got != before {
		t.Fatalf("quiesced runner submitted a new probe: before=%d after=%d", before, got)
	}
	r.Stop()
}

// TestStart_DefersInitialProbe 验证启动加载的存量监控不会在 HTTP 服务尚未稳定时立即探测。
func TestStart_DefersInitialProbe(t *testing.T) {
	svc := &stubMonitorSvc{
		enabled:   []*ChannelMonitor{{ID: 43, Enabled: true, IntervalSeconds: 60}},
		runCalled: make(chan int64, 1),
	}
	r := newRunnerForTest(svc)
	r.Start()
	select {
	case id := <-svc.runCalled:
		t.Fatalf("startup probe fired too early for id=%d", id)
	case <-time.After(100 * time.Millisecond):
	}
	r.Stop()
}

func TestInFlight_ManualJoinsScheduledRun(t *testing.T) {
	svc := &stubMonitorSvc{runHoldFor: time.Hour}
	r := newRunnerForTest(svc)
	t.Cleanup(r.Stop)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	scheduled, existing, err := r.submitRun(ctx, 42, "test", "scheduled")
	if err != nil || existing {
		t.Fatalf("schedule existing=%v err=%v", existing, err)
	}
	manual, existing, err := r.submitRun(ctx, 42, "test", "manual")
	if err != nil || !existing || manual != scheduled {
		t.Fatalf("manual run did not join the scheduled run, existing=%v err=%v", existing, err)
	}
	if _, err := r.getRun(43, scheduled.id); err == nil {
		t.Fatal("run ID matched another monitor")
	}
	cancel()
	select {
	case <-scheduled.done:
	case <-time.After(time.Second):
		t.Fatal("cancelled run did not finish")
	}
	status, err := r.getRun(42, scheduled.id)
	if err != nil || status.Status != "failed" {
		t.Fatalf("cancelled run status=%+v err=%v", status, err)
	}
	next, existing, err := r.submitRun(context.Background(), 42, "test", "manual")
	if err != nil || existing || next == scheduled {
		t.Fatalf("finished run blocked a new run, existing=%v err=%v", existing, err)
	}
}

func TestChannelMonitorRunnerWaitsForPublicReleaseReadiness(t *testing.T) {
	marker := filepath.Join(t.TempDir(), "public-ready")
	gate := &channelMonitorReleaseReadiness
	previousFile, previousID, previousReadyAt := gate.readyFile, gate.instanceID, gate.readyAt
	gate.readyFile, gate.instanceID, gate.readyAt = marker, "candidate", time.Time{}
	t.Cleanup(func() {
		gate.readyFile, gate.instanceID, gate.readyAt = previousFile, previousID, previousReadyAt
	})

	svc := &stubMonitorSvc{runCalled: make(chan int64, 2)}
	runner := newRunnerForTest(svc)
	defer runner.Stop()
	runner.Start()
	managed := &ChannelMonitor{ID: 3, Enabled: true, IntervalSeconds: 60, CredentialMode: ChannelMonitorCredentialManagedLocal}
	runner.Schedule(managed)
	runner.Schedule(&ChannelMonitor{ID: 4, Enabled: true, IntervalSeconds: 60})
	select {
	case id := <-svc.runCalled:
		require.Equal(t, int64(4), id)
	case <-time.After(3 * time.Second):
		t.Fatal("manual credential monitor was blocked by public readiness")
	}
	require.ErrorIs(t, checkChannelMonitorReleaseReady(managed), ErrChannelMonitorReleasePending)
	require.Empty(t, svc.runCalled)

	require.NoError(t, os.WriteFile(marker, []byte("candidate\n"), 0600))
	readyAt := time.Now().Add(-time.Minute)
	require.NoError(t, os.Chtimes(marker, readyAt, readyAt))
	select {
	case id := <-svc.runCalled:
		require.Equal(t, int64(3), id)
	case <-time.After(6 * time.Second):
		t.Fatal("managed monitor stayed blocked after public readiness")
	}
	require.NoError(t, checkChannelMonitorReleaseReady(managed))
}

func TestChannelMonitorRunnerRejectsWorkWhenQueueIsFull(t *testing.T) {
	svc := &stubMonitorSvc{runHoldFor: time.Hour}
	runner := newRunnerForTest(svc)
	defer runner.Stop()
	ctx := context.Background()
	var fullID int64
	for id := int64(1); id <= 100; id++ {
		_, _, err := runner.submitRun(ctx, id, "test", "manual")
		if errors.Is(err, ErrChannelMonitorWorkerBusy) {
			fullID = id
			break
		}
		require.NoError(t, err)
	}
	require.Positive(t, fullID)
	runner.inFlightMu.Lock()
	_, leaked := runner.inFlight[fullID]
	runner.inFlightMu.Unlock()
	require.False(t, leaked)
	_, existing, err := runner.submitRun(ctx, 1, "test", "manual")
	require.NoError(t, err)
	require.True(t, existing)
}

// stoppedWithin 在 timeout 内并行调用 Stop，超时则 Fatal。验证 Stop 不会阻塞。
func stoppedWithin(t *testing.T, r *ChannelMonitorRunner, timeout time.Duration) {
	t.Helper()
	done := make(chan struct{})
	var once sync.Once
	go func() {
		r.Stop()
		once.Do(func() { close(done) })
	}()
	select {
	case <-done:
	case <-time.After(timeout):
		t.Fatalf("Stop did not return within %s — leaked goroutine?", timeout)
	}
}
