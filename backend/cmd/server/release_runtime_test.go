package main

import (
	"flag"
	"os"
	"os/exec"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/server/graceful"
	"github.com/stretchr/testify/require"
)

func TestReleaseRuntimeSingleWriter(t *testing.T) {
	if option := os.Getenv("SUB2API_TEST_RUNTIME_OPTION"); option != "" {
		flag.CommandLine = flag.NewFlagSet("test", flag.ExitOnError)
		os.Args = []string{os.Args[0], option}
		main()
		return
	}
	for _, activation := range []string{"", "slot-marker"} {
		t.Setenv("SUB2API_BACKGROUND_ACTIVATION_FILE", activation)
		t.Setenv(graceful.WorkerEnv, "1")
		require.True(t, inheritedWorkerRequested())
		for _, option := range []string{"-version", "-graceful-check"} {
			cmd := exec.Command(os.Args[0], "-test.run=^TestReleaseRuntimeSingleWriter$")
			cmd.Env = append(os.Environ(), "SUB2API_TEST_RUNTIME_OPTION="+option)
			out, err := cmd.CombinedOutput()
			if option == "-version" {
				require.NoError(t, err, "%s", out)
				require.Contains(t, string(out), Version)
			} else {
				require.Error(t, err)
				require.NotContains(t, string(out), graceful.CheckResponse)
			}
		}
	}
}
