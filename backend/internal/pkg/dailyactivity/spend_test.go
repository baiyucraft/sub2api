package dailyactivity

import (
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestParseStartedAtAndFirstFullDay(t *testing.T) {
	midnight := time.Date(2026, 9, 3, 16, 0, 0, 0, time.UTC)
	for _, entry := range []struct {
		raw      string
		want     time.Time
		firstDay time.Time
	}{
		{"1788451200", midnight, midnight},
		{"1788451200.000000", midnight, midnight},
		{"1788451200.000001", midnight.Add(time.Microsecond), midnight.AddDate(0, 0, 1)},
		{"1788452147.123456", midnight.Add(947*time.Second + 123456*time.Microsecond), midnight.AddDate(0, 0, 1)},
	} {
		start, valid := ParseStartedAt(entry.raw)
		require.True(t, valid)
		require.Equal(t, entry.want, start)
		require.Equal(t, entry.firstDay, FirstFullDay(start))
	}
	for _, raw := range []string{"", "-1", "0.000000", "Inf", "NaN", "1.12.3", "1.a", "1.0000000001"} {
		_, valid := ParseStartedAt(raw)
		require.False(t, valid, raw)
	}
}
