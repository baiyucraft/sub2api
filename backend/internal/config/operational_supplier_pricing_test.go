package config

import (
	"math"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestValidateOperationalSupplierPricing(t *testing.T) {
	prices := map[string]OperationalSupplierPricing{
		"tavily":   {Currency: " usd ", ToCNYRate: new(7.0), UnitPrice: map[string]float64{"credits": 0.02}},
		"typesafe": {Currency: "CNY", UnitPrice: map[string]float64{"input_tokens": .0001, "output_tokens": 0}},
	}
	require.NoError(t, validateOperationalSupplierPricing(prices))
	require.Equal(t, "USD", prices["tavily"].Currency)
	for _, tc := range []struct {
		provider string
		price    OperationalSupplierPricing
	}{
		{"unknown", OperationalSupplierPricing{Currency: "CNY"}},
		{"tavily", OperationalSupplierPricing{Currency: "CNY", UnitPrice: map[string]float64{"requests": 1, "credits": .01}}},
		{"typesafe", OperationalSupplierPricing{Currency: "CNY", UnitPrice: map[string]float64{"input_tokens": .01}}},
		{"brave", OperationalSupplierPricing{Currency: "USD", ToCNYRate: new(math.NaN())}},
		{"brave", OperationalSupplierPricing{Currency: "CNY", UnitPrice: map[string]float64{"requests": -1}}},
	} {
		require.Error(t, validateOperationalSupplierPricing(map[string]OperationalSupplierPricing{tc.provider: tc.price}))
	}
}
