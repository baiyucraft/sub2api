package service

import (
	"strconv"
	"strings"
	"time"

	infraerrors "github.com/Wei-Shaw/sub2api/internal/pkg/errors"
)

const (
	channelMonitorDefaultFirstTimeout = 60
	channelMonitorDefaultIncrement    = 30
	monitorProbeRetryReserve          = 30 * time.Second
)

type channelMonitorProbeBudget struct {
	First     time.Duration
	Increment time.Duration
}

func ValidateChannelMonitorProbeTimeouts(first, increment *int) error {
	if first != nil && (*first < 10 || *first > 180) {
		return infraerrors.BadRequest("INVALID_CHANNEL_MONITOR_FIRST_TIMEOUT", "First probe timeout must be an integer from 10 to 180 seconds")
	}
	if increment != nil && (*increment < 0 || *increment > 60) {
		return infraerrors.BadRequest("INVALID_CHANNEL_MONITOR_TIMEOUT_INCREMENT", "Probe timeout increment must be an integer from 0 to 60 seconds")
	}
	return nil
}

func parseChannelMonitorFirstTimeout(raw string) int {
	value, err := strconv.Atoi(strings.TrimSpace(raw))
	if err != nil || ValidateChannelMonitorProbeTimeouts(&value, nil) != nil {
		return channelMonitorDefaultFirstTimeout
	}
	return value
}

func parseChannelMonitorTimeoutIncrement(raw string) int {
	value, err := strconv.Atoi(strings.TrimSpace(raw))
	if err != nil || ValidateChannelMonitorProbeTimeouts(nil, &value) != nil {
		return channelMonitorDefaultIncrement
	}
	return value
}

func (b channelMonitorProbeBudget) attemptTimeout(attempt int) time.Duration {
	if b.First <= 0 {
		b.First = channelMonitorDefaultFirstTimeout * time.Second
		b.Increment = channelMonitorDefaultIncrement * time.Second
	}
	return b.First + time.Duration(attempt-1)*b.Increment
}

func (b channelMonitorProbeBudget) roundTimeout(attempts int) time.Duration {
	total := b.attemptTimeout(1) * time.Duration(attempts)
	total += (b.attemptTimeout(2) - b.attemptTimeout(1)) * time.Duration(attempts*(attempts-1)/2)
	if attempts > 1 {
		total += monitorProbeRetryReserve
	}
	return total
}
