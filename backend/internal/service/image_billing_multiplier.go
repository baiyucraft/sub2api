package service

import "math"

func resolveImageRateMultiplier(apiKey *APIKey, effectiveGroupMultiplier float64) float64 {
	if apiKey != nil && apiKey.Group != nil && apiKey.Group.ImageRateIndependent {
		if apiKey.Group.ImageRateMultiplier < 0 {
			return 0
		}
		return apiKey.Group.ImageRateMultiplier
	}
	return effectiveGroupMultiplier
}

// resolveImageRateMultiplierForUser preserves an explicit user/group zero
// override even when the group has an independent image multiplier. The
// independent image setting is a group-level fallback; it must not turn a
// deliberately free user request back into a charge.
func resolveImageRateMultiplierForUser(apiKey *APIKey, effectiveGroupMultiplier float64, explicitZero bool) float64 {
	if explicitZero {
		return 0
	}
	return resolveImageRateMultiplier(apiKey, effectiveGroupMultiplier)
}

// Only split generated-image requests with priced image tokens. An image model
// name alone must not switch a text-only bill to the independent multiplier.
func independentImageTokenRateApplies(apiKey *APIKey, cost *CostBreakdown) bool {
	return apiKey != nil && apiKey.Group != nil && apiKey.Group.ImageRateIndependent &&
		cost != nil && cost.BillingMode == string(BillingModeToken) &&
		(cost.ImageInputCost > 0 || cost.ImageOutputCost > 0)
}

// Apply the split after tier, time and reasoning prices have been resolved and
// before adding search surcharges. TotalCost remains the unscaled upstream cost.
func applyIndependentImageTokenRate(apiKey *APIKey, cost *CostBreakdown, tokenRate, imageRate float64) {
	if !independentImageTokenRateApplies(apiKey, cost) {
		return
	}
	nonImage := cost.InputCost + cost.OutputCost + cost.CacheCreationCost + cost.CacheReadCost
	images := cost.ImageInputCost + cost.ImageOutputCost
	cost.ActualCost = nonImage*math.Max(tokenRate, 0) + images*math.Max(imageRate, 0)
}

// Image-generation rows snapshot the active image rate. For mixed token bills
// ActualCost includes the separately rated text and cache components.
func imageUsageRateMultiplier(apiKey *APIKey, cost *CostBreakdown, tokenRate, imageRate float64) float64 {
	if cost == nil || cost.BillingMode != string(BillingModeToken) || independentImageTokenRateApplies(apiKey, cost) {
		return imageRate
	}
	return tokenRate
}

func resolveVideoRateMultiplier(apiKey *APIKey, effectiveGroupMultiplier float64) float64 {
	if apiKey != nil && apiKey.Group != nil && apiKey.Group.VideoRateIndependent {
		if apiKey.Group.VideoRateMultiplier < 0 {
			return 0
		}
		return apiKey.Group.VideoRateMultiplier
	}
	return effectiveGroupMultiplier
}

func resolveVideoRateMultiplierForUser(apiKey *APIKey, effectiveGroupMultiplier float64, explicitZero bool) float64 {
	if explicitZero {
		return 0
	}
	return resolveVideoRateMultiplier(apiKey, effectiveGroupMultiplier)
}
