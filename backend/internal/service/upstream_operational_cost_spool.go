package service

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const operationalCostSpoolInterval = 5 * time.Second

// Only request attribution, numeric usage, and price snapshots reach the spool.
// A completed entry becomes visible to the database worker by atomic rename.
func (r *operationalCostRecorder) persistPending(entry OperationalCostEntry) error {
	data, err := json.Marshal(entry)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(r.spool, 0700); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(r.spool, ".attempt-*")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	_, err = tmp.Write(data)
	if err == nil {
		err = tmp.Sync()
	}
	if closeErr := tmp.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	sum := sha256.Sum256([]byte(entry.AttemptID))
	return os.Rename(tmp.Name(), filepath.Join(r.spool, hex.EncodeToString(sum[:])+".json"))
}

func (r *operationalCostRecorder) insert(ctx context.Context, entry OperationalCostEntry) error {
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	return r.repo.InsertOperationalCost(ctx, entry)
}

func (r *operationalCostRecorder) replayPending(ctx context.Context) {
	if r.spool == "" {
		return
	}
	dir, err := os.Open(r.spool)
	if errors.Is(err, os.ErrNotExist) {
		return
	}
	if err != nil {
		slog.Error("operational_cost.spool_read_failed")
		return
	}
	defer dir.Close()
	for ctx.Err() == nil {
		files, err := dir.ReadDir(64)
		for _, file := range files {
			if ctx.Err() != nil {
				return
			}
			if !file.Type().IsRegular() || !strings.HasSuffix(file.Name(), ".json") {
				continue
			}
			path := filepath.Join(r.spool, file.Name())
			data, readErr := os.ReadFile(path)
			if errors.Is(readErr, os.ErrNotExist) {
				continue
			}
			var entry OperationalCostEntry
			if readErr != nil || json.Unmarshal(data, &entry) != nil || entry.AttemptID == "" {
				slog.Error("operational_cost.spool_entry_invalid", "file", file.Name())
				continue
			}
			if err := r.insert(ctx, entry); err != nil {
				if ctx.Err() == nil {
					slog.Error("operational_cost.write_failed", "attempt_id", entry.AttemptID, "source", entry.Source)
				}
				return
			}
			if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
				slog.Error("operational_cost.spool_remove_failed", "attempt_id", entry.AttemptID)
			}
		}
		if err != nil {
			if !errors.Is(err, io.EOF) {
				slog.Error("operational_cost.spool_read_failed")
			}
			return
		}
	}
}

func (r *operationalCostRecorder) writeLoop(ctx context.Context) {
	defer close(r.done)
	ticker := time.NewTicker(operationalCostSpoolInterval)
	defer ticker.Stop()
	r.replayPending(ctx)
	for {
		select {
		case <-ctx.Done():
			return
		case <-r.wake:
			r.replayPending(ctx)
		case <-ticker.C:
			r.replayPending(ctx)
		case entry, ok := <-r.pending:
			if !ok {
				return
			}
			r.retryMemoryEntry(ctx, entry)
		}
	}
}

func (r *operationalCostRecorder) retryMemoryEntry(ctx context.Context, entry OperationalCostEntry) {
	for _, delay := range [...]time.Duration{0, time.Second, 3 * time.Second, 10 * time.Second} {
		timer := time.NewTimer(delay)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
		if err := r.insert(ctx, entry); err == nil {
			return
		}
	}
	slog.Error("operational_cost.write_failed", "attempt_id", entry.AttemptID, "source", entry.Source)
}
