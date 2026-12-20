package service

import (
	"context"
	"encoding/json"
	"errors"
	"net/netip"
	"slices"
	"strings"

	infraerrors "github.com/Wei-Shaw/sub2api/internal/pkg/errors"
)

const (
	MaxRegistrationIPRules       = 20000
	MaxRegistrationIPImportBytes = 1 << 20
)

var ErrRegistrationIPBlocked = infraerrors.Forbidden("REGISTRATION_IP_BLOCKED", "Registration is unavailable from this network.")

type registrationIPKey struct{}

// WithRegistrationIP carries only the trusted-proxy result, independent of the
// legacy forwarded-header switch used for session binding and API keys.
func WithRegistrationIP(ctx context.Context, address string) context.Context {
	return context.WithValue(ctx, registrationIPKey{}, address)
}

type RegistrationIPBlacklist struct {
	Entries []string `json:"entries"`
	Max     int      `json:"max"`
}

type RegistrationIPIssue struct {
	Line   int    `json:"line"`
	Reason string `json:"reason"`
}

type RegistrationIPImport struct {
	RegistrationIPBlacklist
	Added      int                   `json:"added"`
	Duplicates int                   `json:"duplicates"`
	Invalid    int                   `json:"invalid"`
	Issues     []RegistrationIPIssue `json:"issues"`
}

// Keep address families separate. In particular, an IPv6 /0 must not also
// match IPv4. Never silently mask host bits to form a wider rule.
func parseRegistrationIPRule(value string) (netip.Prefix, string) {
	if len(value) > 64 {
		return netip.Prefix{}, "too_long"
	}
	if strings.Contains(value, "%") {
		return netip.Prefix{}, "zone"
	}
	if !strings.Contains(value, "/") {
		addr, err := netip.ParseAddr(value)
		if err != nil {
			return netip.Prefix{}, "invalid_ip"
		}
		addr = addr.Unmap()
		return netip.PrefixFrom(addr, addr.BitLen()), ""
	}
	prefix, err := netip.ParsePrefix(value)
	if err != nil {
		return netip.Prefix{}, "invalid_cidr"
	}
	if prefix.Addr().Is4In6() {
		if prefix.Bits() < 96 {
			return netip.Prefix{}, "mapped_prefix"
		}
		prefix = netip.PrefixFrom(prefix.Addr().Unmap(), prefix.Bits()-96)
	}
	if prefix != prefix.Masked() {
		return netip.Prefix{}, "host_bits"
	}
	return prefix, ""
}

func registrationIPRuleString(prefix netip.Prefix) string {
	if prefix.IsSingleIP() {
		return prefix.Addr().String()
	}
	return prefix.String()
}

type registrationIPIndex struct {
	raw       string
	entries   []string
	addresses map[netip.Addr]struct{}
	networks  []netip.Prefix
}

// Read the authoritative value on each registration attempt. Cache only the
// compiled representation of those exact bytes, never a TTL-based allow/deny.
func (s *SettingService) registrationIPIndex(ctx context.Context) (*registrationIPIndex, error) {
	raw, err := s.settingRepo.GetValue(ctx, SettingKeyRegistrationIPBlacklist)
	if errors.Is(err, ErrSettingNotFound) {
		return &registrationIPIndex{entries: []string{}}, nil
	}
	if err != nil {
		return nil, ErrServiceUnavailable
	}
	if cached := s.registrationIPCache.Load(); cached != nil && cached.raw == raw {
		return cached, nil
	}
	idx := &registrationIPIndex{raw: raw, addresses: make(map[netip.Addr]struct{})}
	if json.Unmarshal([]byte(raw), &idx.entries) != nil || idx.entries == nil || len(idx.entries) > MaxRegistrationIPRules {
		return nil, ErrServiceUnavailable
	}
	for _, entry := range idx.entries {
		rule, reason := parseRegistrationIPRule(entry)
		if reason != "" || registrationIPRuleString(rule) != entry {
			return nil, ErrServiceUnavailable
		}
		if rule.IsSingleIP() {
			idx.addresses[rule.Addr()] = struct{}{}
		} else {
			idx.networks = append(idx.networks, rule)
		}
	}
	s.registrationIPCache.Store(idx)
	return idx, nil
}

func (s *AuthService) checkRegistrationIP(ctx context.Context) error {
	if s == nil || s.settingService == nil || s.settingService.settingRepo == nil {
		return ErrServiceUnavailable
	}
	idx, err := s.settingService.registrationIPIndex(ctx)
	if err != nil || len(idx.entries) == 0 {
		return err
	}
	source, _ := ctx.Value(registrationIPKey{}).(string)
	addr, err := netip.ParseAddr(source)
	if err != nil {
		return ErrServiceUnavailable
	}
	addr = addr.WithZone("").Unmap()
	if _, blocked := idx.addresses[addr]; blocked {
		return ErrRegistrationIPBlocked
	}
	for _, network := range idx.networks {
		if network.Contains(addr) {
			return ErrRegistrationIPBlocked
		}
	}
	return nil
}

func (s *SettingService) GetRegistrationIPBlacklist(ctx context.Context) (*RegistrationIPBlacklist, error) {
	idx, err := s.registrationIPIndex(ctx)
	if err != nil {
		return nil, err
	}
	return &RegistrationIPBlacklist{Entries: slices.Clone(idx.entries), Max: MaxRegistrationIPRules}, nil
}

type registrationIPWriter interface {
	CompareAndSwapRegistrationIPBlacklist(ctx context.Context, previous, next string) (bool, error)
}

func (s *SettingService) saveRegistrationIPBlacklist(ctx context.Context, previous string, entries []string) error {
	writer, ok := s.settingRepo.(registrationIPWriter)
	if !ok {
		return ErrServiceUnavailable
	}
	data, err := json.Marshal(entries)
	if err != nil {
		return ErrServiceUnavailable
	}
	saved, err := writer.CompareAndSwapRegistrationIPBlacklist(ctx, previous, string(data))
	if err != nil {
		return ErrServiceUnavailable
	}
	if !saved {
		return infraerrors.Conflict("REGISTRATION_IP_CONFLICT", "The list changed. Reload and retry.")
	}
	s.registrationIPCache.Store(nil)
	return nil
}

func (s *SettingService) ImportRegistrationIPs(ctx context.Context, text string) (*RegistrationIPImport, error) {
	if len(text) > MaxRegistrationIPImportBytes {
		return nil, infraerrors.BadRequest("REGISTRATION_IP_INPUT_LIMIT", "Input exceeds 1 MiB.")
	}
	text = strings.TrimPrefix(text, "\uFEFF")
	text = strings.ReplaceAll(strings.ReplaceAll(text, "\r\n", "\n"), "\r", "\n")
	if strings.TrimSpace(text) == "" {
		return nil, infraerrors.BadRequest("REGISTRATION_IP_EMPTY", "Enter an IP address or CIDR.")
	}
	if strings.Count(strings.TrimRight(text, "\n"), "\n") >= MaxRegistrationIPRules {
		return nil, infraerrors.BadRequest("REGISTRATION_IP_INPUT_LIMIT", "Input exceeds 20000 lines.")
	}
	idx, err := s.registrationIPIndex(ctx)
	if err != nil {
		return nil, err
	}
	result := &RegistrationIPImport{
		RegistrationIPBlacklist: RegistrationIPBlacklist{Entries: slices.Clone(idx.entries), Max: MaxRegistrationIPRules},
		Issues:                  []RegistrationIPIssue{},
	}
	seen := make(map[string]struct{}, len(idx.entries))
	for _, entry := range idx.entries {
		seen[entry] = struct{}{}
	}
	line := 0
	for value := range strings.SplitSeq(text, "\n") {
		line++
		value = strings.TrimSpace(value)
		if value == "" {
			continue
		}
		rule, reason := parseRegistrationIPRule(value)
		if reason != "" {
			result.Invalid++
			result.Issues = append(result.Issues, RegistrationIPIssue{Line: line, Reason: reason})
			continue
		}
		entry := registrationIPRuleString(rule)
		if _, exists := seen[entry]; exists {
			result.Duplicates++
			result.Issues = append(result.Issues, RegistrationIPIssue{Line: line, Reason: "duplicate"})
			continue
		}
		seen[entry] = struct{}{}
		result.Entries = append(result.Entries, entry)
		result.Added++
	}
	if len(result.Entries) > MaxRegistrationIPRules {
		return nil, infraerrors.BadRequest("REGISTRATION_IP_FULL", "List would exceed 20000 rules. No changes saved.")
	}
	if result.Added > 0 {
		if err := s.saveRegistrationIPBlacklist(ctx, idx.raw, result.Entries); err != nil {
			return nil, err
		}
	}
	return result, nil
}

func (s *SettingService) RemoveRegistrationIP(ctx context.Context, entry string) (*RegistrationIPBlacklist, error) {
	rule, reason := parseRegistrationIPRule(strings.TrimSpace(entry))
	if reason != "" {
		return nil, infraerrors.BadRequest("REGISTRATION_IP_INVALID", "Invalid IP address or CIDR.")
	}
	idx, err := s.registrationIPIndex(ctx)
	if err != nil {
		return nil, err
	}
	entries := slices.Clone(idx.entries)
	if i := slices.Index(entries, registrationIPRuleString(rule)); i >= 0 {
		entries = slices.Delete(entries, i, i+1)
		if err := s.saveRegistrationIPBlacklist(ctx, idx.raw, entries); err != nil {
			return nil, err
		}
	}
	return &RegistrationIPBlacklist{Entries: entries, Max: MaxRegistrationIPRules}, nil
}
