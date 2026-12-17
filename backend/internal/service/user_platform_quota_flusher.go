package service

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/pkg/logger"
	"github.com/google/uuid"
)

// quotaDirtyCache 是 flusher 依赖的窄接口（来自 BillingCache）。
type quotaDirtyCache interface {
	BatchGetUserPlatformQuotaCache(ctx context.Context, keys []UserPlatformQuotaKey) ([]*UserPlatformQuotaCacheEntry, error)
}

type quotaClaimCache interface {
	ClaimPlatformQuotaWrites(ctx context.Context, token string, limit int) ([]UserPlatformQuotaKey, error)
	FinishPlatformQuotaWrites(ctx context.Context, token string, keys []UserPlatformQuotaKey, requeue bool) error
}

// quotaSnapshotWriter 是 flusher 依赖的 DB 写入窄接口。
// 使用 service 层的 UserPlatformQuotaSnapshot，避免与 repository 包形成循环依赖；
// 实际实现由 repository adapter 在 B7 注入。
type quotaSnapshotWriter interface {
	BatchSnapshotUsage(ctx context.Context, snapshots []UserPlatformQuotaSnapshot, now time.Time) error
}

// FlusherMetrics 记录 flusher 运行时指标（原子量，零值可用）。
type FlusherMetrics struct {
	FlushSuccessTotal     atomic.Int64
	FlushErrorTotal       atomic.Int64
	FlushBatchSizeTotal   atomic.Int64
	FlushLatencyMsMax     atomic.Int64
	DirtyReaddTotal       atomic.Int64
	UnconfirmedTotal      atomic.Int64
	DirtyLostTotal        atomic.Int64
	FlushFKViolationTotal atomic.Int64
}

// flusherMaxBatchesPerTick 单次 tick 最多消费的批数，防止 tick 执行时间过长。
const flusherMaxBatchesPerTick = 16

// maxFlushBatchSize 限制单批行数,必须 ≤ repository.BatchSnapshotUsage 的 batchRows(6000),
// 以保证单次 flush 的 snapshots 仅生成一条 UPSERT(单事务原子)。两处需手动保持一致。
const maxFlushBatchSize = 6000

// defaultFlushBatchSize 是配置 flush_batch_size 非法(≤0)时的回退值。
const defaultFlushBatchSize = 1000

// UserPlatformQuotaUsageFlusher 将 Redis 脏集快照定期批量写入 DB。
// 不维护任何 delta/in-process 状态；每批读取 Redis 当前绝对值覆盖写入。
type UserPlatformQuotaUsageFlusher struct {
	cache       quotaDirtyCache
	quotaRepo   quotaSnapshotWriter
	timingWheel *TimingWheelService
	// enabled 对应 flusher_enabled 配置；false 时 Start() 不注册定时器。
	enabled      bool
	interval     time.Duration
	batchSize    int
	flushTimeout time.Duration
	metrics      *FlusherMetrics
	billing      *BillingCacheService
	flushMu      sync.Mutex
	started      atomic.Bool
	stopped      atomic.Bool
}

// NewUserPlatformQuotaUsageFlusher 创建 UserPlatformQuotaUsageFlusher。
// cache(BillingCache) 隐式满足 quotaDirtyCache；quotaRepo(UserPlatformQuotaRepository) 隐式满足 quotaSnapshotWriter。
func NewUserPlatformQuotaUsageFlusher(cfg *config.Config, cache BillingCache, quotaRepo UserPlatformQuotaRepository, tw *TimingWheelService) *UserPlatformQuotaUsageFlusher {
	batchSize := cfg.Database.UserPlatformQuotaFlushBatchSize
	if batchSize <= 0 {
		batchSize = defaultFlushBatchSize
	}
	if batchSize > maxFlushBatchSize {
		logger.LegacyPrintf("quota_flusher",
			"[QuotaFlusher] flush_batch_size %d 超过上限 %d,已 clamp(避免 BatchSnapshotUsage 多子批非原子)",
			cfg.Database.UserPlatformQuotaFlushBatchSize, maxFlushBatchSize)
		batchSize = maxFlushBatchSize
	}
	interval := time.Duration(cfg.Database.UserPlatformQuotaFlushIntervalMs) * time.Millisecond
	if interval <= 0 {
		logger.LegacyPrintf("quota_flusher", "[QuotaFlusher] flush_interval_ms %d 非法,回退 2000ms", cfg.Database.UserPlatformQuotaFlushIntervalMs)
		interval = 2 * time.Second
	}
	return &UserPlatformQuotaUsageFlusher{
		cache:        cache,
		quotaRepo:    quotaRepo,
		timingWheel:  tw,
		enabled:      cfg.Database.UserPlatformQuotaFlusherEnabled,
		interval:     interval,
		batchSize:    batchSize,
		flushTimeout: 3 * time.Second,
		metrics:      &FlusherMetrics{},
	}
}

// updateLatencyMax 用 CAS 单调更新最大延迟。
func (s *UserPlatformQuotaUsageFlusher) updateLatencyMax(ms int64) {
	for {
		old := s.metrics.FlushLatencyMsMax.Load()
		if ms <= old {
			return
		}
		if s.metrics.FlushLatencyMsMax.CompareAndSwap(old, ms) {
			return
		}
	}
}

func (s *UserPlatformQuotaUsageFlusher) unconfirmed(count int) {
	s.metrics.UnconfirmedTotal.Add(int64(count))
	if s.billing != nil {
		if journal := s.billing.ordinaryQuota.Load(); journal != nil {
			journal.failed.Store(true)
		}
	}
}

func (s *UserPlatformQuotaUsageFlusher) finishBatch(cache quotaClaimCache, token string, keys []UserPlatformQuotaKey, requeue bool) bool {
	ctx, cancel := context.WithTimeout(context.Background(), s.flushTimeout)
	defer cancel()
	if err := cache.FinishPlatformQuotaWrites(ctx, token, keys, requeue); err != nil {
		s.unconfirmed(len(keys))
		logger.LegacyPrintf("quota_flusher", "[QuotaFlusher] quota confirmation unavailable: %v", err)
		return false
	}
	if requeue {
		s.metrics.DirtyReaddTotal.Add(int64(len(keys)))
	}
	return true
}

func (s *UserPlatformQuotaUsageFlusher) flushOneBatch(parentCtx context.Context) bool {
	if releaseLedger.Load() != nil || backgroundReleaseActivation.gated() {
		return false
	}
	if s.billing != nil && s.billing.ordinaryQuota.Load() == nil {
		return false
	}
	cache, ok := s.cache.(quotaClaimCache)
	if !ok {
		s.metrics.FlushErrorTotal.Add(1)
		return false
	}
	ctx, cancel := context.WithTimeout(parentCtx, s.flushTimeout)
	defer cancel()
	token := uuid.NewString()
	keys, err := cache.ClaimPlatformQuotaWrites(ctx, token, s.batchSize)
	if err != nil {
		s.unconfirmed(0)
		s.metrics.FlushErrorTotal.Add(1)
		logger.LegacyPrintf("quota_flusher", "[QuotaFlusher] quota claim failed: %v", err)
		return false
	}
	if len(keys) == 0 {
		return false
	}
	entries, err := s.cache.BatchGetUserPlatformQuotaCache(ctx, keys)
	if err != nil || len(entries) != len(keys) {
		s.metrics.FlushErrorTotal.Add(1)
		s.finishBatch(cache, token, keys, true)
		return false
	}
	snapshots := make([]UserPlatformQuotaSnapshot, 0, len(keys))
	confirmed := make([]UserPlatformQuotaKey, 0, len(keys))
	for index, key := range keys {
		entry := entries[index]
		if entry == nil || entry.DailyWindowStart == nil || entry.WeeklyWindowStart == nil || entry.MonthlyWindowStart == nil {
			continue
		}
		confirmed = append(confirmed, key)
		snapshots = append(snapshots, UserPlatformQuotaSnapshot{
			UserID: key.UserID, Platform: key.Platform,
			DailyUsageUSD: entry.DailyUsageUSD, WeeklyUsageUSD: entry.WeeklyUsageUSD, MonthlyUsageUSD: entry.MonthlyUsageUSD,
			DailyWindowStart: *entry.DailyWindowStart, WeeklyWindowStart: *entry.WeeklyWindowStart, MonthlyWindowStart: *entry.MonthlyWindowStart,
		})
	}
	if missing := len(keys) - len(confirmed); missing != 0 {
		s.unconfirmed(missing)
		s.metrics.FlushErrorTotal.Add(1)
		logger.LegacyPrintf("quota_flusher", "[QuotaFlusher] incomplete snapshots require reconciliation: %d", missing)
	}
	if len(confirmed) == 0 {
		return false
	}
	start := time.Now()
	writeErr := s.quotaRepo.BatchSnapshotUsage(ctx, snapshots, start.UTC())
	s.updateLatencyMax(time.Since(start).Milliseconds())
	if writeErr != nil {
		s.metrics.FlushErrorTotal.Add(1)
		if errors.Is(writeErr, ErrUserPlatformQuotaFKViolation) {
			s.metrics.FlushFKViolationTotal.Add(1)
			s.finishBatch(cache, token, confirmed, true)
		} else {
			s.unconfirmed(len(confirmed))
		}
		logger.LegacyPrintf("quota_flusher", "[QuotaFlusher] BatchSnapshotUsage error: %v", writeErr)
		return false
	}
	if !s.finishBatch(cache, token, confirmed, false) {
		s.metrics.FlushErrorTotal.Add(1)
		return false
	}
	s.metrics.FlushSuccessTotal.Add(1)
	s.metrics.FlushBatchSizeTotal.Add(int64(len(snapshots)))
	return len(confirmed) == len(keys) && len(keys) == s.batchSize
}

// flush 执行一次完整的 flush，循环消费至脏集空或达到 maxBatchesPerTick。
func (s *UserPlatformQuotaUsageFlusher) flush() {
	if s == nil {
		return
	}
	parentCtx := context.Background()
	for b := 0; b < flusherMaxBatchesPerTick; b++ {
		if !s.flushOneBatch(parentCtx) {
			return
		}
	}
	// 连续消费满 flusherMaxBatchesPerTick 批仍未取空脏集:本 tick 主动让出,剩余积压留待下一 tick。
	// 记一条 log 便于 oncall 发现 distinct 活跃 key 远超 maxBatchesPerTick×batchSize(DB 镜像延迟上升);
	// 可配合 Redis SCARD billing:upq:dirty 观察脏集存量。
	logger.LegacyPrintf("quota_flusher",
		"[QuotaFlusher] 单 tick 达到 max batches 上限(%d × batchSize=%d),脏集仍非空,积压顺延至下一 tick",
		flusherMaxBatchesPerTick, s.batchSize)
}

// tick 是 TimingWheel 回调。若 flusher 已停止则直接返回。
func (s *UserPlatformQuotaUsageFlusher) tick() {
	if s == nil {
		return
	}
	s.flushMu.Lock()
	defer s.flushMu.Unlock()
	if s.stopped.Load() {
		return
	}
	s.flush()
}

// Start 注册定时 tick。flusher_enabled=false 时直接返回，不注册定时器。
func (s *UserPlatformQuotaUsageFlusher) Start() {
	if s == nil || !s.enabled || backgroundReleaseActivation.gated() || releaseLedger.Load() != nil || s.stopped.Load() || !s.started.CompareAndSwap(false, true) {
		return
	}
	s.timingWheel.ScheduleRecurring("deferred:platform_quota", s.interval, s.tick)
}

// Stop 停止 flusher：标记 stopped → Cancel 定时器 → 执行最后一次 flush。
func (s *UserPlatformQuotaUsageFlusher) Stop() {
	if s == nil || s.stopped.Swap(true) || !s.started.Load() {
		return
	}
	s.timingWheel.Cancel("deferred:platform_quota")
	s.flushMu.Lock()
	defer s.flushMu.Unlock()
	s.flush()
}
