package config

import (
	"fmt"
	"strings"
)

func validateOperationalSupplierPricing(prices map[string]OperationalSupplierPricing) error {
	for provider, price := range prices {
		switch provider {
		case "brave", "tavily", "exa", "openai", "typesafe":
		default:
			return fmt.Errorf("pricing.operational_suppliers: unsupported provider %q", provider)
		}
		currency := strings.ToUpper(strings.TrimSpace(price.Currency))
		if len(currency) != 3 || strings.ContainsFunc(currency, func(r rune) bool { return r < 'A' || r > 'Z' }) {
			return fmt.Errorf("pricing.operational_suppliers.%s.currency must be a three-letter currency code", provider)
		}
		if price.ToCNYRate != nil && !(*price.ToCNYRate > 0 && *price.ToCNYRate < 1e18) {
			return fmt.Errorf("pricing.operational_suppliers.%s.to_cny_rate must be positive and finite", provider)
		}
		if !validOperationalSupplierUnits(provider, price.UnitPrice) {
			return fmt.Errorf("pricing.operational_suppliers.%s.unit_price has incompatible units", provider)
		}
		for unit, amount := range price.UnitPrice {
			if !(amount >= 0 && amount < 1e18) {
				return fmt.Errorf("pricing.operational_suppliers.%s.unit_price.%s must be nonnegative and finite", provider, unit)
			}
		}
		price.Currency = currency
		prices[provider] = price
	}
	return nil
}

func validOperationalSupplierUnits(provider string, prices map[string]float64) bool {
	_, requests := prices["requests"]
	_, credits := prices["credits"]
	_, input := prices["input_tokens"]
	_, output := prices["output_tokens"]
	switch len(prices) {
	case 0:
		return true
	case 1:
		return requests || (credits && provider == "tavily")
	case 2:
		return input && output && (provider == "openai" || provider == "typesafe")
	default:
		return false
	}
}
