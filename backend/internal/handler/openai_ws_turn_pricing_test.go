package handler

import (
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestOpenAIWSTurnBillingPricingAt(t *testing.T) {
	turnStart := time.Date(2024, time.January, 2, 2, 0, 0, 0, time.UTC)
	frozen := turnStart.Add(time.Minute)

	t.Run("frozen time takes precedence", func(t *testing.T) {
		billing := openAIWSTurnBilling{at: frozen}
		require.Equal(t, frozen, billing.pricingAtOr(turnStart))
	})

	t.Run("passthrough first turn falls back to its start", func(t *testing.T) {
		billing := openAIWSTurnBilling{}
		require.Equal(t, turnStart, billing.pricingAtOr(turnStart))
	})
}
