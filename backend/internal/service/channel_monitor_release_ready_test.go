package service

import (
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestChannelMonitorPublicReleaseReadiness(t *testing.T) {
	marker := filepath.Join(t.TempDir(), "ready")
	now := time.Now().Truncate(time.Second)
	gate := channelMonitorReleaseGate{readyFile: marker, instanceID: "candidate-active"}
	delay, ready := gate.delay(11, now)
	require.False(t, ready)
	require.Zero(t, delay)

	require.NoError(t, os.WriteFile(marker, []byte("different-active\n"), 0600))
	_, ready = gate.delay(11, now)
	require.False(t, ready)

	require.NoError(t, os.WriteFile(marker, []byte("candidate-active\n"), 0600))
	require.NoError(t, os.Chtimes(marker, now, now))
	delay, ready = gate.delay(11, now.Add(2*time.Second))
	require.True(t, ready)
	require.Equal(t, 9*time.Second, delay)
	delay, ready = gate.delay(12, now.Add(2*time.Second))
	require.True(t, ready)
	require.Equal(t, 10*time.Second, delay)

	// A restarted instance can reuse the verification already written for it.
	restarted := channelMonitorReleaseGate{readyFile: marker, instanceID: "candidate-active"}
	delay, ready = restarted.delay(12, now.Add(time.Minute))
	require.True(t, ready)
	require.Zero(t, delay)

	// After exposure, marker loss must not hide a later public gateway failure.
	require.NoError(t, os.Remove(marker))
	delay, ready = gate.delay(11, now.Add(time.Minute))
	require.True(t, ready)
	require.Zero(t, delay)
}

func TestChannelMonitorPublicReleaseGuardRequiresOptIn(t *testing.T) {
	gate := channelMonitorReleaseGate{instanceID: "rollback-active"}
	delay, ready := gate.delay(11, time.Now())
	require.True(t, ready)
	require.Zero(t, delay)

	gate = channelMonitorReleaseGate{readyFile: filepath.Join(t.TempDir(), "ready")}
	require.NoError(t, os.WriteFile(gate.readyFile, []byte("\n"), 0600))
	delay, ready = gate.delay(11, time.Now())
	require.False(t, ready)
	require.Zero(t, delay)
}
