package service

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/tlsfingerprint"
	"github.com/stretchr/testify/require"
)

type confidenceRunnerRepository struct {
	*fingerprintOnlyProbeRepo
	keys             []UpstreamKey
	schedule         map[int64]ConfidenceProbeSchedule
	claimed          ConfidenceFingerprintIdentity
	finishedIdentity ConfidenceFingerprintIdentity
	evidence         ConfidenceFingerprintEvidence
	claims           int
	claimInterval    time.Duration
}

func (r *confidenceRunnerRepository) ListAllKeysForHealth(context.Context) ([]UpstreamKey, error) {
	return r.keys, nil
}

func (r *confidenceRunnerRepository) LoadConfidenceProbeSchedule(_ context.Context, ids []int64) (map[int64]ConfidenceProbeSchedule, error) {
	result := make(map[int64]ConfidenceProbeSchedule, len(ids))
	for _, id := range ids {
		result[id] = r.schedule[id]
	}
	return result, nil
}

func (r *confidenceRunnerRepository) ClaimDueConfidenceFingerprint(_ context.Context, id int64, identity ConfidenceFingerprintIdentity, now time.Time, interval time.Duration) (*ConfidenceFingerprintAttempt, error) {
	r.claims++
	r.claimed = identity
	r.claimInterval = interval
	if !r.schedule[id].due(now, interval) {
		return nil, nil
	}
	return r.fingerprintAttempt, nil
}

func (r *confidenceRunnerRepository) FinishConfidenceFingerprint(ctx context.Context, _ int64, _ *ConfidenceFingerprintAttempt, identity ConfidenceFingerprintIdentity, evidence ConfidenceFingerprintEvidence, _ time.Time) error {
	r.evidence = evidence
	r.finishedIdentity = identity
	return ctx.Err()
}

type confidenceRunnerProber func(context.Context, *Account, string) (UpstreamHealthProbeResult, error)

func (p confidenceRunnerProber) RunUpstreamHealthProbe(ctx context.Context, account *Account, model string) (UpstreamHealthProbeResult, error) {
	return p(ctx, account, model)
}

func confidenceRunnerSettings(t *testing.T, timeout string) *SettingService {
	t.Helper()
	models := DefaultUpstreamProbeModels()
	models.Additional[PlatformGrok] = "grok-4.7"
	raw, err := json.Marshal(models)
	require.NoError(t, err)
	return NewSettingService(&upstreamManagementSettingRepoStub{values: map[string]string{
		SettingKeyUpstreamProbeModels:            string(raw),
		settingKeyUpstreamConfidenceProbeTimeout: timeout,
	}}, nil)
}

func confidenceRunnerAccount(keyID int64) Account {
	return Account{ID: keyID + 100, Type: AccountTypeAPIKey, Platform: PlatformGrok, UpstreamKeyID: int64Ptr(keyID),
		Credentials: map[string]any{"api_key": "test-key", "base_url": "https://test.example"}}
}

func TestUpstreamConfidenceProbeEligibleOrderAndRecheck(t *testing.T) {
	ctx := context.Background()
	now := time.Now().UTC()
	keys := []UpstreamKey{
		{ID: 990501, Status: StatusActive, BoundAccountCount: 1},
		{ID: 990502, Status: StatusActive, BoundAccountCount: 1},
		{ID: 990503, Status: StatusActive, BoundAccountCount: 1},
		{ID: 990504, Status: StatusActive, BoundAccountCount: 1},
		{ID: 990505, Status: StatusActive, BoundAccountCount: 1},
		{ID: 990506, Status: StatusActive, BoundAccountCount: 1, ObservationEnabledKnown: true, ObservationEnabled: false},
	}
	accounts := &confidenceBatchAccountRepo{healthProbeAccountRepo: &healthProbeAccountRepo{}, accounts: make(map[int64][]Account)}
	for _, key := range keys {
		accounts.accounts[key.ID] = []Account{confidenceRunnerAccount(key.ID)}
	}
	accounts.accounts[990501][0].Credentials["model_mapping"] = map[string]any{"grok-4.7": "grok-unknown-model"}
	repo := &confidenceRunnerRepository{
		fingerprintOnlyProbeRepo: &fingerprintOnlyProbeRepo{healthProbeLockRepo: &healthProbeLockRepo{key: keys[0]}},
		keys:                     keys,
		schedule: map[int64]ConfidenceProbeSchedule{
			990502: {LastAttempt: now.Add(-time.Hour)},
			990503: {LastAttempt: now.Add(-2 * time.Hour)},
			990505: {LastAttempt: now.Add(-3 * time.Hour), LeaseExpires: now.Add(time.Second)},
		},
	}
	service := NewUpstreamConfigService(repo, nil, accounts)
	service.SetHealthProbeDependencies(confidenceRunnerProber(func(context.Context, *Account, string) (UpstreamHealthProbeResult, error) {
		t.Fatal("an ineligible or no-longer-due key must not be dispatched")
		return UpstreamHealthProbeResult{}, nil
	}), confidenceRunnerSettings(t, "60"))

	ids, err := service.listDueConfidenceProbeKeys(ctx, now, 2)
	require.NoError(t, err)
	require.Equal(t, []int64{990504, 990503}, ids)
	require.Equal(t, 1, accounts.batchCalls)
	require.Zero(t, accounts.singleCalls)
	require.NoError(t, service.probeDueConfidenceKey(ctx, keys[0].ID))
	require.Zero(t, repo.claims, "a missing baseline must be checked before claiming")

	repo.key = keys[3]
	repo.schedule[keys[3].ID] = ConfidenceProbeSchedule{LastAttempt: time.Now().UTC()}
	require.NoError(t, service.probeDueConfidenceKey(ctx, keys[3].ID))
	require.Equal(t, 1, repo.claims, "the CAS verifies eligibility after queue selection")
}

func TestUpstreamConfidenceProbeUsesBoundPlatformIntervalForSelectionAndClaim(t *testing.T) {
	const keyID int64 = 990507
	ctx := context.Background()
	now := time.Now().UTC()
	keyPlatform := PlatformOpenAI
	key := UpstreamKey{ID: keyID, Status: StatusActive, BoundAccountCount: 1, Platform: &keyPlatform}
	accounts := &confidenceBatchAccountRepo{healthProbeAccountRepo: &healthProbeAccountRepo{}, accounts: map[int64][]Account{
		keyID: {confidenceRunnerAccount(keyID)},
	}}
	repo := &confidenceRunnerRepository{
		fingerprintOnlyProbeRepo: &fingerprintOnlyProbeRepo{healthProbeLockRepo: &healthProbeLockRepo{key: key}},
		keys:                     []UpstreamKey{key},
		schedule:                 map[int64]ConfidenceProbeSchedule{keyID: {LastAttempt: now.Add(-10 * time.Minute)}},
	}
	svc := NewUpstreamConfigService(repo, nil, accounts)
	settings := confidenceRunnerSettings(t, "60")
	settingsRepo := settings.settingRepo.(*upstreamManagementSettingRepoStub)
	settingsRepo.values[SettingKeyUpstreamProbeIntervalSeconds] = "300"
	svc.SetHealthProbeDependencies(confidenceRunnerProber(func(context.Context, *Account, string) (UpstreamHealthProbeResult, error) {
		t.Fatal("an ineligible key must not be dispatched")
		return UpstreamHealthProbeResult{}, nil
	}), settings)

	ids, err := svc.listDueConfidenceProbeKeys(ctx, now, 2)
	require.NoError(t, err)
	require.Equal(t, []int64{keyID}, ids)

	settingsRepo.values[SettingKeyUpstreamProbeIntervalsByPlatform] = `{"grok":900}`
	require.NoError(t, svc.probeDueConfidenceKey(ctx, keyID))
	require.Equal(t, 1, repo.claims)
	require.Equal(t, 15*time.Minute, repo.claimInterval)

	ids, err = svc.listDueConfidenceProbeKeys(ctx, now, 2)
	require.NoError(t, err)
	require.Empty(t, ids)
}

func TestUpstreamConfidenceProbeTimeoutNeverWritesHealth(t *testing.T) {
	const keyID int64 = 990511
	ctx := context.Background()
	account := confidenceRunnerAccount(keyID)
	platform := PlatformGrok
	repo := &confidenceRunnerRepository{
		fingerprintOnlyProbeRepo: &fingerprintOnlyProbeRepo{
			healthProbeLockRepo: &healthProbeLockRepo{key: UpstreamKey{ID: keyID, Status: StatusActive, BoundAccountCount: 1, Platform: &platform}},
			fingerprintAttempt:  &ConfidenceFingerprintAttempt{Method: "modeltrace_numeric", MethodSequence: 3, Sequence: 3},
		},
	}
	service := NewUpstreamConfigService(repo, nil, &healthProbeAccountRepo{account: account})
	settings := confidenceRunnerSettings(t, "75")
	started := make(chan time.Duration, 1)
	release := make(chan struct{})
	service.SetHealthProbeDependencies(confidenceRunnerProber(func(ctx context.Context, account *Account, model string) (UpstreamHealthProbeResult, error) {
		attempt, _ := ctx.Value(confidenceFingerprintAttemptContextKey{}).(*ConfidenceFingerprintAttempt)
		result := UpstreamHealthProbeResult{Model: model, Protocol: upstreamHealthProbeProtocolGrok}
		if attempt == nil {
			result.Result, result.Reason = "success", "probe_succeeded"
			return result, nil
		}
		deadline, _ := ctx.Deadline()
		started <- time.Until(deadline)
		<-release
		result.Result, result.Reason = "timeout", "probe_timeout"
		status, ttft, elapsed := 200, int64(24911), int64(75000)
		result.HTTPStatus, result.TTFTMs, result.DurationMs = &status, &ttft, &elapsed
		return result, context.DeadlineExceeded
	}), settings)
	complete := make(chan error, 1)
	go func() { complete <- service.probeDueConfidenceKey(ctx, keyID) }()
	select {
	case budget := <-started:
		require.Greater(t, budget, 74*time.Second)
		require.LessOrEqual(t, budget, 75*time.Second)
	case <-time.After(2 * time.Second):
		t.Fatal("confidence probe did not start")
	}

	health, err := service.ProbeKey(ctx, keyID)
	require.NoError(t, err)
	require.Equal(t, "success", health.LastProbeStatus)
	close(release)
	require.NoError(t, <-complete)
	require.Equal(t, health, GlobalUpstreamHealthRegistry().Snapshot(keyID))
	require.Len(t, repo.histories[keyID], 1)
	require.Equal(t, repo.claimed, repo.finishedIdentity)
	require.Equal(t, "after_first_token", repo.evidence.Observation.Phase)
	require.Equal(t, "timeout", repo.evidence.Observation.Result)
	require.Equal(t, 2, repo.evidence.ChallengeIndex)
	require.Empty(t, repo.evidence.Numbers)
}

func TestUpstreamConfidenceProbeRunnerSkipsBusyTicksAndCancels(t *testing.T) {
	provider := &confidenceRunnerCycleProvider{started: make(chan int64, 4)}
	runner := &UpstreamConfidenceProbeRunner{provider: provider, interval: 5 * time.Millisecond}
	runner.Start(context.Background())
	t.Cleanup(runner.Stop)
	for range upstreamConfidenceProbeBudget {
		select {
		case <-provider.started:
		case <-time.After(time.Second):
			t.Fatal("expected two concurrent probe requests")
		}
	}
	require.Never(t, func() bool { return provider.cycles.Load() > 1 || len(provider.started) > 0 }, 35*time.Millisecond, time.Millisecond)
	runner.Stop()
	require.EqualValues(t, upstreamConfidenceProbeBudget, provider.cancelled.Load())
}

func TestUpstreamConfidenceProbeBudgetIncludesStreamTermination(t *testing.T) {
	const keyID int64 = 990521
	account := confidenceRunnerAccount(keyID)
	identity, protocol, distribution, reason := resolveUpstreamConfidenceProbe(&account, "grok-4.7")
	require.Empty(t, reason)
	require.NotEmpty(t, identity.Fingerprint)
	attempt := &ConfidenceFingerprintAttempt{Method: "modeltrace_numeric", MethodSequence: 3, Sequence: 3}
	// Compress seconds into ten-millisecond units to exercise the real SSE
	// parser and deadline without requiring a minute per test fixture.
	const second = 10 * time.Millisecond
	repo := &confidenceRunnerRepository{}
	stream := &confidenceProbeStreamTransport{finish: 35 * second}
	svc := &UpstreamConfigService{accountProber: &AccountTestService{httpUpstream: stream}}
	err := svc.runClaimedConfidenceProbe(context.Background(), repo, keyID, &account, "grok-4.7", identity, protocol, distribution, attempt, 60*second)
	require.NoError(t, err)
	require.Equal(t, 1, stream.requests)
	observation := repo.evidence.Observation
	require.NotNil(t, observation)
	require.Equal(t, "complete", observation.Phase)
	require.Equal(t, "success", observation.Result)
	require.NotNil(t, observation.SampleValid)
	require.False(t, *observation.SampleValid, "a complete stream with one number is not a valid numeric fingerprint")
	require.NotNil(t, observation.TTFTMs)
	require.EqualValues(t, 200, *observation.HTTPStatus)
	require.GreaterOrEqual(t, *observation.DurationMs, (30 * second).Milliseconds())
}

type confidenceProbeStreamTransport struct {
	finish   time.Duration
	requests int
}

func (s *confidenceProbeStreamTransport) Do(req *http.Request, _ string, _ int64, _ int) (*http.Response, error) {
	s.requests++
	stream := "data: {\"type\":\"response.output_text.delta\",\"delta\":\"42\"}\n\n"
	terminal := &confidenceProbeStreamTerminal{ctx: req.Context(), delay: s.finish}
	return &http.Response{StatusCode: http.StatusOK, Header: make(http.Header), Body: io.NopCloser(io.MultiReader(strings.NewReader(stream), terminal))}, nil
}

func (s *confidenceProbeStreamTransport) DoWithTLS(req *http.Request, proxy string, account int64, concurrency int, _ *tlsfingerprint.Profile) (*http.Response, error) {
	return s.Do(req, proxy, account, concurrency)
}

type confidenceProbeStreamTerminal struct {
	ctx    context.Context
	delay  time.Duration
	reader *strings.Reader
}

func (s *confidenceProbeStreamTerminal) Read(p []byte) (int, error) {
	if s.reader == nil {
		timer := time.NewTimer(s.delay)
		defer timer.Stop()
		select {
		case <-s.ctx.Done():
			return 0, s.ctx.Err()
		case <-timer.C:
			s.reader = strings.NewReader("data: {\"type\":\"response.completed\",\"response\":{\"status\":\"completed\"}}\n\n")
		}
	}
	return s.reader.Read(p)
}

type confidenceRunnerCycleProvider struct {
	started   chan int64
	cycles    atomic.Int32
	cancelled atomic.Int32
}

func (p *confidenceRunnerCycleProvider) listDueConfidenceProbeKeys(context.Context, time.Time, int) ([]int64, error) {
	p.cycles.Add(1)
	return []int64{1, 2, 3}, nil
}

func (p *confidenceRunnerCycleProvider) probeDueConfidenceKey(ctx context.Context, id int64) error {
	p.started <- id
	<-ctx.Done()
	p.cancelled.Add(1)
	return ctx.Err()
}

func TestConfidenceProbeObservationTimeoutStage(t *testing.T) {
	status, ttft, duration := 200, int64(24911), int64(60000)
	for _, test := range []struct {
		name   string
		result UpstreamHealthProbeResult
		err    error
		phase  string
	}{
		{"headers", UpstreamHealthProbeResult{DurationMs: &duration}, context.DeadlineExceeded, "response_headers"},
		{"first token", UpstreamHealthProbeResult{HTTPStatus: &status, DurationMs: &duration}, context.DeadlineExceeded, "before_first_token"},
		{"terminal", UpstreamHealthProbeResult{HTTPStatus: &status, TTFTMs: &ttft, DurationMs: &duration}, context.DeadlineExceeded, "after_first_token"},
		{"incomplete", UpstreamHealthProbeResult{HTTPStatus: &status, TTFTMs: &ttft, Result: "incomplete"}, errors.New("missing terminal"), "after_first_token"},
		{"complete", UpstreamHealthProbeResult{HTTPStatus: &status, TTFTMs: &ttft, Result: "success"}, nil, "complete"},
	} {
		t.Run(test.name, func(t *testing.T) {
			require.Equal(t, test.phase, confidenceProbeObservation(test.result, test.err).Phase)
		})
	}
}
