package service

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/releasefile"
	"github.com/google/uuid"
)

var pendingUsageTasks atomic.Int64
var pendingCacheWrites atomic.Int64
var pendingReservations atomic.Int64
var releaseLedger atomic.Pointer[settlementJournal]

type ReleaseSettlements struct {
	PendingSettlements  int64  `json:"pending_settlements"`
	PendingUsageTasks   int64  `json:"pending_usage_tasks"`
	PendingCacheWrites  int64  `json:"pending_cache_writes"`
	PendingReservations int64  `json:"pending_reservations"`
	PendingDurable      int64  `json:"pending_durable"`
	SettlementVerified  bool   `json:"settlement_verified"`
	Unavailable         bool   `json:"-"`
	ReceiptSHA256       string `json:"settlement_receipt_sha256"`
}

func PendingReleaseSettlements() ReleaseSettlements {
	state := ReleaseSettlements{
		PendingUsageTasks:   pendingUsageTasks.Load(),
		PendingCacheWrites:  pendingCacheWrites.Load(),
		PendingReservations: pendingReservations.Load(),
	}
	if journal := releaseLedger.Load(); journal != nil {
		journal.inspect(&state)
	}
	state.PendingSettlements = state.PendingUsageTasks + state.PendingCacheWrites + state.PendingReservations + state.PendingDurable
	return state
}

type settlementReceipt struct {
	Schema     int               `json:"schema"`
	InstanceID string            `json:"instance_id"`
	BootID     string            `json:"boot_id"`
	Accepted   int64             `json:"accepted"`
	Completed  int64             `json:"completed"`
	Pending    int64             `json:"pending_durable"`
	Jobs       map[string]string `json:"jobs"`
}

type dirtyQuotaReader interface {
	PendingPlatformQuotaWrites(context.Context) (int64, error)
}

const ordinaryQuotaMarker = ".sub2api-ordinary-quota-active"

type ordinaryQuotaJournal struct {
	mu        sync.RWMutex
	directory string
	boot      string
	drained   atomic.Bool
	closed    bool
	failed    atomic.Bool
}

func (gateway *GatewayService) StartOrdinaryQuotaJournal(dataDir string) error {
	if gateway.billingCacheService == nil || releaseLedger.Load() != nil {
		return errors.New("invalid ordinary quota writer")
	}
	root := filepath.Join(dataDir, ".sub2api-settlements")
	if err := os.MkdirAll(root, 0700); err != nil {
		return err
	}
	if err := VerifyBillingHandoffReceipts(dataDir, "", false); err != nil {
		return err
	}
	journal := &ordinaryQuotaJournal{directory: root, boot: uuid.NewString()}
	if err := releasefile.Write(filepath.Join(dataDir, ordinaryQuotaMarker), []byte(journal.boot)); err != nil {
		return err
	}
	gateway.billingCacheService.ordinaryQuota.Store(journal)
	return nil
}

func (gateway *GatewayService) ConfirmOrdinaryQuotaDrain() {
	if journal := gateway.billingCacheService.ordinaryQuota.Load(); journal != nil {
		journal.drained.Store(true)
	}
}

func (billing *BillingCacheService) FinishOrdinaryQuotaJournal(ctx context.Context) error {
	journal := billing.ordinaryQuota.Load()
	if journal == nil {
		return nil
	}
	journal.mu.Lock()
	defer journal.mu.Unlock()
	journal.closed = true
	if !journal.drained.Load() || journal.failed.Load() || pendingUsageTasks.Load() != 0 {
		return errors.New("ordinary quota shutdown incomplete, reconciliation required")
	}
	reader, ok := billing.cache.(dirtyQuotaReader)
	if !ok {
		return errors.New("cannot verify ordinary quota writes")
	}
	if pending, err := reader.PendingPlatformQuotaWrites(ctx); err != nil || pending != 0 {
		return errors.New("unconfirmed ordinary quota writes require reconciliation")
	}
	dataDir := filepath.Dir(journal.directory)
	path := filepath.Join(dataDir, ordinaryQuotaMarker)
	boot, err := readSettlementFile(path)
	if err != nil || string(boot) != journal.boot {
		return errors.New("ordinary quota writer identity changed")
	}
	if info, err := os.Lstat(journal.directory); err != nil || !info.IsDir() {
		return errors.New("missing ordinary quota history")
	}
	if err := verifySettlementHistory(dataDir, "", false); err != nil {
		return err
	}
	return os.Remove(path)
}

func (journal *ordinaryQuotaJournal) track(requestID string, keyID, userID int64, platform string, cost float64, apply func() (bool, error)) (bool, error) {
	journal.mu.RLock()
	defer journal.mu.RUnlock()
	confirmed := false
	defer func() {
		if !confirmed {
			journal.failed.Store(true)
		}
	}()
	if journal.closed || journal.failed.Load() {
		return false, ErrBillingServiceUnavailable
	}
	boot, err := readSettlementFile(filepath.Join(filepath.Dir(journal.directory), ordinaryQuotaMarker))
	if err != nil || string(boot) != journal.boot {
		return false, errors.New("ordinary quota writer identity changed")
	}
	path := filepath.Join(journal.directory, ".quota-"+uuid.NewString())
	data := fmt.Appendf(nil, "%s %q %d %d %q %g", journal.boot, requestID, keyID, userID, platform, cost)
	if err := releasefile.Write(path, data); err != nil {
		return false, err
	}
	applied, err := apply()
	if err == nil {
		err = os.Remove(path)
	}
	confirmed = err == nil
	return applied, err
}

type settlementJournal struct {
	mu              sync.Mutex
	directory       string
	lock            *os.File
	receipt         settlementReceipt
	saved           []byte
	failed          bool
	recoveryBlocked bool
	quotaWrites     dirtyQuotaReader
}

type settlementTicket struct {
	journal *settlementJournal
	id      string
}

type usageTaskKey struct{}

type usageTaskState struct {
	ticket    *settlementTicket
	delegated atomic.Bool
}

func openSettlementJournal(dataDir, instance, boot string) (*settlementJournal, error) {
	if !filepath.IsLocal(instance) || filepath.Base(instance) != instance || instance == "." || boot == "" {
		return nil, errors.New("invalid settlement identity")
	}
	root := filepath.Join(dataDir, ".sub2api-settlements")
	if err := os.MkdirAll(root, 0700); err != nil {
		return nil, err
	}
	directory := filepath.Join(root, instance)
	if info, err := os.Lstat(root); err != nil || !info.IsDir() {
		return nil, os.ErrInvalid
	}
	_, previousLock := os.Lstat(directory + ".lock")
	lock, err := acquireReleaseLock(directory + ".lock")
	if err != nil || lock == nil {
		return nil, errors.New("settlement journal lock unavailable")
	}
	journal := &settlementJournal{directory: directory, lock: lock}
	ok := false
	defer func() {
		if !ok {
			_ = lock.Close()
		}
	}()
	if err := os.Mkdir(directory, 0700); err == nil {
		if !os.IsNotExist(previousLock) {
			return nil, errors.New("missing prior settlement directory")
		}
		journal.receipt = settlementReceipt{Schema: 1, InstanceID: instance, Jobs: map[string]string{}}
	} else {
		info, statErr := os.Lstat(directory)
		if !os.IsExist(err) || statErr != nil || !info.IsDir() {
			return nil, err
		}
		if err := journal.load(instance); err != nil {
			return nil, err
		}
	}
	journal.receipt.BootID = boot
	if err := journal.save(); err != nil {
		return nil, err
	}
	ok = true
	return journal, nil
}

func (journal *settlementJournal) load(instance string) error {
	prior, err := readSettlementFile(filepath.Join(journal.directory, "receipt.json"))
	if err != nil {
		return err
	}
	receipt := &journal.receipt
	if json.Unmarshal(prior, receipt) != nil || receipt.Schema != 1 || receipt.InstanceID != instance || receipt.BootID == "" || receipt.Jobs == nil || receipt.Completed < 0 || receipt.Accepted < receipt.Completed || receipt.Accepted-receipt.Completed != receipt.Pending || receipt.Pending != int64(len(receipt.Jobs)) {
		return errors.New("invalid previous settlement receipt")
	}
	canonical, err := json.Marshal(receipt)
	if err != nil || !bytes.Equal(canonical, prior) {
		return errors.New("noncanonical settlement receipt")
	}
	journal.saved = prior
	return journal.verifyPayloads()
}

func (journal *settlementJournal) verifyPayloads() error {
	files, err := os.ReadDir(journal.directory)
	if err != nil {
		return err
	}
	expected := make(map[string]string)
	for id, marker := range journal.receipt.Jobs {
		if uuid.Validate(id) != nil {
			return errors.New("invalid settlement job ID")
		}
		phase, digest, found := strings.Cut(marker, ":")
		if found && (phase == "apply" || phase == "quota" || phase == "log" || phase == "done") {
			if _, err := hex.DecodeString(digest); err != nil || len(digest) != sha256.Size*2 {
				return errors.New("invalid settlement digest")
			}
			expected[id+".json"] = digest
		}
	}
	for _, file := range files {
		name := file.Name()
		if name == "receipt.json" {
			continue
		}
		digest, ok := expected[name]
		if !ok {
			return errors.New("unaccounted settlement file")
		}
		payload, err := readSettlementFile(filepath.Join(journal.directory, name))
		if err != nil || fmt.Sprintf("%x", sha256.Sum256(payload)) != digest {
			return errors.New("invalid settlement file")
		}
		delete(expected, name)
	}
	for name := range expected {
		if !strings.HasPrefix(journal.receipt.Jobs[strings.TrimSuffix(name, ".json")], "done:") {
			return errors.New("missing settlement file")
		}
	}
	return nil
}

func readSettlementFile(path string) ([]byte, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, os.ErrInvalid
	}
	return os.ReadFile(path)
}

func acquireReleaseLock(path string) (*os.File, error) {
	return releasefile.TryLock(path)
}

func (journal *settlementJournal) save() error {
	if journal.failed {
		return errors.New("settlement journal unavailable")
	}
	if journal.saved != nil {
		prior, err := readSettlementFile(filepath.Join(journal.directory, "receipt.json"))
		if err != nil || !bytes.Equal(prior, journal.saved) {
			journal.failed = true
			return errors.New("settlement receipt changed on disk")
		}
	}
	journal.receipt.Pending = int64(len(journal.receipt.Jobs))
	data, err := json.Marshal(journal.receipt)
	if err == nil {
		err = releasefile.Write(filepath.Join(journal.directory, "receipt.json"), data)
	}
	if err != nil {
		journal.failed = true
		slog.Error("billing.settlement_journal_failed", "error", err)
		return err
	}
	journal.saved = data
	return nil
}

func (journal *settlementJournal) inspect(state *ReleaseSettlements) {
	if err := journal.checkQuotaWrites(); err != nil {
		state.PendingCacheWrites++
		state.Unavailable = true
	}
	journal.mu.Lock()
	defer journal.mu.Unlock()
	state.PendingDurable = int64(len(journal.receipt.Jobs))
	state.Unavailable = state.Unavailable || journal.recoveryBlocked
	data, err := readSettlementFile(filepath.Join(journal.directory, "receipt.json"))
	if journal.failed || err != nil || !bytes.Equal(data, journal.saved) || (state.PendingDurable == 0 && journal.verifyPayloads() != nil) {
		journal.failed = true
		state.Unavailable = true
		state.PendingDurable++
		return
	}
	state.ReceiptSHA256 = fmt.Sprintf("%x", sha256.Sum256(data))
	state.SettlementVerified = state.PendingDurable == 0 && state.PendingCacheWrites == 0 && state.PendingReservations == 0 && state.PendingUsageTasks == 0 && journal.receipt.Accepted == journal.receipt.Completed
}

func (journal *settlementJournal) checkQuotaWrites() error {
	if err := verifyOrdinaryQuotaStopped(filepath.Dir(filepath.Dir(journal.directory))); err != nil {
		return err
	}
	if _, err := os.Lstat(journal.quotaFence()); !errors.Is(err, os.ErrNotExist) {
		return errors.New("legacy platform quota writes require reconciliation")
	}
	journal.mu.Lock()
	for _, marker := range journal.receipt.Jobs {
		if marker == "legacy_quota" {
			journal.mu.Unlock()
			return errors.New("legacy platform quota writes require reconciliation")
		}
	}
	journal.mu.Unlock()
	if journal.quotaWrites == nil {
		return nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if guard, ok := journal.quotaWrites.(interface {
		VerifyManagedBilling(context.Context, string) error
	}); ok {
		if err := guard.VerifyManagedBilling(ctx, filepath.Dir(filepath.Dir(journal.directory))); err != nil {
			return err
		}
	}
	count, err := journal.quotaWrites.PendingPlatformQuotaWrites(ctx)
	if err != nil {
		return err
	}
	if count != 0 {
		journal.mu.Lock()
		defer journal.mu.Unlock()
		for _, marker := range journal.receipt.Jobs {
			if marker == "legacy_quota" {
				return errors.New("legacy platform quota writes require reconciliation")
			}
		}
		journal.receipt.Accepted++
		journal.receipt.Jobs[uuid.NewString()] = "legacy_quota"
		if err := errors.Join(releasefile.Write(journal.quotaFence(), []byte("legacy_quota")), journal.save()); err != nil {
			journal.failed = true
			return err
		}
		return errors.New("legacy platform quota writes require reconciliation")
	}
	return nil
}

func (journal *settlementJournal) quotaFence() string {
	return filepath.Join(filepath.Dir(journal.directory), ".legacy-quota")
}

func verifyOrdinaryQuotaStopped(dataDir string) error {
	if _, err := os.Lstat(filepath.Join(dataDir, ordinaryQuotaMarker)); !errors.Is(err, os.ErrNotExist) {
		return errors.New("ordinary quota writer has no verified clean shutdown")
	}
	return nil
}

func VerifyBillingHandoffReceipts(dataDir, candidate string, requireHistory bool) error {
	if err := verifyOrdinaryQuotaStopped(dataDir); err != nil {
		return err
	}
	return verifySettlementHistory(dataDir, candidate, requireHistory)
}

func verifySettlementHistory(dataDir, candidate string, requireHistory bool) error {
	root := filepath.Join(dataDir, ".sub2api-settlements")
	info, err := os.Lstat(root)
	if errors.Is(err, os.ErrNotExist) && !requireHistory {
		return nil
	}
	if err != nil || !info.IsDir() {
		return errors.New("missing settlement history")
	}
	entries, err := os.ReadDir(root)
	if err != nil {
		return err
	}
	var candidateFound bool
	for _, entry := range entries {
		name := entry.Name()
		if !entry.IsDir() {
			instance, lock := strings.CutSuffix(name, ".lock")
			info, err := os.Lstat(filepath.Join(root, instance))
			if !lock || !entry.Type().IsRegular() || instance == "" || err != nil || !info.IsDir() {
				return errors.New("unreconciled settlement history")
			}
			continue
		}
		journal := &settlementJournal{directory: filepath.Join(root, name)}
		lock, err := os.Lstat(journal.directory + ".lock")
		if err != nil || !lock.Mode().IsRegular() || journal.load(name) != nil || journal.receipt.Pending != 0 {
			return errors.New("billing handoff requires a verified empty settlement receipt for every instance")
		}
		if name == candidate {
			candidateFound = true
		}
	}
	if candidateFound != requireHistory {
		return errors.New("settlement history contradicts candidate startup evidence")
	}
	return nil
}

func beginSettlement(kind string) (*settlementTicket, error) {
	journal := releaseLedger.Load()
	if journal == nil {
		return nil, nil
	}
	if kind == "request" {
		if err := journal.checkQuotaWrites(); err != nil {
			return nil, err
		}
	}
	journal.mu.Lock()
	defer journal.mu.Unlock()
	if journal.failed || journal.recoveryBlocked {
		return nil, errors.New("settlement journal unavailable")
	}
	ticket := &settlementTicket{journal: journal, id: uuid.NewString()}
	journal.receipt.Accepted++
	journal.receipt.Jobs[ticket.id] = kind
	if err := journal.save(); err != nil {
		return nil, err
	}
	return ticket, nil
}

func (ticket *settlementTicket) finish() error {
	if ticket == nil {
		return nil
	}
	journal := ticket.journal
	journal.mu.Lock()
	defer journal.mu.Unlock()
	marker, exists := journal.receipt.Jobs[ticket.id]
	if journal.failed {
		return errors.New("settlement journal unavailable")
	}
	if !exists {
		return nil
	}
	if strings.HasPrefix(marker, "log:") {
		marker = "done:" + strings.TrimPrefix(marker, "log:")
		journal.receipt.Jobs[ticket.id] = marker
		if err := journal.save(); err != nil {
			return err
		}
	}
	if strings.HasPrefix(marker, "done:") {
		if err := os.Remove(filepath.Join(journal.directory, ticket.id+".json")); err != nil && !os.IsNotExist(err) {
			return err
		}
	}
	delete(journal.receipt.Jobs, ticket.id)
	journal.receipt.Completed++
	return journal.save()
}

func BeginReleaseRequest() func() {
	ticket, err := beginSettlement("request")
	if err != nil {
		return nil
	}
	return func() { _ = ticket.finish() }
}

func usageTaskFrom(ctx context.Context) *usageTaskState {
	if ctx == nil {
		return nil
	}
	state, _ := ctx.Value(usageTaskKey{}).(*usageTaskState)
	return state
}
