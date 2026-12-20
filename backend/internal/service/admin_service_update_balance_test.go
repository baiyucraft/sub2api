//go:build unit

package service

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

type balanceUserRepoStub struct {
	*userRepoStub
	adjustErr error
	// changes 记录每次原子余额变更，顺序与调用顺序一致。
	changes []BalanceChange
}

func (s *balanceUserRepoStub) AdjustBalance(ctx context.Context, id int64, delta float64) (BalanceChange, error) {
	return s.apply(func(current float64) float64 { return current + delta })
}

func (s *balanceUserRepoStub) SetBalance(ctx context.Context, id int64, value float64) (BalanceChange, error) {
	return s.apply(func(float64) float64 { return value })
}

func (s *balanceUserRepoStub) apply(next func(current float64) float64) (BalanceChange, error) {
	if s.adjustErr != nil {
		return BalanceChange{}, s.adjustErr
	}
	if s.userRepoStub == nil || s.userRepoStub.user == nil {
		return BalanceChange{}, ErrUserNotFound
	}
	change := BalanceChange{Old: s.userRepoStub.user.Balance}
	change.New = next(change.Old)
	if change.New < 0 {
		return change, ErrBalanceNegative
	}
	s.userRepoStub.user.Balance = change.New
	s.changes = append(s.changes, change)
	return change, nil
}

type balanceRedeemRepoStub struct {
	*redeemRepoStub
	created []*RedeemCode
}

func (s *balanceRedeemRepoStub) Create(ctx context.Context, code *RedeemCode) error {
	if code == nil {
		return nil
	}
	clone := *code
	s.created = append(s.created, &clone)
	return nil
}

type authCacheInvalidatorStub struct {
	userIDs  []int64
	groupIDs []int64
	keys     []string
}

type adminRechargeAffiliateAccruerStub struct {
	calls  []adminRechargeAffiliateAccrual
	rebate float64
	err    error
}

type adminRechargeAffiliateAccrual struct {
	userID int64
	amount float64
}

type activityAdminRechargeRecorderStub struct {
	calls []activityAdminRechargeRecord
}

type activityAdminRechargeRecord struct {
	userID int64
	amount float64
}

type walletLedgerWriterStub struct {
	entries []WalletLedgerEntry
	err     error
}

func (s *walletLedgerWriterStub) Write(_ context.Context, entry WalletLedgerEntry) error {
	if s.err != nil {
		return s.err
	}
	s.entries = append(s.entries, entry)
	return nil
}

func (s *activityAdminRechargeRecorderStub) RecordAdminRecharge(_ context.Context, userID int64, amount float64, _ string, _ time.Time) error {
	s.calls = append(s.calls, activityAdminRechargeRecord{userID: userID, amount: amount})
	return nil
}

func (s *adminRechargeAffiliateAccruerStub) AccrueInviteRebate(_ context.Context, userID int64, amount float64) (float64, error) {
	s.calls = append(s.calls, adminRechargeAffiliateAccrual{userID: userID, amount: amount})
	return s.rebate, s.err
}

func adminRechargeSettingService(enabled bool) *SettingService {
	values := map[string]string{}
	if enabled {
		values[SettingKeyAffiliateAdminRechargeEnabled] = "true"
	}
	return NewSettingService(&settingRepoStub{values: values}, nil)
}

func (s *authCacheInvalidatorStub) InvalidateAuthCacheByKey(ctx context.Context, key string) {
	s.keys = append(s.keys, key)
}

func (s *authCacheInvalidatorStub) InvalidateAuthCacheByUserID(ctx context.Context, userID int64) {
	s.userIDs = append(s.userIDs, userID)
}

func (s *authCacheInvalidatorStub) InvalidateAuthCacheByGroupID(ctx context.Context, groupID int64) {
	s.groupIDs = append(s.groupIDs, groupID)
}

// 管理员调账必须走原子的 AdjustBalance/SetBalance，而不是"读余额→算新值→整行写回"，
// 后者会把并发的计费扣款覆盖掉。userRepoStub.Update 对未预期的调用会 panic，
// 因此这里同时证明它没被走到。
func TestAdminService_UpdateUserBalance_UsesAtomicPrimitives(t *testing.T) {
	tests := []struct {
		name      string
		operation string
		amount    float64
		want      BalanceChange
	}{
		{name: "add", operation: "add", amount: 5, want: BalanceChange{Old: 10, New: 15}},
		{name: "subtract", operation: "subtract", amount: 4, want: BalanceChange{Old: 10, New: 6}},
		{name: "set", operation: "set", amount: 2, want: BalanceChange{Old: 10, New: 2}},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			repo := &balanceUserRepoStub{userRepoStub: &userRepoStub{user: &User{ID: 7, Balance: 10}}}
			svc := &adminServiceImpl{
				userRepo:       repo,
				redeemCodeRepo: &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}},
			}

			user, err := svc.UpdateUserBalance(context.Background(), 7, tt.amount, tt.operation, "")
			require.NoError(t, err)
			require.Equal(t, []BalanceChange{tt.want}, repo.changes)
			require.Equal(t, tt.want.New, user.Balance)
		})
	}
}

func TestAdminService_UpdateUserBalance_RejectsNegativeResult(t *testing.T) {
	repo := &balanceUserRepoStub{userRepoStub: &userRepoStub{user: &User{ID: 7, Balance: 3}}}
	svc := &adminServiceImpl{
		userRepo:       repo,
		redeemCodeRepo: &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}},
	}

	_, err := svc.UpdateUserBalance(context.Background(), 7, 4, "subtract", "")
	require.Error(t, err)
	require.Contains(t, err.Error(), "balance cannot be negative")
	require.Empty(t, repo.changes, "refused adjustment must not be applied")
	require.Equal(t, 3.0, repo.userRepoStub.user.Balance)
}

func TestAdminService_UpdateUserBalance_RejectsUnknownOperation(t *testing.T) {
	repo := &balanceUserRepoStub{userRepoStub: &userRepoStub{user: &User{ID: 7, Balance: 10}}}
	svc := &adminServiceImpl{
		userRepo:       repo,
		redeemCodeRepo: &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}},
	}

	_, err := svc.UpdateUserBalance(context.Background(), 7, 1, "multiply", "")
	require.Error(t, err)
	require.Empty(t, repo.changes)
}

func TestAdminService_UpdateUserBalance_InvalidatesAuthCache(t *testing.T) {
	baseRepo := &userRepoStub{user: &User{ID: 7, Balance: 10}}
	repo := &balanceUserRepoStub{userRepoStub: baseRepo}
	redeemRepo := &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}}
	invalidator := &authCacheInvalidatorStub{}
	svc := &adminServiceImpl{
		userRepo:             repo,
		redeemCodeRepo:       redeemRepo,
		authCacheInvalidator: invalidator,
	}

	_, err := svc.UpdateUserBalance(context.Background(), 7, 5, "add", "")
	require.NoError(t, err)
	require.Equal(t, []int64{7}, invalidator.userIDs)
	require.Len(t, redeemRepo.created, 1)
}

func TestAdminService_UpdateUserBalance_NoChangeNoInvalidate(t *testing.T) {
	baseRepo := &userRepoStub{user: &User{ID: 7, Balance: 10}}
	repo := &balanceUserRepoStub{userRepoStub: baseRepo}
	redeemRepo := &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}}
	invalidator := &authCacheInvalidatorStub{}
	svc := &adminServiceImpl{
		userRepo:             repo,
		redeemCodeRepo:       redeemRepo,
		authCacheInvalidator: invalidator,
	}

	_, err := svc.UpdateUserBalance(context.Background(), 7, 10, "set", "")
	require.NoError(t, err)
	require.Empty(t, invalidator.userIDs)
	require.Empty(t, redeemRepo.created)
}

func TestAdminService_UpdateUserBalance_AdminRechargeAffiliateRebate(t *testing.T) {
	tests := []struct {
		name      string
		enabled   bool
		operation string
		amount    float64
		wantCalls []adminRechargeAffiliateAccrual
	}{
		{
			name:      "disabled by default",
			operation: "add",
			amount:    5,
		},
		{
			name:      "enabled add",
			enabled:   true,
			operation: "add",
			amount:    0.1,
			wantCalls: []adminRechargeAffiliateAccrual{{userID: 7, amount: 0.1}},
		},
		{
			name:      "enabled set increase",
			enabled:   true,
			operation: "set",
			amount:    15,
		},
		{
			name:      "enabled subtract",
			enabled:   true,
			operation: "subtract",
			amount:    5,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			baseRepo := &userRepoStub{user: &User{ID: 7, Balance: 10}}
			repo := &balanceUserRepoStub{userRepoStub: baseRepo}
			redeemRepo := &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}}
			affiliate := &adminRechargeAffiliateAccruerStub{}
			svc := &adminServiceImpl{
				userRepo:         repo,
				redeemCodeRepo:   redeemRepo,
				settingService:   adminRechargeSettingService(tt.enabled),
				affiliateService: affiliate,
			}

			_, err := svc.UpdateUserBalance(context.Background(), 7, tt.amount, tt.operation, "")
			require.NoError(t, err)
			require.Equal(t, tt.wantCalls, affiliate.calls)
		})
	}
}

func TestAdminService_UpdateUserBalance_RecordsOnlyPositiveAddForActivity(t *testing.T) {
	tests := []struct {
		name      string
		operation string
		amount    float64
		wantCalls []activityAdminRechargeRecord
	}{
		{name: "add", operation: "add", amount: 5, wantCalls: []activityAdminRechargeRecord{{userID: 7, amount: 5}}},
		{name: "set increase", operation: "set", amount: 15},
		{name: "subtract", operation: "subtract", amount: 5},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			baseRepo := &userRepoStub{user: &User{ID: 7, Balance: 10}}
			recorder := &activityAdminRechargeRecorderStub{}
			svc := &adminServiceImpl{
				userRepo:             &balanceUserRepoStub{userRepoStub: baseRepo},
				redeemCodeRepo:       &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}},
				dailyActivityService: recorder,
			}

			_, err := svc.UpdateUserBalance(context.Background(), 7, tt.amount, tt.operation, "")
			require.NoError(t, err)
			require.Equal(t, tt.wantCalls, recorder.calls)
		})
	}
}

func TestAdminService_UpdateUserBalance_AffiliateFailureDoesNotRollbackRecharge(t *testing.T) {
	baseRepo := &userRepoStub{user: &User{ID: 7, Balance: 10}}
	repo := &balanceUserRepoStub{userRepoStub: baseRepo}
	redeemRepo := &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}}
	affiliate := &adminRechargeAffiliateAccruerStub{err: errors.New("affiliate unavailable")}
	svc := &adminServiceImpl{
		userRepo:         repo,
		redeemCodeRepo:   redeemRepo,
		settingService:   adminRechargeSettingService(true),
		affiliateService: affiliate,
	}

	user, err := svc.UpdateUserBalance(context.Background(), 7, 5, "add", "")
	require.NoError(t, err)
	require.Equal(t, 15.0, user.Balance)
	require.Equal(t, []adminRechargeAffiliateAccrual{{userID: 7, amount: 5}}, affiliate.calls)
	require.Len(t, redeemRepo.created, 1)
}

func TestAdminService_UpdateUserBalanceWithKind_GiftIsSeparatedFromRechargeEffects(t *testing.T) {
	baseRepo := &userRepoStub{user: &User{ID: 7, Balance: 10}}
	redeemRepo := &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}}
	activity := &activityAdminRechargeRecorderStub{}
	affiliate := &adminRechargeAffiliateAccruerStub{}
	costRepo := &extraCostRepositoryStub{}
	svc := &adminServiceImpl{
		userRepo:             &balanceUserRepoStub{userRepoStub: baseRepo},
		redeemCodeRepo:       redeemRepo,
		dailyActivityService: activity,
		affiliateService:     affiliate,
		settingService:       adminRechargeSettingService(true),
		extraCostService:     NewExtraCostService(costRepo),
	}

	user, err := svc.UpdateUserBalanceWithKind(context.Background(), 7, 5, "add", "campaign reward", AdjustmentKindGift, 99, "gift-key")
	require.NoError(t, err)
	require.Equal(t, 15.0, user.Balance)
	require.Empty(t, activity.calls)
	require.Empty(t, affiliate.calls)
	require.Len(t, redeemRepo.created, 1)
	require.Equal(t, AdjustmentKindGift, *redeemRepo.created[0].AdjustmentKind)
	require.Equal(t, ExtraCostCategoryAdminGift, costRepo.created.Category)
	require.Equal(t, 5.0, costRepo.created.Amount)
	require.Equal(t, redeemRepo.created[0].ID, *costRepo.created.RedeemCodeID)
	require.Equal(t, "campaign reward", costRepo.created.Notes)
}

func TestAdminService_UpdateUserBalanceWithKind_WritesWalletLedgerEntry(t *testing.T) {
	baseRepo := &userRepoStub{user: &User{ID: 7, Balance: 10}}
	writer := &walletLedgerWriterStub{}
	svc := &adminServiceImpl{
		userRepo:           &balanceUserRepoStub{userRepoStub: baseRepo},
		redeemCodeRepo:     &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}},
		walletLedgerWriter: writer,
	}

	_, err := svc.UpdateUserBalanceWithKind(context.Background(), 7, 5, "add", "manual recharge", AdjustmentKindRecharge, 99, "operation-1")
	require.NoError(t, err)
	require.Len(t, writer.entries, 1)
	entry := writer.entries[0]
	require.Equal(t, int64(7), entry.UserID)
	require.Equal(t, AdjustmentKindRecharge, entry.EventKind)
	require.Equal(t, "credit", entry.Direction)
	require.Equal(t, 5.0, entry.Amount)
	require.Equal(t, "admin-balance|1:7|3:add|8:recharge|11:operation-1", entry.OperationID)
	require.Equal(t, 10.0, entry.BalanceBefore)
	require.Equal(t, 15.0, entry.BalanceAfter)
}

func TestAdminService_UpdateUserBalanceWithKind_WalletLedgerFailureStopsOperation(t *testing.T) {
	baseRepo := &userRepoStub{user: &User{ID: 7, Balance: 10}}
	writer := &walletLedgerWriterStub{err: errors.New("ledger unavailable")}
	svc := &adminServiceImpl{
		userRepo:           &balanceUserRepoStub{userRepoStub: baseRepo},
		redeemCodeRepo:     &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}},
		walletLedgerWriter: writer,
	}

	_, err := svc.UpdateUserBalanceWithKind(context.Background(), 7, 5, "add", "manual recharge", AdjustmentKindRecharge, 99, "operation-1")
	require.ErrorContains(t, err, "write wallet ledger")
}

func TestAdminService_UpdateUserBalanceWithKind_RejectsGiftWithoutReasonOrWrongOperation(t *testing.T) {
	baseRepo := &userRepoStub{user: &User{ID: 7, Balance: 10}}
	svc := &adminServiceImpl{
		userRepo:         &balanceUserRepoStub{userRepoStub: baseRepo},
		redeemCodeRepo:   &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}},
		extraCostService: NewExtraCostService(&extraCostRepositoryStub{}),
	}

	_, err := svc.UpdateUserBalanceWithKind(context.Background(), 7, 5, "add", "", AdjustmentKindGift, 0, "")
	require.ErrorContains(t, err, "gift reason is required")
	require.Equal(t, 10.0, baseRepo.user.Balance)

	_, err = svc.UpdateUserBalanceWithKind(context.Background(), 7, 5, "subtract", "reason", AdjustmentKindGift, 0, "")
	require.ErrorContains(t, err, "requires add operation")
	require.Equal(t, 10.0, baseRepo.user.Balance)
}

func TestAdminService_UpdateUserBalanceWithKind_DefaultsLegacyAddToRecharge(t *testing.T) {
	redeemRepo := &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}}
	svc := &adminServiceImpl{
		userRepo:       &balanceUserRepoStub{userRepoStub: &userRepoStub{user: &User{ID: 7, Balance: 10}}},
		redeemCodeRepo: redeemRepo,
	}

	_, err := svc.UpdateUserBalanceWithKind(context.Background(), 7, 5, "add", "legacy", "", 0, "")
	require.NoError(t, err)
	require.Len(t, redeemRepo.created, 1)
	require.Equal(t, AdjustmentKindRecharge, *redeemRepo.created[0].AdjustmentKind)
}

func TestAdminService_UpdateUserBalanceWithKind_GiftCostFailureReturnsError(t *testing.T) {
	baseRepo := &userRepoStub{user: &User{ID: 7, Balance: 10}}
	redeemRepo := &balanceRedeemRepoStub{redeemRepoStub: &redeemRepoStub{}}
	costRepo := &extraCostRepositoryStub{createErr: errors.New("cost unavailable")}
	svc := &adminServiceImpl{
		userRepo:         &balanceUserRepoStub{userRepoStub: baseRepo},
		redeemCodeRepo:   redeemRepo,
		extraCostService: NewExtraCostService(costRepo),
	}

	user, err := svc.UpdateUserBalanceWithKind(context.Background(), 7, 5, "add", "reason", AdjustmentKindGift, 0, "gift-key")
	require.ErrorContains(t, err, "create admin gift cost")
	require.Nil(t, user)
	require.Len(t, redeemRepo.created, 1)
	require.Equal(t, 15.0, baseRepo.user.Balance)
}
