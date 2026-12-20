package service

import (
	"strings"
	"testing"
)

func TestLedgerOperationIDScopesUserOperationKindAndKey(t *testing.T) {
	a := LedgerOperationID("admin-balance", "7", "add", "recharge", "same-key")
	b := LedgerOperationID("admin-balance", "8", "add", "recharge", "same-key")
	c := LedgerOperationID("admin-balance", "7", "add", "gift", "same-key")
	if a == b || a == c {
		t.Fatalf("scoped operation ids collided: a=%q b=%q c=%q", a, b, c)
	}
	if !strings.Contains(a, "same-key") {
		t.Fatalf("short operation id should retain the source key: %q", a)
	}
}

func TestLedgerOperationIDHashesLongKeysWithinDatabaseLimit(t *testing.T) {
	longKey := strings.Repeat("x", 256)
	a := LedgerOperationID("admin-balance", "7", "add", "gift", longKey)
	b := LedgerOperationID("admin-balance", "7", "add", "gift", longKey)
	if a != b {
		t.Fatalf("long operation id is not deterministic: %q != %q", a, b)
	}
	if len(a) > walletLedgerOperationIDMaxLength {
		t.Fatalf("operation id exceeds database limit: %d", len(a))
	}
	if !strings.HasPrefix(a, "ledger-v1:") {
		t.Fatalf("long operation id should use the versioned digest form: %q", a)
	}
}

func TestRedeemAdjustmentCountsAsRechargeRequiresExplicitKind(t *testing.T) {
	if redeemAdjustmentCountsAsRecharge(&RedeemCode{}) {
		t.Fatal("legacy or untyped balance codes must not count as recharge")
	}
	nilKind := ""
	if redeemAdjustmentCountsAsRecharge(&RedeemCode{AdjustmentKind: &nilKind}) {
		t.Fatal("empty adjustment kind must not count as recharge")
	}
	recharge := AdjustmentKindRecharge
	if !redeemAdjustmentCountsAsRecharge(&RedeemCode{AdjustmentKind: &recharge}) {
		t.Fatal("explicit recharge kind should count as recharge")
	}
}
