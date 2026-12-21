package service

import (
	"context"
	"errors"
	"log/slog"
	"math/rand/v2"
	"strconv"
	"sync"
	"time"

	"github.com/alitto/pond/v2"
	"github.com/google/uuid"
)

const channelMonitorCheckLockKeyPrefix = "channel_monitor:check:"

// MonitorScheduler 调度器接口，供 ChannelMonitorService 在 CRUD 时回调，
// 用 setter 注入避免 service ↔ runner 的 wire 依赖环。
type MonitorScheduler interface {
	// Schedule 为指定监控创建（或重置）独立定时任务。
	// 当 m.Enabled=false 时等同于 Unschedule(m.ID)。
	Schedule(m *ChannelMonitor)
	// Unschedule 取消指定监控的定时任务（若存在）。
	Unschedule(id int64)
}

// monitorRunnerSvc 抽出 runner 实际依赖的两个 service 方法：
//   - 启动时加载 enabled monitor
//   - 每次 ticker 触发执行检测
//
// 用接口而非 *ChannelMonitorService 是为了让 runner 单元测试可注入轻量 stub，
// 避免依赖完整的 repo + encryptor 链路。生产实现 *ChannelMonitorService 自然满足。
type monitorRunnerSvc interface {
	ListEnabledMonitors(ctx context.Context) ([]*ChannelMonitor, error)
	RunCheck(ctx context.Context, id int64) ([]*CheckResult, error)
}

// ChannelMonitorRunner 渠道监控调度器。
//
// 设计：
//   - 每个 enabled monitor 对应一个独立 goroutine + ticker（按各自 IntervalSeconds）
//   - Start 时一次性加载所有 enabled monitor 并为每个建立任务
//   - Service 在 Create/Update/Delete 后通过 MonitorScheduler 接口回调，
//     即时重建/取消对应任务（无需轮询 DB）
//   - 实际 HTTP 检测交给 pond 池（容量 monitorWorkerConcurrency），
//     防止突发并发拖垮上游
//
// 历史清理与日聚合维护由 OpsCleanupService 的 cron 触发
// ChannelMonitorService.RunDailyMaintenance（复用 leader lock + heartbeat），
// 不在 runner 职责内。
type ChannelMonitorRunner struct {
	svc            monitorRunnerSvc
	settingService *SettingService

	pool         pond.Pool
	parentCtx    context.Context
	parentCancel context.CancelFunc

	mu      sync.Mutex
	tasks   map[int64]*scheduledMonitor
	wg      sync.WaitGroup
	started bool
	stopped bool
	// quiescing stops new submissions before the final cleanup drain begins.
	quiescing bool

	// 定时和管理员请求共同使用这组记录，已完成结果短期保留供轮询。
	inFlight   map[int64]*channelMonitorRun
	recentRuns map[string]*channelMonitorRun
	inFlightMu sync.Mutex

	// lockCache 在新旧 worker 切换或多副本部署间认领每轮检测，避免同一周期重复探测。
	lockCache  LeaderLockCache
	instanceID string
}

// scheduledMonitor 单个监控的运行时上下文。
type scheduledMonitor struct {
	id                  int64
	name                string
	interval            time.Duration
	jitter              time.Duration // 每轮 ± [0, jitter] 的均匀随机偏移；0 = 固定间隔
	initialDelay        time.Duration // 启动加载的存量监控首轮探测缓冲
	requiresPublicReady bool
	previousRunDone     <-chan struct{}
	ctx                 context.Context
	cancel              context.CancelFunc
	forceFirst          bool // 管理端新建/修改触发 Schedule 时首次探测不受跨实例认领限制
}

// nextDelay 计算下一次触发的等待时长：interval ± [0, jitter] 的均匀随机偏移。
// 校验链路已保证 interval - jitter >= monitorMinIntervalSeconds，
// 这里仍 clamp 一次下限，兜底数据库中违反约束的脏数据。
func (t *scheduledMonitor) nextDelay() time.Duration {
	if t.jitter <= 0 {
		return t.interval
	}
	offset := time.Duration(rand.Int64N(int64(2*t.jitter) + 1)) // [0, 2*jitter]
	d := t.interval - t.jitter + offset
	if floor := monitorMinIntervalSeconds * time.Second; d < floor {
		d = floor
	}
	return d
}

// claimTTL 比最短触发间隔略短，保证本实例下一轮不会被自己的锁挡住，而重叠期内其他实例会跳过本轮。
func (t *scheduledMonitor) claimTTL() time.Duration {
	minDelay := t.interval - t.jitter
	if floor := monitorMinIntervalSeconds * time.Second; minDelay < floor {
		minDelay = floor
	}
	return minDelay * 9 / 10
}

// NewChannelMonitorRunner 构造调度器。Start 在 wire 中调用一次。
// settingService 用于在每次 fire 前读取功能开关；传 nil 时视为总是启用（兼容测试）。
//
// pool 在构造时即建好：避免 Start 在 mu 内赋值、fire/Stop 在 mu 外读取的竞态隐患，
// 且 pond.NewPool 创建本身近似零开销，提前建池不会浪费资源。
func NewChannelMonitorRunner(svc *ChannelMonitorService, settingService *SettingService) *ChannelMonitorRunner {
	return newChannelMonitorRunner(svc, settingService)
}

// newChannelMonitorRunner 内部构造，接受最小化接口，便于单元测试注入 stub。
func newChannelMonitorRunner(svc monitorRunnerSvc, settingService *SettingService) *ChannelMonitorRunner {
	ctx, cancel := context.WithCancel(context.Background())
	return &ChannelMonitorRunner{
		svc:            svc,
		settingService: settingService,
		pool:           pond.NewPool(monitorWorkerConcurrency, pond.WithQueueSize(16)),
		parentCtx:      ctx,
		parentCancel:   cancel,
		tasks:          make(map[int64]*scheduledMonitor),
		inFlight:       make(map[int64]*channelMonitorRun),
		recentRuns:     make(map[string]*channelMonitorRun),
		instanceID:     uuid.NewString(),
	}
}

// SetLeaderLock 注入跨实例检测认领锁，须在 Start 之前调用；nil 时不做跨实例协调。
func (r *ChannelMonitorRunner) SetLeaderLock(lockCache LeaderLockCache) {
	if r == nil {
		return
	}
	r.lockCache = lockCache
}

// Start 加载所有 enabled monitor 并为每个建立独立定时任务。
// 调用方需保证只调一次（wire ProvideChannelMonitorRunner 内只调一次）。
func (r *ChannelMonitorRunner) Start() {
	if err := r.StartChecked(); err != nil {
		slog.Error("channel_monitor: load enabled monitors failed at startup", "error", err)
	}
}

// StartChecked starts the runner and returns the initial database load result.
// The release activation controller uses this acknowledgement before it marks
// a blue/green instance ready for the final route commit.
func (r *ChannelMonitorRunner) StartChecked() error {
	if r == nil || r.svc == nil {
		return nil
	}
	r.mu.Lock()
	if r.started || r.stopped {
		r.mu.Unlock()
		return nil
	}
	r.started = true
	r.mu.Unlock()

	ctx, cancel := context.WithTimeout(context.Background(), monitorStartupLoadTimeout)
	defer cancel()
	enabled, err := r.svc.ListEnabledMonitors(ctx)
	if err != nil {
		return err
	}
	for _, m := range enabled {
		r.schedule(m, monitorStartupProbeDelay, false)
	}
	slog.Info("channel_monitor: runner started", "scheduled_tasks", len(enabled))
	return nil
}

// Schedule 为指定监控创建（或重置）独立定时任务。
//   - m.Enabled=false 或 APIKeyDecryptFailed=true → 等同于 Unschedule(m.ID)
//   - 已存在的任务会先被取消再重建（适用于 IntervalSeconds 变更场景）
//   - 新任务立即触发首次检测，之后按 IntervalSeconds 周期触发
func (r *ChannelMonitorRunner) Schedule(m *ChannelMonitor) {
	r.schedule(m, 0, true)
}

// schedule 注册任务。initialDelay 仅用于启动时加载的存量监控；CRUD 调用传 0，
// 保持新建、编辑和启用后的立即探测语义。
func (r *ChannelMonitorRunner) schedule(m *ChannelMonitor, initialDelay time.Duration, forceFirst bool) {
	if r == nil || m == nil {
		return
	}
	if !m.Enabled || m.APIKeyDecryptFailed {
		r.Unschedule(m.ID)
		return
	}
	interval := time.Duration(m.IntervalSeconds) * time.Second
	if interval <= 0 {
		// Create/Update 已通过 validateInterval 校验区间，正常路径不可能到这里。
		// 真触发说明数据库中存在违反约束的数据或校验链路有 bug，记 Error 暴露问题。
		slog.Error("channel_monitor: skip schedule for invalid interval",
			"monitor_id", m.ID, "interval_seconds", m.IntervalSeconds)
		return
	}
	jitter := time.Duration(m.JitterSeconds) * time.Second
	if jitter < 0 {
		jitter = 0
	}

	r.mu.Lock()
	if r.stopped || r.quiescing {
		r.mu.Unlock()
		return
	}
	if !r.started {
		// Start 之前调用 Schedule 通常意味着 wire 顺序错乱：
		// 当前 wire 顺序是 SetScheduler → Start，CRUD 钩子最早也只能在请求到达时触发，
		// 此时 Start 早已完成。出现此分支时把 monitor 信息打出来便于排查，
		// 不入队、不缓存——交给运维通过重启或修复 wire 解决。
		r.mu.Unlock()
		slog.Warn("channel_monitor: schedule before runner started, skip",
			"monitor_id", m.ID, "name", m.Name)
		return
	}
	if existing, ok := r.tasks[m.ID]; ok {
		existing.cancel()
	}
	var previousRunDone <-chan struct{}
	r.inFlightMu.Lock()
	if active := r.inFlight[m.ID]; active != nil {
		active.cancel()
		previousRunDone = active.done
	}
	r.inFlightMu.Unlock()
	ctx, cancel := context.WithCancel(r.parentCtx)
	task := &scheduledMonitor{
		id:                  m.ID,
		name:                m.Name,
		interval:            interval,
		jitter:              jitter,
		initialDelay:        initialDelay,
		requiresPublicReady: m.CredentialMode == ChannelMonitorCredentialManagedLocal && defaultCheckMode(m.CheckMode) != MonitorCheckModeQuota,
		previousRunDone:     previousRunDone,
		ctx:                 ctx,
		cancel:              cancel,
		forceFirst:          forceFirst,
	}
	r.tasks[m.ID] = task
	r.wg.Add(1)
	r.mu.Unlock()

	go r.runScheduled(ctx, task)
}

// Quiesce cancels scheduled probes and prevents new submissions without waiting
// for workers. Stop remains responsible for the final goroutine/worker drain.
// It is safe to call multiple times and is intended for the pre-shutdown hook.
func (r *ChannelMonitorRunner) Quiesce() {
	if r == nil {
		return
	}
	r.mu.Lock()
	if r.stopped || r.quiescing {
		r.mu.Unlock()
		return
	}
	r.quiescing = true
	r.parentCancel()
	r.tasks = nil
	r.mu.Unlock()
}

// Unschedule 取消指定监控的定时任务（若存在）。
// 已经在执行中的检测会通过 ctx 取消信号传递。
func (r *ChannelMonitorRunner) Unschedule(id int64) {
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	task, ok := r.tasks[id]
	if ok {
		delete(r.tasks, id)
		task.cancel()
	}
	r.inFlightMu.Lock()
	defer r.inFlightMu.Unlock()
	if run := r.inFlight[id]; run != nil {
		run.cancel()
	}
}

// Stop 优雅停止：取消所有任务、关闭池。
func (r *ChannelMonitorRunner) Stop() {
	if r == nil {
		return
	}
	r.mu.Lock()
	if r.stopped {
		r.mu.Unlock()
		return
	}
	r.stopped = true
	r.quiescing = true
	r.parentCancel()
	r.tasks = nil
	r.mu.Unlock()

	r.wg.Wait()
	r.pool.StopAndWait()
}

// runScheduled 单个监控的循环：立即触发首次（满足"新建/启用即跑"），
// 之后按 interval ± jitter 周期触发；ctx 取消即退出。
// 用 timer 而非 ticker：jitter > 0 时每轮等待时长都需要重新随机化。
func (r *ChannelMonitorRunner) runScheduled(ctx context.Context, task *scheduledMonitor) {
	defer r.wg.Done()
	if task.previousRunDone != nil {
		select {
		case <-ctx.Done():
			return
		case <-task.previousRunDone:
		}
	}

	if task.initialDelay > 0 {
		timer := time.NewTimer(task.initialDelay)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
	}
	// 发布期间后台任务已经注册，本站入口通过验真后再占用 worker。
	if task.requiresPublicReady {
		if _, ready := channelMonitorManagedProbeDelay(task.id); !ready {
			slog.Info("channel_monitor.run_skipped", "monitor_id", task.id, "reason", "release_pending")
		}
	}
	for task.requiresPublicReady {
		delay, ready := channelMonitorManagedProbeDelay(task.id)
		if ready && delay <= 0 {
			break
		}
		if !ready {
			delay = time.Second
		}
		if !waitForProbeRetry(ctx, delay) {
			return
		}
	}
	r.fire(ctx, task, task.forceFirst)

	timer := time.NewTimer(task.nextDelay())
	defer timer.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-timer.C:
			r.fire(ctx, task, false)
			timer.Reset(task.nextDelay())
		}
	}
}

// fire 提交一次检测到 worker 池。功能开关关闭、已被其他实例认领（非 force）、
// 池满或重复在飞时跳过本次。
func (r *ChannelMonitorRunner) fire(ctx context.Context, task *scheduledMonitor, force bool) {
	if ctx == nil || ctx.Err() != nil {
		return
	}
	if r.settingService != nil {
		rt := r.settingService.GetChannelMonitorRuntime(ctx)
		if !rt.ActiveProbesAllowed() {
			return
		}
	}
	if claimed := r.claimCheck(ctx, task); !claimed && !force {
		slog.Debug("channel_monitor: skip, check claimed by another instance",
			"monitor_id", task.id, "name", task.name)
		return
	}
	run, existing, err := r.submitRun(ctx, task.id, task.name, "scheduled")
	if existing {
		slog.Info("channel_monitor.run_skipped", "monitor_id", task.id, "run_id", run.id, "reason", "in_flight")
	} else if errors.Is(err, ErrChannelMonitorWorkerBusy) {
		slog.Warn("channel_monitor.run_skipped", "monitor_id", task.id, "reason", "worker_busy")
	}
}

func (r *ChannelMonitorRunner) claimCheck(ctx context.Context, task *scheduledMonitor) bool {
	if r.lockCache == nil {
		return true
	}
	lockCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	key := channelMonitorCheckLockKeyPrefix + strconv.FormatInt(task.id, 10)
	ok, err := r.lockCache.TryAcquireLeaderLock(lockCtx, key, r.instanceID, task.claimTTL())
	if err != nil {
		slog.Debug("channel_monitor: claim failed, checking anyway",
			"monitor_id", task.id, "error", err)
		return true
	}
	return ok
}

func (r *ChannelMonitorRunner) submitRun(ctx context.Context, id int64, name, source string) (*channelMonitorRun, bool, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.stopped || r.quiescing || ctx.Err() != nil {
		return nil, false, ErrChannelMonitorWorkerBusy
	}
	if source == "manual" {
		ctx = r.parentCtx
		if task := r.tasks[id]; task != nil {
			ctx = task.ctx
		}
	}
	r.inFlightMu.Lock()
	defer r.inFlightMu.Unlock()
	if run := r.inFlight[id]; run != nil {
		return run, true, nil
	}
	runCtx, cancel := context.WithCancel(ctx)
	run := &channelMonitorRun{
		id: uuid.NewString(), monitorID: id, done: make(chan struct{}), cancel: cancel,
	}
	r.inFlight[id] = run
	if _, ok := r.pool.TrySubmit(func() { r.runOne(runCtx, run, name, source) }); !ok {
		delete(r.inFlight, id)
		cancel()
		return nil, false, ErrChannelMonitorWorkerBusy
	}
	return run, false, nil
}

func (r *ChannelMonitorRunner) runOne(taskCtx context.Context, run *channelMonitorRun, name, source string) {
	defer func() {
		if rec := recover(); rec != nil {
			run.err = ErrChannelMonitorRunFailed
			slog.Error("channel_monitor: runner panic",
				"monitor_id", run.monitorID, "name", name, "panic", rec)
		}
		r.finishRun(run)
	}()

	if run.err = taskCtx.Err(); run.err != nil {
		return
	}
	probeCtx := withChannelMonitorRunnerTaskContext(taskCtx, taskCtx)
	run.results, run.err = r.svc.RunCheck(probeCtx, run.monitorID)
	if run.err == nil {
		run.err = taskCtx.Err()
	}
	if run.err != nil {
		if errors.Is(run.err, ErrChannelMonitorAPIKeyDecryptFailed) {
			r.Unschedule(run.monitorID)
		}
		slog.Warn("channel_monitor: run check failed",
			"monitor_id", run.monitorID, "name", name, "error", run.err)
		return
	}
	slog.Info("channel_monitor.run_completed", "monitor_id", run.monitorID, "run_id", run.id, "source", source, "model_count", len(run.results))
}
