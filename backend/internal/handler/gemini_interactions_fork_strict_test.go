//go:build unit

package handler

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
)

const interactionBillingImage = "gemini-nano-banana-3"
const interactionBillingResponse = `{"id":"v1_int_sticky_902","object":"interaction","model":"gemini-nano-banana-3","status":"completed","outputs":[{"type":"image","mime_type":"image/svg+xml","data":"PHN2Zz48L3N2Zz4="},{"type":"image","mime_type":"image/png","data":"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="}],"usage":{"total_input_tokens":40,"total_output_tokens":2500}}`

// Strict reads identify both the billed group and a possible second read at settlement.
type interactionBillingRates struct {
	service.UserGroupRateRepository
	percent float64
	fail    bool
	reads   [][2]int64
}

func (r *interactionBillingRates) GetPercentByUserAndGroupStrict(_ context.Context, user, group int64) (*float64, error) {
	r.reads = append(r.reads, [2]int64{user, group})
	if r.fail {
		return nil, errors.New("fixture rate unavailable")
	}
	p := r.percent
	return &p, nil
}

type interactionBillingLedger struct {
	service.UsageBillingRepository
	commands []service.UsageBillingCommand
}

func (l *interactionBillingLedger) Apply(_ context.Context, cmd *service.UsageBillingCommand) (*service.UsageBillingApplyResult, error) {
	l.commands = append(l.commands, *cmd)
	return &service.UsageBillingApplyResult{Applied: true}, nil
}

type interactionBillingSlots struct {
	fakeConcurrencyCache
	users, returned                        []int64
	acquired, released, waiting, unwaiting []service.ConcurrencyTarget
	busy, full                             bool
}

func (s *interactionBillingSlots) AcquireUserSlot(_ context.Context, id int64, _ int, _ string) (bool, error) {
	s.users = append(s.users, id)
	return true, nil
}
func (s *interactionBillingSlots) ReleaseUserSlot(_ context.Context, id int64, _ string) error {
	s.returned = append(s.returned, id)
	return nil
}
func (s *interactionBillingSlots) AcquireConcurrencyTargetSlot(_ context.Context, target service.ConcurrencyTarget, _ string) (bool, error) {
	s.acquired = append(s.acquired, target)
	return !(s.busy && len(s.acquired) == 1), nil
}
func (s *interactionBillingSlots) ReleaseConcurrencyTargetSlot(_ context.Context, target service.ConcurrencyTarget, _ string) error {
	s.released = append(s.released, target)
	return nil
}
func (s *interactionBillingSlots) IncrementConcurrencyTargetWaitCount(_ context.Context, target service.ConcurrencyTarget, _ int) (bool, error) {
	s.waiting = append(s.waiting, target)
	return !s.full, nil
}
func (s *interactionBillingSlots) DecrementConcurrencyTargetWaitCount(_ context.Context, target service.ConcurrencyTarget) error {
	s.unwaiting = append(s.unwaiting, target)
	return nil
}
func (*interactionBillingSlots) GetConcurrencyTargetWaitingCount(context.Context, service.ConcurrencyTarget) (int, error) {
	return 0, nil
}

type interactionBillingAccounts struct{ *cachedBillingAccountRepo }

func (r *interactionBillingAccounts) ListModelAvailabilityCandidates(context.Context, *int64, []string, bool) ([]service.Account, error) {
	return []service.Account{*r.accounts[902]}, nil
}

func (*interactionBillingAccounts) ListUpstreamSchedulingEnabledAccountIDs(_ context.Context, ids []int64) ([]int64, error) {
	return append([]int64(nil), ids...), nil
}

type interactionBillingUpstream struct {
	service.HTTPUpstream
	ids    []int64
	models []string
	rates  *interactionBillingRates
	body   string
	onCall func()
}

func (u *interactionBillingUpstream) Do(req *http.Request, _ string, id int64, _ int) (*http.Response, error) {
	body, err := io.ReadAll(req.Body)
	if err != nil {
		return nil, err
	}
	u.ids = append(u.ids, id)
	u.models = append(u.models, gjson.GetBytes(body, "model").String())
	// Mutation happens only after the handler admitted this request.
	u.rates.percent = 200
	service.InvalidateUserGroupRateCaches(3, 41)
	service.InvalidateUserGroupRateCaches(3, 42)
	if u.onCall != nil {
		u.onCall()
	}
	return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"application/json"}, "X-Request-Id": {"interactionBilling-result"}}, Body: io.NopCloser(strings.NewReader(u.body))}, nil
}

type interactionBillingFixture struct {
	*cachedBillingEnv
	cfg      *config.Config
	rates    *interactionBillingRates
	bill     *service.BillingService
	ledger   *interactionBillingLedger
	slots    *interactionBillingSlots
	wire     *interactionBillingUpstream
	channels *service.ChannelService
}

func interactionBillingNew(t *testing.T, percent float64) *interactionBillingFixture {
	t.Helper()
	rates := &interactionBillingRates{percent: percent}
	env := newCachedBillingEnvWithRate(t, 500, rates, 901, 902)
	env.group.AllowImageGeneration = true
	env.apiKey.Quota = 200
	env.accounts[901].Type = service.AccountTypeOAuth
	env.accounts[901].Priority = 0
	env.accounts[901].Credentials = map[string]any{"project_id": "fixture"}
	cfg := &config.Config{}
	cfg.Default.RateMultiplier = 1
	cfg.Gateway.Scheduling.FallbackWaitTimeout = 100 * time.Millisecond
	cfg.Gateway.Scheduling.FallbackMaxWaiting = 2
	wire := &interactionBillingUpstream{rates: rates, body: interactionBillingResponse}
	env.h.geminiCompatService = service.NewGeminiMessagesCompatService(&cachedBillingAccountRepo{accounts: env.accounts}, nil, nil, nil, nil, nil, wire, nil, cfg)
	return &interactionBillingFixture{cachedBillingEnv: env, cfg: cfg, rates: rates, bill: service.NewBillingService(cfg, nil), ledger: &interactionBillingLedger{}, slots: &interactionBillingSlots{}, wire: wire}
}

// Both admission and settlement must share the real, strict BillingCacheService.
// The cached-content helper otherwise constructs the gateway with an empty service.
func (f *interactionBillingFixture) build(ids ...int64) {
	var scheduled []*service.Account
	for _, id := range ids {
		scheduled = append(scheduled, f.accounts[id])
	}
	repo := &interactionBillingAccounts{&cachedBillingAccountRepo{accounts: f.accounts}}
	snap := service.NewSchedulerSnapshotService(&fakeSchedulerCache{accounts: scheduled}, nil, repo, nil, nil)
	cc := service.NewConcurrencyService(f.slots)
	f.h.concurrencyHelper = NewConcurrencyHelper(cc, SSEPingFormatNone, 0)
	var resolver *service.ModelPricingResolver
	if f.channels != nil {
		resolver = service.NewModelPricingResolver(f.channels, f.bill)
	}
	f.h.gatewayService = service.NewGatewayService(repo, &fakeGroupRepo{group: f.group}, f.usage, f.ledger, &cachedBillingUserRepo{balance: 500}, nil, f.rates, nil, f.cfg, snap, cc,
		f.bill, nil, f.h.billingCacheService, nil, nil, &service.DeferredService{}, nil, nil, nil, nil, nil, nil, f.channels, resolver, nil, nil, nil)
}

func (f *interactionBillingFixture) post(t *testing.T, model string, prepare func(*gin.Context)) int {
	t.Helper()
	rec := f.serve(http.MethodPost, "/v1beta/interactions", `{"model":"models/`+model+`","input":"logo","response_format":{"type":"image","image_size":"8K"}}`, nil, func(c *gin.Context) {
		if prepare != nil {
			prepare(c)
		}
		f.h.GeminiV1BetaInteractions(c)
	})
	assert.Equal(t, []int64{3}, f.slots.users)
	assert.Equal(t, f.slots.users, f.slots.returned)
	return rec.Code
}
func (f *interactionBillingFixture) preRate(t *testing.T, c *gin.Context) {
	t.Helper()
	rate, err := f.h.billingCacheService.ResolveBillingRate(c.Request.Context(), f.apiKey.User, f.apiKey, f.apiKey.Group)
	require.NoError(t, err)
	c.Request = c.Request.WithContext(service.WithBillingRateSnapshot(c.Request.Context(), rate))
}
func (f *interactionBillingFixture) noWork(t *testing.T) {
	t.Helper()
	assert.Empty(t, f.wire.ids)
	assert.Empty(t, f.ledger.commands)
	assert.Empty(t, f.usage.totals())
}
func (f *interactionBillingFixture) check8K(t *testing.T, group int64, price, rate float64) {
	t.Helper()
	assert.Equal(t, [][2]int64{{3, group}}, f.rates.reads)
	assert.Equal(t, []int64{902}, f.wire.ids)
	assert.Equal(t, 200.0, f.rates.percent)
	assert.Len(t, f.ledger.commands, 1)
	assert.Len(t, f.usage.totals(), 1)
	if len(f.ledger.commands) != 1 || len(f.usage.totals()) != 1 {
		return
	}
	cmd, entry := f.ledger.commands[0], f.usage.first()

	assert.Equal(t, int64(3), cmd.UserID)
	assert.Equal(t, int64(7), cmd.APIKeyID)
	assert.Equal(t, int64(902), cmd.AccountID)
	assert.NotEmpty(t, cmd.RequestID)
	assert.Equal(t, cmd.RequestID, entry.RequestID)
	assert.Equal(t, &group, entry.GroupID)
	assert.Equal(t, 1, entry.ImageCount)
	assert.Equal(t, 1, cmd.ImageCount)
	require.NotNil(t, entry.ImageSize)
	assert.Equal(t, service.ImageBillingSize8K, *entry.ImageSize)
	assert.InDelta(t, price, entry.TotalCost, 1e-8)
	assert.InDelta(t, rate, entry.RateMultiplier, 1e-8)
	assert.InDelta(t, price*rate, entry.ActualCost, 1e-8)
	assert.InDelta(t, price*rate, cmd.BalanceCost, 1e-8)
	meter := price * rate
	if rate == 0 {
		meter = price
	}
	assert.InDelta(t, meter, cmd.APIKeyQuotaCost, 1e-8)
}

func TestGeminiV1BetaInteractions_ForkStrict8K(t *testing.T) {
	for _, tc := range []struct {
		name          string
		percent       float64
		fail, control bool
	}{
		{"freeze", 50, false, false}, {"zero", 0, false, false}, {"repoError", 50, true, false},
		{"controlFrozen", 50, false, true}, {"controlZero", 0, false, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := interactionBillingNew(t, tc.percent)
			f.rates.fail = tc.fail
			f.build(901, 902)
			var prepare func(*gin.Context)
			if tc.control {
				prepare = func(c *gin.Context) { f.preRate(t, c) }
			}
			status := f.post(t, interactionBillingImage, prepare)
			assert.Equal(t, f.slots.acquired, f.slots.released)
			if tc.fail {
				assert.Equal(t, http.StatusServiceUnavailable, status)
				assert.Equal(t, [][2]int64{{3, 42}}, f.rates.reads)
				assert.Empty(t, f.slots.acquired)
				f.noWork(t)
				return
			}
			assert.Equal(t, http.StatusOK, status)
			assert.Equal(t, []string{interactionBillingImage}, f.wire.models)
			f.check8K(t, 42, 0.3402, tc.percent/100)
		})
	}
}
