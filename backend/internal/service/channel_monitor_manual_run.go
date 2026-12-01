package service

import (
	"context"
	"errors"
	"time"

	infraerrors "github.com/Wei-Shaw/sub2api/internal/pkg/errors"
)

const channelMonitorRunRetention = 15 * time.Minute
const channelMonitorRetainedRuns = 256

var (
	ErrChannelMonitorWorkerBusy     = infraerrors.ServiceUnavailable("CHANNEL_MONITOR_WORKER_BUSY", "Channel monitor workers are busy")
	ErrChannelMonitorRunFailed      = infraerrors.InternalServer("CHANNEL_MONITOR_RUN_FAILED", "Channel monitor run failed")
	ErrChannelMonitorRunNotFound    = infraerrors.NotFound("CHANNEL_MONITOR_RUN_NOT_FOUND", "Channel monitor run expired or was not found")
	ErrChannelMonitorReleasePending = infraerrors.ServiceUnavailable("CHANNEL_MONITOR_RELEASE_PENDING", "The public gateway is still opening after deployment")
)

type ChannelMonitorRunStatus struct {
	RunID   string
	Status  string
	Results []*CheckResult
	Error   string
}

type channelMonitorRun struct {
	id         string
	monitorID  int64
	done       chan struct{}
	cancel     context.CancelFunc
	finishedAt time.Time
	results    []*CheckResult
	err        error
}

func (run *channelMonitorRun) snapshot() ChannelMonitorRunStatus {
	status := ChannelMonitorRunStatus{RunID: run.id, Status: "running"}
	select {
	case <-run.done:
		if run.err != nil {
			status.Status = "failed"
			status.Error = infraerrors.FromError(run.err).Message
			if errors.Is(run.err, context.Canceled) {
				status.Error = "Channel monitor run was cancelled"
			}
		} else {
			status.Status = "completed"
			status.Results = run.results
		}
	default:
	}
	return status
}

func (r *ChannelMonitorRunner) finishRun(run *channelMonitorRun) {
	run.cancel()
	r.inFlightMu.Lock()
	defer r.inFlightMu.Unlock()
	delete(r.inFlight, run.monitorID)
	run.finishedAt = time.Now()
	var oldest *channelMonitorRun
	for id, previous := range r.recentRuns {
		if run.finishedAt.Sub(previous.finishedAt) >= channelMonitorRunRetention {
			delete(r.recentRuns, id)
		} else if oldest == nil || previous.finishedAt.Before(oldest.finishedAt) {
			oldest = previous
		}
	}
	if len(r.recentRuns) >= channelMonitorRetainedRuns && oldest != nil {
		delete(r.recentRuns, oldest.id)
	}
	r.recentRuns[run.id] = run
	close(run.done)
}

func (r *ChannelMonitorRunner) getRun(monitorID int64, runID string) (ChannelMonitorRunStatus, error) {
	r.inFlightMu.Lock()
	defer r.inFlightMu.Unlock()
	if run := r.inFlight[monitorID]; run != nil && run.id == runID {
		return run.snapshot(), nil
	}
	if run := r.recentRuns[runID]; run != nil && run.monitorID == monitorID && time.Since(run.finishedAt) < channelMonitorRunRetention {
		return run.snapshot(), nil
	}
	return ChannelMonitorRunStatus{}, ErrChannelMonitorRunNotFound
}

func (s *ChannelMonitorService) submitManualRun(ctx context.Context, id int64) (*channelMonitorRun, error) {
	rt := s.probeRuntime(ctx)
	if !rt.Enabled {
		return nil, ErrChannelMonitorDisabled
	}
	if !rt.ActiveProbesAllowed() {
		return nil, ErrChannelMonitorActiveProbesRetired
	}
	m, err := s.repo.GetByID(ctx, id)
	if err != nil {
		return nil, err
	}
	if err := checkChannelMonitorReleaseReady(m); err != nil {
		return nil, err
	}
	runner, ok := s.scheduler.(*ChannelMonitorRunner)
	if !ok {
		return nil, ErrChannelMonitorWorkerBusy
	}
	run, _, err := runner.submitRun(ctx, id, m.Name, "manual")
	return run, err
}

func (s *ChannelMonitorService) StartManualRun(ctx context.Context, id int64) (ChannelMonitorRunStatus, error) {
	run, err := s.submitManualRun(ctx, id)
	if err != nil {
		return ChannelMonitorRunStatus{}, err
	}
	return run.snapshot(), nil
}

func (s *ChannelMonitorService) WaitManualRun(ctx context.Context, id int64) ([]*CheckResult, error) {
	run, err := s.submitManualRun(ctx, id)
	if err != nil {
		return nil, err
	}
	select {
	case <-run.done:
		return run.results, run.err
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func (s *ChannelMonitorService) GetManualRun(id int64, runID string) (ChannelMonitorRunStatus, error) {
	runner, ok := s.scheduler.(*ChannelMonitorRunner)
	if !ok {
		return ChannelMonitorRunStatus{}, ErrChannelMonitorRunNotFound
	}
	return runner.getRun(id, runID)
}

func checkChannelMonitorReleaseReady(m *ChannelMonitor) error {
	if m.CredentialMode == ChannelMonitorCredentialManagedLocal && defaultCheckMode(m.CheckMode) != MonitorCheckModeQuota {
		if delay, ready := channelMonitorManagedProbeDelay(m.ID); !ready || delay > 0 {
			return ErrChannelMonitorReleasePending
		}
	}
	return nil
}
