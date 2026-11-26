// Package lm_detector_numeric exposes the lm-detector reference snapshot through
// Sub2API's robust numeric scorer.
package lm_detector_numeric

import (
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"fmt"
	"io"
	"strings"
	"sync"

	"github.com/Wei-Shaw/sub2api/internal/service/modeltrace_numeric"
)

const (
	SourceCommit     = "e0472890bea827d15ca883636a77d4c10bbe843b"
	SourcePath       = "Ikaleio/lm-detector:data/unified_bank.json"
	SourceBankSHA256 = "06397f4ed64911abab9f3b05843f5e87fc92057040aa9aa43bc6f16eb242b1aa"
	BankSHA256       = "5245d38e662a2742e2075e1a89e9b66866cb29dd803d4954e6f80cd5a092e1ac"
	ArchiveSHA256    = "4e108aaf46b510cb93d65d95f921fc51ca7c29c7d927d68cf59e6b6eff2bc633"
	BaselineVersion  = "lm-detector-numeric-e047289"
)

//go:embed bank.json.gz
var bankArchive []byte

var loadBank = sync.OnceValues(func() (*modeltrace_numeric.ReferenceBank, error) {
	archiveDigest := sha256.Sum256(bankArchive)
	if hex.EncodeToString(archiveDigest[:]) != ArchiveSHA256 {
		return nil, fmt.Errorf("lm-detector bank archive checksum mismatch")
	}
	reader, err := gzip.NewReader(bytes.NewReader(bankArchive))
	if err != nil {
		return nil, fmt.Errorf("open lm-detector bank: %w", err)
	}
	defer reader.Close()
	raw, err := io.ReadAll(reader)
	if err != nil {
		return nil, fmt.Errorf("read lm-detector bank: %w", err)
	}
	return modeltrace_numeric.LoadReferenceBank(raw, SourceCommit, BankSHA256, 76)
})

// Only equivalent Claude version punctuation is mapped. Dated identifiers
// and related candidate display names do not establish alias equivalence.
var targetAliases = map[string]string{
	"claude-sonnet-4-6": "claude-sonnet-4.6",
	"claude-opus-4-6":   "claude-opus-4.6",
	"claude-opus-4-7":   "claude-opus-4.7",
	"claude-opus-4-8":   "claude-opus-4.8",
	"claude-opus-5-5":   "claude-opus-5.5",
	"claude-sonnet-5-5": "claude-sonnet-5.5",
	"claude-haiku-5-5":  "claude-haiku-5.5",
}

type Target struct {
	ID     string
	Family string
}

func canonicalTarget(model string) string {
	model = strings.ToLower(strings.TrimSpace(model))
	if canonical, ok := targetAliases[model]; ok {
		return canonical
	}
	return model
}

// LookupTarget reports exact candidate coverage, including the explicit aliases.
func LookupTarget(model string) (Target, bool) {
	bank, err := loadBank()
	if err != nil {
		return Target{}, false
	}
	id := canonicalTarget(model)
	family, ok := bank.TargetFamily(id)
	if !ok {
		return Target{}, false
	}
	return Target{ID: id, Family: family}, true
}

// Analyze ranks responses against the pinned lm-detector candidate set.
func Analyze(outputs []modeltrace_numeric.Output, model string) (modeltrace_numeric.Result, error) {
	bank, err := loadBank()
	if err != nil {
		return modeltrace_numeric.Result{}, err
	}
	return bank.Analyze(outputs, canonicalTarget(model)), nil
}
