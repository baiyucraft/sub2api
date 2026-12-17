package main

import (
	"bytes"
	"encoding/json"
	"flag"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/alicebob/miniredis/v2"
	"github.com/stretchr/testify/require"
)

func TestBillingHandoffCLI(t *testing.T) {
	if os.Getenv("SUB2API_TEST_BILLING_COMMAND") == "1" {
		os.Args = append([]string{os.Args[0]}, flag.Args()...)
		flag.CommandLine = flag.NewFlagSet(os.Args[0], flag.ExitOnError)
		main()
		os.Exit(0)
	}
	server := miniredis.RunT(t)
	host, port, err := net.SplitHostPort(server.Addr())
	require.NoError(t, err)
	directory := t.TempDir()
	digest := strings.Repeat("e", 64)
	instance := "blue"
	run := func(direction, never string, success bool) {
		t.Helper()
		command := exec.Command(os.Args[0], "-test.run=^TestBillingHandoffCLI$", "--", "-billing-handoff-json="+direction)
		command.Dir = directory
		command.Env = append(os.Environ(), "SUB2API_TEST_BILLING_COMMAND=1", "DATA_DIR="+directory, "REDIS_HOST="+host, "REDIS_PORT="+port, "REDIS_PASSWORD=", "REDIS_DB=0", "SUB2API_BILLING_RECONCILIATION_SHA256="+digest, "SUB2API_BILLING_CANDIDATE_NEVER_STARTED="+never, "SUB2API_BILLING_CANDIDATE_INSTANCE="+instance)
		var stderr bytes.Buffer
		command.Stderr = &stderr
		output, err := command.Output()
		if !success {
			require.Error(t, err)
			return
		}
		require.NoError(t, err, stderr.String())
		require.Equal(t, 1, bytes.Count(output, []byte("\n")))
		var result map[string]any
		require.NoError(t, json.Unmarshal(output, &result))
		require.Equal(t, map[string]any{"schema": float64(1), "direction": direction, "reconciliation_sha256": digest, "pending_quota": float64(0), "cache_cleared": true}, result)
	}
	run("ordinary-to-managed", "1", false)
	run("ordinary-to-managed", "0", true)
	run("managed-to-ordinary", "0", false)
	run("managed-to-ordinary", "1", true)
	run("ordinary-to-managed", "0", true)
	root := filepath.Join(directory, ".sub2api-settlements")
	require.NoError(t, os.MkdirAll(filepath.Join(root, "blue"), 0700))
	require.NoError(t, os.WriteFile(filepath.Join(root, "blue.lock"), nil, 0600))
	require.NoError(t, os.WriteFile(filepath.Join(root, "blue", "receipt.json"), []byte(`{"schema":1,"instance_id":"blue","boot_id":"last","accepted":1,"completed":1,"pending_durable":0,"jobs":{}}`), 0600))
	instance = "green"
	run("managed-to-ordinary", "1", false)
	instance = "blue"
	run("managed-to-ordinary", "1", false)
	run("managed-to-ordinary", "0", true)
}
