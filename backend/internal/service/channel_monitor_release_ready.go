package service

import (
	"os"
	"strings"
	"sync"
	"time"
)

const channelMonitorReleaseStaggerSeconds = 20

type channelMonitorReleaseGate struct {
	readyFile  string
	instanceID string
	mu         sync.Mutex
	readyAt    time.Time
}

var channelMonitorReleaseReadiness = channelMonitorReleaseGate{
	readyFile:  strings.TrimSpace(os.Getenv("SUB2API_CHANNEL_MONITOR_PUBLIC_READY_FILE")),
	instanceID: strings.TrimSpace(os.Getenv("SUB2API_INSTANCE_ID")),
}

// channelMonitorManagedProbeDelay gates only managed local model probes. The
// process accepts a release marker once, so an ordinary failure after exposure
// is sampled as usual.
func channelMonitorManagedProbeDelay(id int64) (time.Duration, bool) {
	return channelMonitorReleaseReadiness.delay(id, time.Now())
}

func (g *channelMonitorReleaseGate) delay(id int64, now time.Time) (time.Duration, bool) {
	if g.readyFile == "" {
		return 0, true
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.readyAt.IsZero() {
		if g.instanceID == "" {
			return 0, false
		}
		info, err := os.Lstat(g.readyFile)
		if err != nil || !info.Mode().IsRegular() || info.Size() != int64(len(g.instanceID)+1) {
			return 0, false
		}
		contents, err := os.ReadFile(g.readyFile)
		if err != nil || string(contents) != g.instanceID+"\n" {
			return 0, false
		}
		g.readyAt = info.ModTime()
		if g.readyAt.After(now) {
			g.readyAt = now
		}
	}
	delay := g.readyAt.Add(time.Duration(id%channelMonitorReleaseStaggerSeconds) * time.Second).Sub(now)
	if delay > 0 {
		return delay, true
	}
	return 0, true
}
