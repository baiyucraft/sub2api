//go:build unit

package handler

import (
	"context"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

const interactionBillingB = "gemini-channel-b"
const interactionBillingC = "gemini-account-c"
const interactionBillingD = "gemini-trap-d"

type interactionBillingChannels struct {
	service.ChannelRepository
	rows []service.Channel
}

func (r *interactionBillingChannels) ListAll(context.Context) ([]service.Channel, error) {
	return r.rows, nil
}
func (r *interactionBillingChannels) GetGroupPlatforms(context.Context, []int64) (map[int64]string, error) {
	return map[int64]string{42: service.PlatformGemini, 41: service.PlatformGemini}, nil
}
func interactionBillingPrice(model string, price float64) service.ChannelModelPricing {
	return service.ChannelModelPricing{Platform: service.PlatformGemini, Models: []string{model}, BillingMode: service.BillingModeImage, PerRequestPrice: &price}
}
func (f *interactionBillingFixture) route(priceD bool) {
	f.accounts[902].Credentials["model_mapping"] = map[string]any{interactionBillingB: interactionBillingC}
	f.wire.body = strings.ReplaceAll(interactionBillingResponse, interactionBillingImage, interactionBillingC)
	// Only A->B->C is valid. A second channel lookup with B as source selects D.
	ch := service.Channel{ID: 751, Status: service.StatusActive, GroupIDs: []int64{42},
		ModelMapping:       map[string]map[string]string{service.PlatformGemini: {interactionBillingImage: interactionBillingB, interactionBillingB: interactionBillingD}},
		BillingModelSource: service.BillingModelSourceChannelMapped, RestrictModels: true,
		ModelPricing: []service.ChannelModelPricing{interactionBillingPrice(interactionBillingB, 0.64)}}
	if priceD {
		ch.ModelPricing = append(ch.ModelPricing, interactionBillingPrice(interactionBillingD, 5.60))
	}
	f.channels = service.NewChannelService(&interactionBillingChannels{rows: []service.Channel{ch}}, nil, nil, nil, nil)
}
func (f *interactionBillingFixture) preRoute(t *testing.T, c *gin.Context) {
	t.Helper()
	ctx := c.Request.Context()
	mapping := f.channels.ResolveChannelMapping(ctx, 42, interactionBillingImage)
	require.Equal(t, interactionBillingB, mapping.MappedModel)
	require.Equal(t, interactionBillingD, f.channels.ResolveChannelMapping(ctx, 42, interactionBillingB).MappedModel)
	c.Request = c.Request.WithContext(service.WithChannelRoutingModel(ctx, f.apiKey.GroupID, interactionBillingImage, mapping))
}
func (f *interactionBillingFixture) checkChain(t *testing.T) {
	t.Helper()
	assert.Equal(t, []string{interactionBillingC}, f.wire.models)
	if len(f.usage.totals()) != 1 {
		return
	}
	e := f.usage.first()
	id := int64(751)
	chain := interactionBillingImage + "→" + interactionBillingB + "→" + interactionBillingC
	sent := interactionBillingC
	assert.Equal(t, &id, e.ChannelID)
	assert.Equal(t, interactionBillingImage, e.RequestedModel)
	assert.Equal(t, &sent, e.UpstreamModel)
	assert.Equal(t, &chain, e.ModelMappingChain)
}

// Preload only the billing rate to isolate the independent scheduling restriction.
func TestGeminiV1BetaInteractions_ForkRoute8K(t *testing.T) {
	for _, tc := range []struct {
		name                  string
		rate, route, original bool
	}{
		{"direct", false, false, false}, {"onlyRate", true, false, false}, {"bothControls", true, true, false},
		{"originalDirect", false, false, true}, {"originalControl", true, true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := interactionBillingNew(t, 50)
			f.route(false)
			f.build(902)
			group, price := int64(42), 0.64
			status := f.post(t, interactionBillingImage, func(c *gin.Context) {
				if tc.original {
					group, price = 41, 0.72
					targetPrice := 0.99
					f.group.ImagePrice8K = &targetPrice
					f.group.RateMultiplier = 4
					origGroup := *f.group
					origGroup.ID, origGroup.ImagePrice8K, origGroup.RateMultiplier = group, &price, 1
					orig := *f.apiKey
					orig.GroupID, orig.Group = &origGroup.ID, &origGroup
					c.Request = c.Request.WithContext(service.WithChannelCustomizationBillingSnapshot(c.Request.Context(), &orig, nil, true))
				}
				if tc.rate {
					f.preRate(t, c)
				}
				if tc.route {
					f.preRoute(t, c)
				}
			})
			assert.Equal(t, http.StatusOK, status)
			assert.Equal(t, f.slots.acquired, f.slots.released)
			f.checkChain(t)
			f.check8K(t, group, price, 0.5)
		})
	}
}

type interactionBillingReservations struct {
	cachedBillingReservationCache
	events         []string
	held, deducted []float64
}

func (c *interactionBillingReservations) ReserveInflightBalance(ctx context.Context, uid int64, id string, amount, balance float64, ttl time.Duration) (bool, float64, error) {
	ok, prior, err := c.cachedBillingReservationCache.ReserveInflightBalance(ctx, uid, id, amount, balance, ttl)
	c.events = append(c.events, "hold")
	c.held = append(c.held, amount)
	return ok, prior, err
}
func (c *interactionBillingReservations) ReleaseInflightBalance(ctx context.Context, uid int64, id string) error {
	c.events = append(c.events, "release")
	return c.cachedBillingReservationCache.ReleaseInflightBalance(ctx, uid, id)
}
func (c *interactionBillingReservations) DeductUserBalance(_ context.Context, _ int64, amount float64) error {
	c.events = append(c.events, "deduct")
	c.deducted = append(c.deducted, amount)
	return nil
}
func (c *interactionBillingReservations) count() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return len(c.reserved["user:3"])
}
func (f *interactionBillingFixture) enableHold(t *testing.T) *interactionBillingReservations {
	t.Helper()
	f.cfg.Billing.InflightReservation.Enabled = true
	f.cfg.Billing.InflightReservation.TTLSeconds = 60
	cache := &interactionBillingReservations{cachedBillingReservationCache: cachedBillingReservationCache{balance: 500}}
	bcs := service.NewBillingCacheService(cache, &cachedBillingUserRepo{balance: 500}, nil, nil, nil, f.rates, f.cfg, nil)
	t.Cleanup(bcs.Stop)
	f.h.billingCacheService = bcs
	f.wire.onCall = func() {
		cache.events = append(cache.events, "send")
		assert.Equal(t, 1, cache.count(), "hold must still exist on send")
	}
	return cache
}
func (c *interactionBillingReservations) check(t *testing.T, want float64, events ...string) {
	t.Helper()
	t.Logf("held=%v deducted=%v events=%v outstanding=%d", c.held, c.deducted, c.events, c.count())
	assert.Equal(t, 0, c.count())
	assert.Equal(t, events, c.events)
	if want > 0 {
		require.Len(t, c.held, 1)
		assert.InDelta(t, want, c.held[0], 1e-8)
	} else {
		assert.Empty(t, c.held)
	}
}

func TestGeminiV1BetaInteractions_ForkInflight8K(t *testing.T) {
	for _, tc := range []struct {
		name         string
		pre, pricedD bool
	}{
		{"direct", false, true}, {"rateRouteControl", true, true}, {"unpricedDControl", true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := interactionBillingNew(t, 50)
			f.route(tc.pricedD)
			cache := f.enableHold(t)
			f.build(902)
			status := f.post(t, interactionBillingImage, func(c *gin.Context) {
				if tc.pre {
					f.preRate(t, c)
					f.preRoute(t, c)
				}
			})
			assert.Equal(t, http.StatusOK, status)
			f.checkChain(t)
			f.check8K(t, 42, 0.64, 0.5)
			cache.check(t, 0.32, "hold", "send", "deduct", "release")
			assert.InDeltaSlice(t, []float64{0.32}, cache.deducted, 1e-8)
		})
	}
}

func TestGeminiV1BetaInteractions_ForkShared8K(t *testing.T) {
	// An identity channel supplies an unambiguous per-image price for the reservation.
	for _, tc := range []struct {
		name            string
		busy, full, pre bool
	}{
		{"direct", false, false, false}, {"immediateControl", false, false, true},
		{"wait", true, false, true}, {"full", true, true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := interactionBillingNew(t, 50)
			acct := f.accounts[902]
			up, key := int64(9301), int64(10902)
			acct.UpstreamConfigID, acct.UpstreamKeyID, acct.UpstreamConcurrencyLimit = &up, &key, 2
			target := acct.SchedulingConcurrencyTarget()
			require.Equal(t, up, target.ID)
			f.slots.busy, f.slots.full = tc.busy, tc.full
			f.channels = service.NewChannelService(&interactionBillingChannels{rows: []service.Channel{{ID: 751, Status: service.StatusActive, GroupIDs: []int64{42}, BillingModelSource: service.BillingModelSourceRequested, ModelPricing: []service.ChannelModelPricing{interactionBillingPrice(interactionBillingImage, 0.64)}}}}, nil, nil, nil, nil)
			cache := f.enableHold(t)
			f.build(902)
			status := f.post(t, interactionBillingImage, func(c *gin.Context) {
				if tc.pre {
					f.preRate(t, c)
				}
			})
			one := []service.ConcurrencyTarget{target}
			if tc.busy {
				assert.Equal(t, one, f.slots.waiting)
			} else {
				assert.Empty(t, f.slots.waiting)
			}
			if tc.full {
				assert.Equal(t, http.StatusTooManyRequests, status)
				assert.Equal(t, one, f.slots.acquired)
				assert.Empty(t, f.slots.released)
				assert.Empty(t, f.slots.unwaiting)
				f.noWork(t)
				cache.check(t, 0.32, "hold", "release")
				assert.Empty(t, cache.deducted)
				return
			}
			assert.Equal(t, http.StatusOK, status)
			assert.Equal(t, f.slots.waiting, f.slots.unwaiting)
			if tc.busy {
				assert.Equal(t, []service.ConcurrencyTarget{target, target}, f.slots.acquired)
			} else {
				assert.Equal(t, one, f.slots.acquired)
			}
			assert.Equal(t, one, f.slots.released)
			f.check8K(t, 42, 0.64, 0.5)
			cache.check(t, 0.32, "hold", "send", "deduct", "release")
			assert.InDeltaSlice(t, []float64{0.32}, cache.deducted, 1e-8)
		})
	}
}
