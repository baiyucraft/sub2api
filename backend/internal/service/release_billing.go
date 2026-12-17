package service

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"path/filepath"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/releasefile"
	"github.com/google/uuid"
)

type releaseUsageIntent struct {
	Created      time.Time
	Command      *UsageBillingCommand
	Log          UsageLog
	Platform     string
	PlatformCost float64
}

func (gateway *GatewayService) StartReleaseSettlements(directory, instance, boot string) error {
	journal, err := openSettlementJournal(directory, instance, boot)
	if err != nil {
		return err
	}
	if billing := gateway.billingCacheService; billing != nil {
		journal.quotaWrites, _ = billing.cache.(dirtyQuotaReader)
		if journal.quotaWrites == nil && billing.cfg != nil && billing.cfg.Database.UserPlatformQuotaFlusherEnabled {
			_ = journal.lock.Close()
			return errors.New("cannot verify legacy platform quota writes")
		}
	}
	if err := journal.checkQuotaWrites(); err != nil {
		_ = journal.lock.Close()
		return err
	}
	for id, marker := range journal.receipt.Jobs {
		ticket := &settlementTicket{journal: journal, id: id}
		if err := ticket.recoverUsage(marker, gateway.billingDeps(), gateway.usageBillingRepo); err != nil {
			slog.Error("billing.recovery_pending", "id", id, "error", err)
		}
	}
	journal.recoveryBlocked = len(journal.receipt.Jobs) != 0
	releaseLedger.Store(journal)
	return nil
}

func (ticket *settlementTicket) recoverUsage(marker string, deps *billingDeps, repo UsageBillingRepository) error {
	phase, digest, found := strings.Cut(marker, ":")
	if found && phase == "done" {
		return ticket.finish()
	}
	if !found || (phase != "apply" && phase != "log") || uuid.Validate(ticket.id) != nil {
		return errors.New("unknown settlement outcome")
	}
	payload, err := readSettlementFile(filepath.Join(ticket.journal.directory, ticket.id+".json"))
	if err != nil || fmt.Sprintf("%x", sha256.Sum256(payload)) != digest {
		return errors.New("invalid settlement payload")
	}
	var intent releaseUsageIntent
	if err := json.Unmarshal(payload, &intent); err != nil {
		return err
	}
	if age := time.Since(intent.Created); age < 0 || age >= 24*time.Hour {
		return errors.New("outside automatic settlement replay window")
	}
	_, err = ticket.applyIntent(context.Background(), &intent, phase, digest, deps, repo, nil)
	return err
}

func (ticket *settlementTicket) stage(marker string) error {
	journal := ticket.journal
	journal.mu.Lock()
	defer journal.mu.Unlock()
	if _, ok := journal.receipt.Jobs[ticket.id]; !ok {
		return errors.New("missing settlement job")
	}
	journal.receipt.Jobs[ticket.id] = marker
	return journal.save()
}

func settleReleaseUsage(ctx context.Context, cmd *UsageBillingCommand, log *UsageLog, params *postUsageBillingParams, deps *billingDeps, repo UsageBillingRepository) (bool, error) {
	var ticket *settlementTicket
	if state := usageTaskFrom(ctx); state != nil && state.delegated.CompareAndSwap(false, true) {
		ticket = state.ticket
	} else {
		var err error
		ticket, err = beginSettlement("usage")
		if err != nil {
			return false, err
		}
	}
	if ticket == nil || log == nil || strings.TrimSpace(log.RequestID) == "" || deps == nil || (params != nil) != (cmd != nil) {
		return false, errors.New("incomplete billing intent")
	}
	intent := &releaseUsageIntent{Created: time.Now().UTC(), Command: cmd, Log: *log}
	intent.Log.User, intent.Log.APIKey, intent.Log.Account, intent.Log.Group, intent.Log.Subscription = nil, nil, nil, nil, nil
	phase := "log"
	if cmd != nil {
		phase = "apply"
		if !params.SimpleModeKeyRateLimitOnly && !params.IsSubscriptionBill && params.Platform != "" && params.quotaMeterCost() > 0 && deps.userPlatformQuotaRepo != nil && deps.billingCacheService != nil {
			quotaCtx, cancel := detachedBillingContext(ctx)
			if deps.billingCacheService.HasUserPlatformQuotaLimit(quotaCtx, cmd.UserID, params.Platform) {
				intent.Platform, intent.PlatformCost = params.Platform, params.quotaMeterCost()
			}
			cancel()
		}
	}
	payload, err := json.Marshal(intent)
	if err != nil {
		return false, err
	}
	if err := releasefile.Write(filepath.Join(ticket.journal.directory, ticket.id+".json"), payload); err != nil {
		return false, err
	}
	digest := fmt.Sprintf("%x", sha256.Sum256(payload))
	if err := ticket.stage(phase + ":" + digest); err != nil {
		return false, err
	}
	return ticket.applyIntent(ctx, intent, phase, digest, deps, repo, params)
}

func (ticket *settlementTicket) applyIntent(ctx context.Context, intent *releaseUsageIntent, phase, digest string, deps *billingDeps, repo UsageBillingRepository, params *postUsageBillingParams) (bool, error) {
	cmd := intent.Command
	applied := false
	if phase == "apply" {
		if cmd == nil || repo == nil || cmd.RequestID == "" || cmd.RequestID != intent.Log.RequestID || cmd.APIKeyID != intent.Log.APIKeyID || cmd.RequestFingerprint == "" {
			return false, errors.New("unverifiable billing command")
		}
		applyCtx, cancel := detachedBillingContext(ctx)
		result, err := repo.Apply(applyCtx, cmd)
		cancel()
		if err != nil {
			return false, err
		}
		if result == nil {
			return false, errors.New("missing billing result")
		}
		applied = result.Applied
		if intent.Platform != "" {
			if !applied && params == nil {
				return false, errors.New("platform quota outcome unknown")
			}
			if applied {
				if err := ticket.stage("quota:" + digest); err != nil {
					return true, err
				}
				if deps.billingCacheService == nil || deps.userPlatformQuotaRepo == nil {
					return true, errors.New("platform quota dependencies unavailable")
				}
				if err := persistPostUsagePlatformQuota(ctx, deps.userPlatformQuotaRepo, cmd.UserID, intent.Platform, intent.PlatformCost); err != nil {
					return true, err
				}
			}
		}
		if err := ticket.stage("log:" + digest); err != nil {
			return applied, err
		}
		if params != nil && applied {
			if invalidator, ok := params.APIKeyService.(apiKeyAuthCacheInvalidator); result.APIKeyQuotaExhausted && ok && params.APIKey.Key != "" {
				authCtx, cancel := detachedBillingContext(ctx)
				invalidator.InvalidateAuthCacheByKey(authCtx, params.APIKey.Key)
				cancel()
			}
			if deps.balanceNotifyService != nil && !params.SimpleModeKeyRateLimitOnly {
				params.DeductionKey = balanceNotifyDeductionKey(cmd.APIKeyID, cmd.RequestID)
				deps.balanceNotifyService.submitUsageNotifications(params, deps, result)
			}
		}
	}
	if cmd != nil {
		if deps.deferredService != nil {
			deps.deferredService.ScheduleLastUsedUpdate(cmd.AccountID)
		}
		if err := intent.refreshCaches(ctx, deps.billingCacheService); err != nil {
			return applied, err
		}
	}
	if deps.usageLogRepo == nil {
		return applied, errors.New("missing usage log repository")
	}
	logCtx, cancel := detachedBillingContext(ctx)
	defer cancel()
	if _, err := deps.usageLogRepo.Create(logCtx, &intent.Log); err != nil {
		return applied, err
	}
	return applied, ticket.finish()
}

func (intent *releaseUsageIntent) refreshCaches(ctx context.Context, billing *BillingCacheService) error {
	if billing == nil {
		return errors.New("billing cache unavailable")
	}
	pendingCacheWrites.Add(1)
	defer pendingCacheWrites.Add(-1)
	cacheCtx, cancel := detachedBillingContext(ctx)
	defer cancel()
	cmd := intent.Command
	var failure error
	if cmd.BalanceCost > 0 {
		failure = billing.InvalidateUserBalance(cacheCtx, cmd.UserID)
	}
	if cmd.SubscriptionCost > 0 {
		if intent.Log.GroupID == nil {
			return errors.New("missing subscription group")
		}
		failure = errors.Join(failure, billing.InvalidateSubscription(cacheCtx, cmd.UserID, *intent.Log.GroupID))
	}
	if cmd.APIKeyRateLimitCost > 0 {
		failure = errors.Join(failure, billing.InvalidateAPIKeyRateLimit(cacheCtx, cmd.APIKeyID))
	}
	if intent.Platform != "" && billing.cache != nil {
		failure = errors.Join(failure, billing.cache.DeleteUserPlatformQuotaCache(cacheCtx, cmd.UserID, intent.Platform))
	}
	return failure
}
