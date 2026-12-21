package service

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestReleaseLockTwoProcesses(t *testing.T) {
	if marker := os.Getenv("SUB2API_TEST_LOCK_MARKER"); marker != "" {
		owner, err := acquireReleaseLock(marker + ".lock")
		require.NoError(t, err)
		require.NotNil(t, owner)
		defer owner.Close()
		require.NoError(t, os.WriteFile(marker, []byte("new"), 0600))
		time.Sleep(15 * time.Second)
		return
	}
	marker := filepath.Join(t.TempDir(), "marker")
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	command := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestReleaseLockTwoProcesses$")
	command.Env = append(os.Environ(), "SUB2API_TEST_LOCK_MARKER="+marker)
	require.NoError(t, command.Start())
	defer func() {
		if command.ProcessState == nil {
			_ = command.Process.Kill()
			_ = command.Wait()
		}
	}()
	candidate := &releaseActivationController{activationFile: marker, instanceID: "new"}
	require.Eventually(t, candidate.ownsMarker, 10*time.Second, 10*time.Millisecond)
	var starts atomic.Int32
	candidate.register(func() error { starts.Add(1); return nil })
	startReleaseController(t, candidate)
	require.Never(t, candidate.ready.Load, 1200*time.Millisecond, 10*time.Millisecond)
	require.Zero(t, starts.Load())
	require.NoError(t, command.Process.Kill())
	require.Error(t, command.Wait())
	require.Eventually(t, candidate.ready.Load, 4*time.Second, 10*time.Millisecond)
	require.EqualValues(t, 1, starts.Load())
}

func TestReleaseBackgroundRestartRequiresMatchingMarker(t *testing.T) {
	marker := filepath.Join(t.TempDir(), "marker")
	require.NoError(t, os.WriteFile(marker, []byte("other"), 0600))
	restarted := &releaseActivationController{activationFile: marker, instanceID: "old"}
	startReleaseController(t, restarted)
	require.Never(t, restarted.ready.Load, 100*time.Millisecond, 10*time.Millisecond)
	require.NoError(t, os.WriteFile(marker, []byte("old"), 0600))
	require.Eventually(t, restarted.ready.Load, 3*time.Second, 10*time.Millisecond)
}

func startReleaseController(t *testing.T, controller *releaseActivationController) {
	t.Helper()
	t.Cleanup(func() {
		controller.mu.Lock()
		defer controller.mu.Unlock()
		controller.failed.Store(true)
		if controller.lockFile != nil {
			require.NoError(t, controller.lockFile.Close())
		}
	})
	controller.closeRegistration()
}

func TestReleaseActivationControllerStartsImmediatelyWithoutGate(t *testing.T) {
	controller := &releaseActivationController{}
	var calls atomic.Int32
	controller.register(func() error { calls.Add(1); return nil })
	startReleaseController(t, controller)
	require.Equal(t, int32(1), calls.Load())
	require.True(t, controller.ready.Load())
}

func TestReleaseActivationControllerProcessLockHandoff(t *testing.T) {
	marker := filepath.Join(t.TempDir(), "active-instance")
	oldLock, err := acquireReleaseLock(marker + ".lock")
	require.NoError(t, err)
	require.NotNil(t, oldLock)
	defer oldLock.Close()
	require.NoError(t, os.WriteFile(marker, []byte("new"), 0600))
	candidate := &releaseActivationController{activationFile: marker, instanceID: "new"}
	require.False(t, candidate.permitsMaintenance())
	var starts atomic.Int32
	candidate.register(func() error { starts.Add(1); return nil })
	candidate.closeRegistration()
	require.Never(t, candidate.ready.Load, 200*time.Millisecond, time.Millisecond)
	require.Zero(t, starts.Load())
	require.NoError(t, oldLock.Close())
	require.Eventually(t, candidate.ready.Load, 3*time.Second, 10*time.Millisecond)
	require.True(t, candidate.permitsMaintenance())
	require.EqualValues(t, 1, starts.Load())
	duplicate, err := acquireReleaseLock(marker + ".lock")
	require.NoError(t, err)
	require.Nil(t, duplicate)
	candidate.markFailure("background_failed")
	require.False(t, candidate.permitsMaintenance())
	require.NoError(t, candidate.lockFile.Close())
}

func TestReleaseActivationControllerWaitsForRegistrationAndMatchingInstance(t *testing.T) {
	activationFile := filepath.Join(t.TempDir(), "active-instance")
	controller := &releaseActivationController{
		activationFile: activationFile,
		instanceID:     "candidate-1",
	}
	var calls atomic.Int32
	controller.register(func() error { calls.Add(1); return nil })
	require.NoError(t, os.WriteFile(activationFile, []byte("candidate-1\n"), 0o600))
	time.Sleep(50 * time.Millisecond)
	require.Zero(t, calls.Load())
	require.False(t, controller.ready.Load())
	startReleaseController(t, controller)
	require.Eventually(t, func() bool { return calls.Load() == 1 }, 2*time.Second, 20*time.Millisecond)
	require.True(t, controller.ready.Load())
}

func TestReleaseActivationControllerIgnoresOtherInstance(t *testing.T) {
	activationFile := filepath.Join(t.TempDir(), "active-instance")
	controller := &releaseActivationController{
		activationFile: activationFile,
		instanceID:     "candidate-1",
	}
	var calls atomic.Int32
	controller.register(func() error { calls.Add(1); return nil })
	startReleaseController(t, controller)
	require.NoError(t, os.WriteFile(activationFile, []byte("old-instance\n"), 0o600))
	time.Sleep(50 * time.Millisecond)
	require.Zero(t, calls.Load())
	require.False(t, controller.ready.Load())
}

func TestReleaseActivationControllerDoesNotReportReadyOnStartupFailure(t *testing.T) {
	activationFile := filepath.Join(t.TempDir(), "active-instance")
	controller := &releaseActivationController{
		activationFile: activationFile,
		instanceID:     "candidate-1",
	}
	controller.register(func() error { return errors.New("startup failed") })
	startReleaseController(t, controller)
	require.NoError(t, os.WriteFile(activationFile, []byte("candidate-1\n"), 0o600))
	time.Sleep(1100 * time.Millisecond)
	require.False(t, controller.ready.Load())
	require.Equal(t, "background_failed", func() string {
		if value := controller.failureReason.Load(); value != nil {
			return value.(string)
		}
		return "unknown"
	}())
	require.Len(t, controller.tasks, 1)
}

func TestReleaseActivationControllerDoesNotReportReadyOnStartupPanic(t *testing.T) {
	activationFile := filepath.Join(t.TempDir(), "active-instance")
	controller := &releaseActivationController{
		activationFile: activationFile,
		instanceID:     "candidate-1",
	}
	controller.register(func() error { panic("startup panic") })
	startReleaseController(t, controller)
	require.NoError(t, os.WriteFile(activationFile, []byte("candidate-1\n"), 0o600))
	require.Eventually(t, controller.failed.Load, 2*time.Second, 20*time.Millisecond)
	require.False(t, controller.ready.Load())
}

func TestReleaseActivationControllerUngatedFailureStaysNotReady(t *testing.T) {
	controller := &releaseActivationController{}
	controller.register(func() error { return errors.New("startup failed") })
	startReleaseController(t, controller)
	require.True(t, controller.failed.Load())
	require.False(t, controller.ready.Load())
}

func TestReleaseActivationControllerStartsPreactivationTaskWhileGateIsClosed(t *testing.T) {
	controller := &releaseActivationController{
		activationFile: filepath.Join(t.TempDir(), "active-instance"),
		instanceID:     "candidate-1",
	}
	var calls atomic.Int32
	controller.startBeforeActivation(func() error {
		calls.Add(1)
		return nil
	})
	startReleaseController(t, controller)

	require.Equal(t, int32(1), calls.Load())
	require.False(t, controller.ready.Load(), "pre-activation work must not activate the remaining background tasks")
}

func TestReleaseActivationControllerPreactivationFailureBlocksReadiness(t *testing.T) {
	activationFile := filepath.Join(t.TempDir(), "active-instance")
	controller := &releaseActivationController{
		activationFile: activationFile,
		instanceID:     "candidate-1",
	}
	controller.startBeforeActivation(func() error { return errors.New("snapshot failed") })
	startReleaseController(t, controller)
	require.NoError(t, os.WriteFile(activationFile, []byte("candidate-1\n"), 0o600))

	require.Eventually(t, func() bool { return controller.failed.Load() }, 2*time.Second, 20*time.Millisecond)
	time.Sleep(50 * time.Millisecond)
	require.False(t, controller.ready.Load() && !controller.failed.Load())
}

func TestReleaseActivationControllerBlockingAsyncTaskDoesNotBlockCheckedReadiness(t *testing.T) {
	activationFile := filepath.Join(t.TempDir(), "active-instance")
	controller := &releaseActivationController{
		activationFile: activationFile,
		instanceID:     "candidate-1",
	}
	blockingStarted := make(chan struct{})
	checkedCalled := make(chan struct{})
	controller.registerAsync(func() error {
		close(blockingStarted)
		select {}
	})
	controller.register(func() error {
		close(checkedCalled)
		return nil
	})
	startReleaseController(t, controller)
	require.NoError(t, os.WriteFile(activationFile, []byte("candidate-1\n"), 0o600))
	require.Eventually(t, func() bool { return controller.ready.Load() }, 2*time.Second, 20*time.Millisecond)
	require.Eventually(t, func() bool {
		select {
		case <-blockingStarted:
			return true
		default:
			return false
		}
	}, 2*time.Second, 20*time.Millisecond)
	select {
	case <-checkedCalled:
	default:
		t.Fatal("checked activation task was not called")
	}
}

func TestReleaseActivationControllerAsyncPanicRevokesReadiness(t *testing.T) {
	activationFile := filepath.Join(t.TempDir(), "active-instance")
	controller := &releaseActivationController{
		activationFile: activationFile,
		instanceID:     "candidate-1",
	}
	controller.registerAsync(func() error { panic("startup panic") })
	startReleaseController(t, controller)
	require.NoError(t, os.WriteFile(activationFile, []byte("candidate-1\n"), 0o600))
	require.Eventually(t, controller.failed.Load, 2*time.Second, 20*time.Millisecond)
	require.False(t, controller.ready.Load() && !controller.failed.Load())
}

func TestReleaseActivationShutdownBeforeMarker(t *testing.T) {
	marker := filepath.Join(t.TempDir(), "slot")
	c := &releaseActivationController{activationFile: marker, instanceID: "new"}
	var starts atomic.Int32
	c.register(func() error { starts.Add(1); return nil })
	startReleaseController(t, c)
	c.stopAdmission()
	require.NoError(t, os.WriteFile(marker, []byte("new"), 0600))
	c.watch()
	require.False(t, c.ready.Load())
	require.False(t, c.permitsMaintenance())
	require.Zero(t, starts.Load())
}

func TestReleaseActivationShutdownJoinsInFlightStarts(t *testing.T) {
	for _, checked := range []bool{true, false} {
		marker := filepath.Join(t.TempDir(), "slot")
		c := &releaseActivationController{activationFile: marker, instanceID: "new"}
		started, release, joined := make(chan struct{}), make(chan struct{}), make(chan struct{})
		var late atomic.Int32
		c.registerTask(func() error { close(started); <-release; return nil }, checked)
		if checked {
			c.registerAsync(func() error { late.Add(1); return nil })
		}
		require.NoError(t, os.WriteFile(marker, []byte("new"), 0600))
		startReleaseController(t, c)
		select {
		case <-started:
		case <-time.After(3 * time.Second):
			t.Fatal("start not admitted")
		}
		c.stopAdmission()
		go func() { c.starting.Wait(); close(joined) }()
		select {
		case <-joined:
			t.Fatal("shutdown did not wait for startup")
		case <-time.After(20 * time.Millisecond):
		}
		close(release)
		select {
		case <-joined:
		case <-time.After(3 * time.Second):
			t.Fatal("startup did not finish")
		}
		require.NoError(t, c.runStart(func() error { late.Add(1); return nil }))
		require.Zero(t, late.Load())
		require.False(t, c.ready.Load())
		require.False(t, c.permitsMaintenance())
	}
}

func TestReleaseActivationOrdinaryStopIsFinal(t *testing.T) {
	c := &releaseActivationController{}
	c.closeRegistration()
	require.True(t, c.permitsMaintenance())
	c.stopAdmission()
	c.registerAsync(func() error { t.Fatal("late start"); return nil })
	c.closeRegistration()
	require.False(t, c.ready.Load())
	require.False(t, c.permitsMaintenance())
}

func TestReleaseStopWaitsForAsyncImageRequest(t *testing.T) {
	c := &releaseActivationController{}
	before := pendingUsageTasks.Load()
	done := c.beginImageRequest()
	require.NotNil(t, done)
	defer done()
	c.stopAdmission()
	require.Nil(t, c.beginImageRequest())
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
	defer cancel()
	require.ErrorIs(t, waitReleaseTasks(ctx, &c.images), context.DeadlineExceeded)
	require.Equal(t, before+1, pendingUsageTasks.Load())
	done()
	require.NoError(t, waitReleaseTasks(context.Background(), &c.images))
	require.Equal(t, before, pendingUsageTasks.Load())
}

func TestCacheWriteStopDetachesQueueBeforeWorkersExit(t *testing.T) {
	s := &BillingCacheService{cacheWriteChan: make(chan cacheWriteTask, 1)}
	s.cacheWriteWg.Add(1)
	joined := make(chan struct{})
	go func() { s.Stop(); close(joined) }()
	require.Eventually(t, func() bool {
		s.cacheWriteMu.RLock()
		defer s.cacheWriteMu.RUnlock()
		return s.cacheWriteChan == nil
	}, time.Second, time.Millisecond)
	before := pendingCacheWrites.Load()
	require.False(t, s.enqueueCacheWrite(cacheWriteTask{}))
	require.Equal(t, before, pendingCacheWrites.Load())
	s.cacheWriteWg.Done()
	<-joined
}
