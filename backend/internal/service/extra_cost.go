package service

import (
	"context"
	"errors"
	"fmt"
	"math"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/timezone"
)

const (
	ExtraCostCategoryAccount        = "account"
	ExtraCostCategoryProxy          = "proxy"
	ExtraCostCategoryServer         = "server"
	ExtraCostCategoryOther          = "other"
	ExtraCostCategoryAdjust         = "adjustment"
	ExtraCostCategoryActivityReward = "activity_reward"
	ExtraCostCategoryAdminGift      = "admin_gift"
	ExtraCostCategorySignupGift     = "signup_gift"
	ActivityRewardCostRuleVersion   = "activity-reward-cost-v1"
	ExtraCostRuleVersion            = "extra-cost-v1"
	ExtraCostMaxAmount              = 1_000_000_000.0
	extraCostAmountScale            = 100_000_000.0
	ExtraCostMaxNoteLength          = 500
	ExtraCostMaxPageSize            = 100
)

var (
	ErrExtraCostInvalidDate         = errors.New("额外成本日期无效")
	ErrExtraCostInvalidAmount       = errors.New("额外成本金额无效")
	ErrExtraCostInvalidCategory     = errors.New("额外成本类型无效")
	ErrExtraCostInvalidNote         = errors.New("额外成本备注过长")
	ErrExtraCostNotFound            = errors.New("额外成本记录不存在")
	ErrExtraCostAlreadyReversed     = errors.New("额外成本记录已冲正")
	ErrExtraCostIdempotencyConflict = errors.New("额外成本幂等键已用于其他操作")
	ErrExtraCostAutomaticEntry      = errors.New("活动奖励成本由系统记账，不允许手工新增或冲正")
	ErrExtraCostGiftAssociation     = errors.New("管理员赠送成本必须关联余额流水")
)

var ExtraCostCategories = []string{
	ExtraCostCategoryAccount,
	ExtraCostCategoryProxy,
	ExtraCostCategoryServer,
	ExtraCostCategoryOther,
	ExtraCostCategoryAdjust,
	ExtraCostCategoryActivityReward,
	ExtraCostCategoryAdminGift,
	ExtraCostCategorySignupGift,
}

type ExtraCostEntry struct {
	ID             int64     `json:"id"`
	CostDate       string    `json:"cost_date"`
	Amount         float64   `json:"amount"`
	Category       string    `json:"category"`
	Notes          string    `json:"notes"`
	CreatedBy      *int64    `json:"created_by,omitempty"`
	CreatedAt      time.Time `json:"created_at"`
	ReversalOf     *int64    `json:"reversal_of,omitempty"`
	IdempotencyKey string    `json:"idempotency_key,omitempty"`
	RuleVersion    string    `json:"rule_version"`
	// Reward association fields are immutable audit snapshots without foreign
	// keys, so cost attribution survives deletion of a user or source reward.
	ActivityRewardID *int64 `json:"activity_reward_id,omitempty"`
	RelatedUserID    *int64 `json:"related_user_id,omitempty"`
	ActivityType     string `json:"activity_type,omitempty"`
	RedeemCodeID     *int64 `json:"redeem_code_id,omitempty"`
}

type ExtraCostFilter struct {
	StartDate *time.Time
	EndDate   *time.Time
	Category  string
	Page      int
	PageSize  int
}

type ExtraCostRepository interface {
	List(ctx context.Context, filter ExtraCostFilter) ([]ExtraCostEntry, int64, error)
	Create(ctx context.Context, entry ExtraCostEntry) (*ExtraCostEntry, error)
	GetByID(ctx context.Context, id int64) (*ExtraCostEntry, error)
	Reverse(ctx context.Context, id int64, adjustment ExtraCostEntry) (*ExtraCostEntry, error)
	Sum(ctx context.Context, start, end *time.Time) (float64, error)
}

type extraCostDailyRepository interface {
	DailySums(ctx context.Context, start, end *time.Time) (map[string]float64, error)
}

type ExtraCostService struct {
	repo           ExtraCostRepository
	invalidateDash []func()
	now            func() time.Time
	location       func() *time.Location
}

func NewExtraCostService(repo ExtraCostRepository, invalidateDashboard ...func()) *ExtraCostService {
	svc := &ExtraCostService{
		repo:           repo,
		invalidateDash: invalidateDashboard,
		now:            timezone.Now,
		location:       timezone.Location,
	}
	return svc
}

func (s *ExtraCostService) occurrenceTime() time.Time {
	now := s.now()
	return now.In(s.location())
}

func (s *ExtraCostService) invalidateDashboardCache() {
	if s == nil {
		return
	}
	for _, invalidate := range s.invalidateDash {
		if invalidate != nil {
			invalidate()
		}
	}
}

func (s *ExtraCostService) List(ctx context.Context, filter ExtraCostFilter) ([]ExtraCostEntry, int64, error) {
	if filter.Page < 1 {
		filter.Page = 1
	}
	if filter.PageSize < 1 || filter.PageSize > ExtraCostMaxPageSize {
		filter.PageSize = 20
	}
	if filter.Category != "" && !IsValidExtraCostCategory(filter.Category) {
		return nil, 0, ErrExtraCostInvalidCategory
	}
	return s.repo.List(ctx, filter)
}

func (s *ExtraCostService) Create(ctx context.Context, entry ExtraCostEntry) (*ExtraCostEntry, error) {
	return s.create(ctx, entry, true)
}

// CreateInTransaction performs the same validation and write as Create while
// leaving cache invalidation to the transaction owner after commit.
func (s *ExtraCostService) CreateInTransaction(ctx context.Context, entry ExtraCostEntry) (*ExtraCostEntry, error) {
	return s.create(ctx, entry, false)
}

func (s *ExtraCostService) create(ctx context.Context, entry ExtraCostEntry, invalidate bool) (*ExtraCostEntry, error) {
	if entry.IsActivityRewardCost() {
		return nil, ErrExtraCostAutomaticEntry
	}
	if math.IsNaN(entry.Amount) || math.IsInf(entry.Amount, 0) || entry.Amount < 0 || entry.Amount > ExtraCostMaxAmount {
		return nil, ErrExtraCostInvalidAmount
	}
	entry.Amount = normalizeExtraCostAmount(entry.Amount)
	entry.Category = strings.TrimSpace(entry.Category)
	if !IsValidExtraCostCategory(entry.Category) {
		return nil, ErrExtraCostInvalidCategory
	}
	if entry.Category == ExtraCostCategoryAdminGift && entry.RedeemCodeID == nil {
		return nil, ErrExtraCostGiftAssociation
	}
	entry.Notes = strings.TrimSpace(entry.Notes)
	if len([]rune(entry.Notes)) > ExtraCostMaxNoteLength {
		return nil, ErrExtraCostInvalidNote
	}
	if entry.RuleVersion == "" {
		entry.RuleVersion = ExtraCostRuleVersion
	}
	occurredAt := s.occurrenceTime()
	entry.CostDate = occurredAt.Format("2006-01-02")
	entry.CreatedAt = occurredAt
	created, err := s.repo.Create(ctx, entry)
	if err == nil && invalidate {
		s.invalidateDashboardCache()
	}
	return created, err
}

func normalizeExtraCostAmount(amount float64) float64 {
	return math.Round(amount*extraCostAmountScale) / extraCostAmountScale
}

func (s *ExtraCostService) Reverse(ctx context.Context, id int64, createdBy *int64, reason, idempotencyKey string) (*ExtraCostEntry, error) {
	if strings.HasPrefix(strings.TrimSpace(idempotencyKey), "activity-reward:") {
		return nil, ErrExtraCostAutomaticEntry
	}
	if id <= 0 {
		return nil, ErrExtraCostNotFound
	}
	reason = strings.TrimSpace(reason)
	if reason == "" {
		return nil, errors.New("冲正原因不能为空")
	}
	if len([]rune(reason)) > ExtraCostMaxNoteLength {
		return nil, ErrExtraCostInvalidNote
	}
	entry, err := s.repo.GetByID(ctx, id)
	if err != nil {
		return nil, err
	}
	if entry == nil {
		return nil, ErrExtraCostNotFound
	}
	if entry.IsActivityRewardCost() {
		return nil, ErrExtraCostAutomaticEntry
	}
	if entry.ReversalOf != nil {
		return nil, ErrExtraCostAlreadyReversed
	}
	occurredAt := s.occurrenceTime()
	created, err := s.repo.Reverse(ctx, id, ExtraCostEntry{
		CostDate:       occurredAt.Format("2006-01-02"),
		Category:       ExtraCostCategoryAdjust,
		Notes:          reason,
		CreatedBy:      createdBy,
		CreatedAt:      occurredAt,
		ReversalOf:     &id,
		IdempotencyKey: idempotencyKey,
		RuleVersion:    ExtraCostRuleVersion,
	})
	if err == nil {
		s.invalidateDashboardCache()
	}
	return created, err
}

func (s *ExtraCostService) Sum(ctx context.Context, start, end *time.Time) (float64, error) {
	return s.repo.Sum(ctx, start, end)
}

func (s *ExtraCostService) DailySums(ctx context.Context, start, end *time.Time) (map[string]float64, error) {
	if repo, ok := s.repo.(extraCostDailyRepository); ok {
		return repo.DailySums(ctx, start, end)
	}
	return map[string]float64{}, nil
}

func IsValidExtraCostCategory(category string) bool {
	for _, allowed := range ExtraCostCategories {
		if category == allowed {
			return true
		}
	}
	return false
}

func (e *ExtraCostEntry) Validate() error {
	if e == nil {
		return fmt.Errorf("额外成本记录为空")
	}
	_, err := time.Parse("2006-01-02", e.CostDate)
	if err != nil {
		return ErrExtraCostInvalidDate
	}
	return nil
}

// IsActivityRewardCost also protects malformed automatic rows whose category
// was changed while their immutable source association remains present.
func (e ExtraCostEntry) IsActivityRewardCost() bool {
	return strings.TrimSpace(e.Category) == ExtraCostCategoryActivityReward || e.ActivityRewardID != nil ||
		e.RelatedUserID != nil || e.ActivityType != "" || e.RuleVersion == ActivityRewardCostRuleVersion ||
		strings.HasPrefix(strings.TrimSpace(e.IdempotencyKey), "activity-reward:")
}

func (e ExtraCostEntry) IsAdminGiftCost() bool {
	return strings.TrimSpace(e.Category) == ExtraCostCategoryAdminGift
}
