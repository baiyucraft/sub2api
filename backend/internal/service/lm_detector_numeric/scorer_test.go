package lm_detector_numeric

import (
	"math"
	"strconv"
	"strings"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/service/modeltrace_numeric"
)

func TestLookupTarget(t *testing.T) {
	for name, want := range map[string]Target{
		" GPT-6.2-SOL ":    {ID: "gpt-6.2-sol", Family: "gpt"},
		"gpt-6.2-astra":    {ID: "gpt-6.2-astra", Family: "gpt"},
		"gpt-6.1-terra":    {ID: "gpt-6.1-terra", Family: "gpt"},
		"glm-5.4":          {ID: "glm-5.4", Family: "glm"},
		"claude-opus-5-5":  {ID: "claude-opus-5.5", Family: "claude"},
		"claude-haiku-4.5": {ID: "claude-haiku-4.5", Family: "claude"},
	} {
		if got, ok := LookupTarget(name); !ok || got != want {
			t.Errorf("LookupTarget(%q) = %#v, %t; want %#v", name, got, ok, want)
		}
	}
	for _, name := range []string{"gpt-6.1-sol", "gpt-6-astra/6.1-sol", "claude-haiku-4-5-20251001", "gpt-6.2"} {
		if got, ok := LookupTarget(name); ok {
			t.Errorf("LookupTarget(%q) returned %#v", name, got)
		}
	}
}

func TestAnalyzeMatchesUpstreamRobustReference(t *testing.T) {
	outputs := make([]modeltrace_numeric.Output, 3)
	for i, sample := range []struct{ size, multiplier, offset, expected int }{
		{220, 73, 19, 292}, {180, 47, 101, 308}, {180, 29, 7, 324},
	} {
		numbers := make([]string, sample.size)
		for j := range numbers {
			numbers[j] = strconv.Itoa((j*sample.multiplier+sample.offset)%355 + 1)
		}
		outputs[i] = modeltrace_numeric.Output{Text: strings.Join(numbers, " "), ExpectedCount: sample.expected}
	}
	result, err := Analyze(outputs, "claude-opus-5-5")
	if err != nil {
		t.Fatal(err)
	}
	if result.Status != "reference_only" || result.SourceCommit != SourceCommit || !result.TargetPresent || result.UsedOutputs != 3 || len(result.Candidates) != 76 {
		t.Fatalf("unexpected result: status=%s commit=%s target=%t outputs=%d candidates=%d", result.Status, result.SourceCommit, result.TargetPresent, result.UsedOutputs, len(result.Candidates))
	}
	// Generated independently by lm-detector's robustScoreNumbers at SourceCommit
	// with the upstream bank and its three-answer temperature.
	for i, want := range []struct {
		model          string
		score, support float64
	}{
		{"kimi-k3.1-pro", 1.9779354493517385, .5843652311452637},
		{"claude-opus-5.5", 1.736419180730291, .17787553672775652},
		{"kimi-k3", 1.6322136344314155, .1064720773803412},
	} {
		got := result.Candidates[i]
		if got.Model != want.model || math.Abs(got.Score-want.score) > 1e-10 || math.Abs(got.ClosedSetSupport-want.support) > 1e-10 {
			t.Errorf("candidate %d = %#v; want %#v", i, got, want)
		}
	}
	missing, err := Analyze(outputs, "gpt-6.1-sol")
	if err != nil || missing.TargetPresent || missing.Status != "unknown" || missing.Reason != "target_not_in_closed_set" {
		t.Fatalf("missing exact candidate yielded status=%s reason=%s present=%t error=%v", missing.Status, missing.Reason, missing.TargetPresent, err)
	}
}
