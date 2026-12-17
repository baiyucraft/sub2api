package repository

import (
	"context"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/Wei-Shaw/sub2api/internal/pkg/releasefile"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/redis/go-redis/v9"
)

const (
	billingModeKey       = "billing:writer-mode"
	billingModeFile      = ".sub2api-billing-mode"
	billingCandidateFile = ".sub2api-billing-candidate"
	toManaged            = "ordinary-to-managed"
	toOrdinary           = "managed-to-ordinary"
)

var billingInstancePattern = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,128}$`)

type BillingHandoffReceipt struct {
	Schema       int    `json:"schema"`
	Direction    string `json:"direction"`
	Digest       string `json:"reconciliation_sha256"`
	PendingQuota int64  `json:"pending_quota"`
	CacheCleared bool   `json:"cache_cleared"`
}

func validBillingDigest(digest string) bool {
	_, err := hex.DecodeString(digest)
	return err == nil && len(digest) == 64 && digest == strings.ToLower(digest)
}

func validBillingInstance(instance string) bool {
	return billingInstancePattern.MatchString(instance) && filepath.IsLocal(instance) && instance != "." && instance != ".legacy-quota"
}

func verifyBillingCandidate(path, previous, digest, instance string) error {
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) && previous != toManaged+":"+digest && previous != toOrdinary+":"+digest {
		return nil
	}
	if err != nil || !info.Mode().IsRegular() || info.Size() > 193 {
		return errors.New("missing or invalid billing candidate binding")
	}
	data, err := os.ReadFile(path)
	boundDigest, boundInstance, found := strings.Cut(string(data), ":")
	if err != nil || !found || !validBillingDigest(boundDigest) || !validBillingInstance(boundInstance) {
		return errors.New("invalid billing candidate binding")
	}
	if boundDigest == digest && boundInstance == instance {
		return nil
	}
	if boundDigest != digest && previous == toOrdinary+":"+boundDigest {
		return nil
	}
	return errors.New("conflicting billing candidate binding")
}

func billingMarker(directory string) (string, error) {
	path := filepath.Join(directory, billingModeFile)
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return "", nil
	}
	if err != nil || !info.Mode().IsRegular() || info.Size() > 128 {
		return "", errors.New("invalid billing mode file")
	}
	data, err := os.ReadFile(path)
	mode, digest, found := strings.Cut(string(data), ":")
	if err != nil || !found || (mode != toManaged && mode != toOrdinary) || !validBillingDigest(digest) {
		return "", errors.New("invalid billing mode marker")
	}
	return string(data), nil
}

func billingRedisMarker(ctx context.Context, client *redis.Client) (string, error) {
	marker, err := client.Get(ctx, billingModeKey).Result()
	if errors.Is(err, redis.Nil) {
		return "", nil
	}
	if err != nil || marker == "" {
		return "", errors.New("cannot verify Redis billing mode")
	}
	return marker, nil
}

func AcquireBillingWriter(ctx context.Context, directory string, client *redis.Client, managed bool) (*os.File, error) {
	tryLock := releasefile.TryLock
	if managed {
		tryLock = releasefile.TrySharedLock
	}
	lock, err := tryLock(filepath.Join(directory, billingModeFile+".lock"))
	if err != nil || lock == nil {
		return nil, errors.New("billing handoff in progress or writer lock unavailable")
	}
	marker, err := billingMarker(directory)
	remote, remoteErr := billingRedisMarker(ctx, client)
	if err != nil || remoteErr != nil || remote != marker || managed != strings.HasPrefix(marker, toManaged+":") {
		_ = lock.Close()
		return nil, errors.New("billing writer mode requires a verified handoff")
	}
	if !managed {
		if err := service.VerifyBillingHandoffReceipts(directory, "", false); err != nil {
			_ = lock.Close()
			return nil, err
		}
		if err := verifyNoLegacyQuota(ctx, client, directory, "legacy_quota"); err != nil {
			_ = lock.Close()
			return nil, err
		}
	}
	return lock, nil
}

func verifyNoLegacyQuota(ctx context.Context, client *redis.Client, directory, evidence string) error {
	cache := &billingCache{rdb: client}
	pending, err := cache.PendingPlatformQuotaWrites(ctx)
	if err != nil || pending == 0 {
		return err
	}
	root := filepath.Join(directory, ".sub2api-settlements")
	if err := os.MkdirAll(root, 0700); err != nil {
		return err
	}
	if err := releasefile.Write(filepath.Join(root, ".legacy-quota"), []byte(evidence)); err != nil {
		return err
	}
	return errors.New("quota claims require reconciliation")
}

func (cache *billingCache) VerifyManagedBilling(ctx context.Context, directory string) error {
	marker, err := billingMarker(directory)
	if err != nil || !strings.HasPrefix(marker, toManaged+":") {
		return errors.New("managed billing reconciliation missing")
	}
	remote, err := billingRedisMarker(ctx, cache.rdb)
	if err != nil || remote != marker {
		return errors.New("managed billing mode mismatch")
	}
	return nil
}

func BillingHandoff(ctx context.Context, directory string, client *redis.Client, direction, digest string) (*BillingHandoffReceipt, error) {
	instance := os.Getenv("SUB2API_BILLING_CANDIDATE_INSTANCE")
	neverStarted := os.Getenv("SUB2API_BILLING_CANDIDATE_NEVER_STARTED")
	if neverStarted == "0" {
		neverStarted = ""
	}
	if neverStarted != "" && (neverStarted != "1" || direction != toOrdinary) {
		return nil, errors.New("invalid billing rollback evidence")
	}
	if !filepath.IsAbs(directory) || (direction != toManaged && direction != toOrdinary) || !validBillingDigest(digest) || !validBillingInstance(instance) {
		return nil, errors.New("invalid billing handoff parameters")
	}
	lock, err := releasefile.TryLock(filepath.Join(directory, billingModeFile+".lock"))
	if err != nil || lock == nil {
		return nil, errors.New("billing writers still active or lock unavailable")
	}
	defer lock.Close()
	previous, err := billingMarker(directory)
	if err != nil {
		return nil, err
	}
	next := direction + ":" + digest
	remote, err := billingRedisMarker(ctx, client)
	forward := toManaged + ":" + digest
	interruptedForward := neverStarted == "1" && remote == forward && (previous == "" || strings.HasPrefix(previous, toOrdinary+":"))
	if err != nil || (remote != previous && remote != next && !interruptedForward) {
		return nil, errors.New("unexpected billing handoff source or proof")
	}
	if direction == toOrdinary && previous != forward && previous != next && !(neverStarted == "1" && (previous == "" || strings.HasPrefix(previous, toOrdinary+":"))) {
		return nil, errors.New("missing matching forward handoff")
	}
	if direction == toManaged && strings.HasPrefix(previous, toManaged+":") && previous != next {
		return nil, errors.New("conflicting billing handoff proof")
	}
	candidatePath := filepath.Join(directory, billingCandidateFile)
	if err := verifyBillingCandidate(candidatePath, previous, digest, instance); err != nil {
		return nil, err
	}
	if err := service.VerifyBillingHandoffReceipts(directory, instance, direction == toOrdinary && neverStarted == ""); err != nil {
		return nil, err
	}
	if err := verifyNoLegacyQuota(ctx, client, directory, digest); err != nil {
		return nil, err
	}
	if err := releasefile.Write(candidatePath, []byte(digest+":"+instance)); err != nil {
		return nil, err
	}
	if err := clearBillingCaches(ctx, client); err != nil {
		return nil, err
	}
	err = client.Eval(ctx, `
local current = redis.call("GET", KEYS[1]) or ""
if current ~= ARGV[1] or redis.call("SCARD", KEYS[2]) ~= 0 or redis.call("HLEN", KEYS[3]) ~= 0 then
    return redis.error_reply("billing handoff state changed")
end
return redis.call("SET", KEYS[1], ARGV[2])`, []string{billingModeKey, userPlatformQuotaDirtySetKey(), quotaFlushingKey}, remote, next).Err()
	if err != nil {
		return nil, err
	}
	if err := releasefile.Write(filepath.Join(directory, billingModeFile), []byte(next)); err != nil {
		return nil, err
	}
	return &BillingHandoffReceipt{Schema: 1, Direction: direction, Digest: digest, CacheCleared: true}, nil
}

func clearBillingCaches(ctx context.Context, client *redis.Client) error {
	for _, prefix := range []string{billingBalanceKeyPrefix, billingSubKeyPrefix, billingRateLimitKeyPrefix, "billing:user_platform_quota:"} {
		for pass := 0; pass < 2; pass++ {
			var cursor uint64
			for {
				keys, next, err := client.Scan(ctx, cursor, prefix+"*", 512).Result()
				if err != nil {
					return err
				}
				if len(keys) != 0 {
					if pass != 0 {
						return errors.New("billing cache writes still visible")
					}
					if err := client.Del(ctx, keys...).Err(); err != nil {
						return err
					}
				}
				cursor = next
				if cursor == 0 {
					break
				}
			}
		}
	}
	return nil
}
