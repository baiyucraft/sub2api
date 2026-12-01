package admin

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/adminaccess"
	"github.com/gin-gonic/gin"
	"golang.org/x/sync/singleflight"
)

type snapshotCacheEntry struct {
	ETag        string
	Payload     any
	ExpiresAt   time.Time
	GeneratedAt time.Time
}

type snapshotCache struct {
	mu         sync.RWMutex
	ttl        time.Duration
	maxEntries int
	items      map[string]snapshotCacheEntry
	sf         singleflight.Group
	generation uint64
	reports    map[string]*reportSnapshotLoad
}

type reportSnapshotLoad struct {
	done  chan struct{}
	entry snapshotCacheEntry
	err   error
}

const (
	reportSnapshotFresh     = time.Minute
	reportSnapshotRetention = 15 * time.Minute
	reportSnapshotTimeout   = 20 * time.Second
)

var reportSnapshotBackground = make(chan struct{}, 2)
var errReportSnapshotInvalidated = errors.New("report snapshot invalidated during calculation")

func reportSnapshotMode(c *gin.Context) string {
	switch mode := c.Query("snapshot_mode"); mode {
	case "prefer", "refresh":
		return mode
	default:
		return ""
	}
}

func writeReportSnapshotHeaders(c *gin.Context, entry snapshotCacheEntry) {
	if !entry.GeneratedAt.IsZero() {
		c.Header("X-Snapshot-Generated-At", entry.GeneratedAt.UTC().Format(time.RFC3339Nano))
	}
}

// LoadReport retains the last successful result while a stale entry is refreshed.
// A caller may stop waiting without canceling the shared database operation.
func (c *snapshotCache) LoadReport(ctx context.Context, key, mode string, load func(context.Context) (any, error)) (snapshotCacheEntry, bool, error) {
	if principal := adminaccess.RestrictedFromContext(ctx); principal != nil {
		key = mustMarshalDashboardCacheKey([]any{key, principal.KeyID, principal.Policy})
	} else {
		key = mustMarshalDashboardCacheKey([]string{key})
	}
	if err := ctx.Err(); err != nil {
		return snapshotCacheEntry{}, false, err
	}
	c.mu.Lock()
	entry, found := c.items[key]
	generation := c.generation
	now := time.Now()
	stale := mode == "prefer" && found && now.Before(entry.ExpiresAt)
	if stale && now.Sub(entry.GeneratedAt) < reportSnapshotFresh {
		c.mu.Unlock()
		return entry, true, nil
	}
	pending := c.reports[key]
	if pending == nil {
		if stale {
			select {
			case reportSnapshotBackground <- struct{}{}:
			default:
				c.mu.Unlock()
				return entry, true, nil
			}
		}
		pending = &reportSnapshotLoad{done: make(chan struct{})}
		c.reports[key] = pending
		go c.loadReport(ctx, key, generation, pending, stale, load)
	}
	c.mu.Unlock()
	if stale {
		return entry, true, nil
	}
	select {
	case <-ctx.Done():
		return snapshotCacheEntry{}, false, ctx.Err()
	case <-pending.done:
		return pending.entry, false, pending.err
	}
}

func (c *snapshotCache) loadReport(ctx context.Context, key string, generation uint64, pending *reportSnapshotLoad, background bool, load func(context.Context) (any, error)) {
	if background {
		defer func() { <-reportSnapshotBackground }()
	}
	defer close(pending.done)
	queryCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), reportSnapshotTimeout)
	defer cancel()
	payload, err := load(queryCtx)
	if err == nil {
		err = queryCtx.Err()
	}
	var entry snapshotCacheEntry
	if err == nil {
		entry = c.newEntry(payload)
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.generation != generation {
		pending.err = errReportSnapshotInvalidated
		return
	}
	delete(c.reports, key)
	if err == nil {
		c.storeLocked(key, entry)
	}
	pending.entry, pending.err = entry, err
}

type snapshotCacheLoadResult struct {
	Entry snapshotCacheEntry
	Hit   bool
}

func newSnapshotCache(ttl time.Duration) *snapshotCache {
	return newBoundedSnapshotCache(ttl, 0)
}

func newBoundedSnapshotCache(ttl time.Duration, maxEntries int) *snapshotCache {
	if ttl <= 0 {
		ttl = 30 * time.Second
	}
	if maxEntries < 0 {
		maxEntries = 0
	}
	return &snapshotCache{
		ttl:        ttl,
		maxEntries: maxEntries,
		items:      make(map[string]snapshotCacheEntry),
		reports:    make(map[string]*reportSnapshotLoad),
	}
}

func (c *snapshotCache) Get(key string) (snapshotCacheEntry, bool) {
	if c == nil || key == "" {
		return snapshotCacheEntry{}, false
	}
	now := time.Now()

	c.mu.RLock()
	entry, ok := c.items[key]
	c.mu.RUnlock()
	if !ok {
		return snapshotCacheEntry{}, false
	}
	if now.After(entry.ExpiresAt) {
		c.mu.Lock()
		if current, exists := c.items[key]; exists && now.After(current.ExpiresAt) {
			delete(c.items, key)
		}
		c.mu.Unlock()
		return snapshotCacheEntry{}, false
	}
	return entry, true
}

func (c *snapshotCache) Set(key string, payload any) snapshotCacheEntry {
	if c == nil {
		return snapshotCacheEntry{}
	}
	entry := c.newEntry(payload)
	if key == "" {
		return entry
	}
	c.mu.Lock()
	c.storeLocked(key, entry)
	c.mu.Unlock()
	return entry
}

func (c *snapshotCache) newEntry(payload any) snapshotCacheEntry {
	now := time.Now()
	return snapshotCacheEntry{
		ETag: buildETagFromAny(payload), Payload: payload,
		GeneratedAt: now, ExpiresAt: now.Add(c.ttl),
	}
}

func (c *snapshotCache) storeLocked(key string, entry snapshotCacheEntry) {
	now := time.Now()
	for itemKey, item := range c.items {
		if now.After(item.ExpiresAt) {
			delete(c.items, itemKey)
		}
	}
	if c.maxEntries > 0 {
		if _, exists := c.items[key]; !exists && len(c.items) >= c.maxEntries {
			var oldestKey string
			var oldestExpiry time.Time
			for itemKey, item := range c.items {
				if oldestKey == "" || item.ExpiresAt.Before(oldestExpiry) || (item.ExpiresAt.Equal(oldestExpiry) && itemKey < oldestKey) {
					oldestKey = itemKey
					oldestExpiry = item.ExpiresAt
				}
			}
			delete(c.items, oldestKey)
		}
	}
	c.items[key] = entry
}

// Clear drops all in-process snapshots after a cross-cutting ledger mutation.
func (c *snapshotCache) Clear() {
	if c == nil {
		return
	}
	c.mu.Lock()
	c.generation++
	c.items = make(map[string]snapshotCacheEntry)
	c.reports = make(map[string]*reportSnapshotLoad)
	c.mu.Unlock()
}

func (c *snapshotCache) GetOrLoad(key string, load func() (any, error)) (snapshotCacheEntry, bool, error) {
	if load == nil {
		return snapshotCacheEntry{}, false, nil
	}
	if entry, ok := c.Get(key); ok {
		return entry, true, nil
	}
	if c == nil || key == "" {
		payload, err := load()
		if err != nil {
			return snapshotCacheEntry{}, false, err
		}
		return c.Set(key, payload), false, nil
	}

	c.mu.RLock()
	generation := c.generation
	c.mu.RUnlock()
	value, err, _ := c.sf.Do(strconv.FormatUint(generation, 10)+":"+key, func() (any, error) {
		if entry, ok := c.Get(key); ok {
			return snapshotCacheLoadResult{Entry: entry, Hit: true}, nil
		}
		payload, err := load()
		if err != nil {
			return nil, err
		}
		entry := c.newEntry(payload)
		c.mu.Lock()
		defer c.mu.Unlock()
		if c.generation != generation {
			return nil, errReportSnapshotInvalidated
		}
		c.storeLocked(key, entry)
		return snapshotCacheLoadResult{Entry: entry}, nil
	})
	if err != nil {
		return snapshotCacheEntry{}, false, err
	}
	result, ok := value.(snapshotCacheLoadResult)
	if !ok {
		return snapshotCacheEntry{}, false, nil
	}
	return result.Entry, result.Hit, nil
}

func buildETagFromAny(payload any) string {
	raw, err := json.Marshal(payload)
	if err != nil {
		return ""
	}
	sum := sha256.Sum256(raw)
	return "\"" + hex.EncodeToString(sum[:]) + "\""
}

func parseBoolQueryWithDefault(raw string, def bool) bool {
	value := strings.TrimSpace(strings.ToLower(raw))
	if value == "" {
		return def
	}
	switch value {
	case "1", "true", "yes", "on":
		return true
	case "0", "false", "no", "off":
		return false
	default:
		return def
	}
}
