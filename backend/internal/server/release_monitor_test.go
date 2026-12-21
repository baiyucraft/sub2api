package server

import (
	"bufio"
	"context"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/sysutil"
	"github.com/Wei-Shaw/sub2api/internal/server/routes"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

func TestReleaseMonitorConfiguration(t *testing.T) {
	old := processMonitor
	t.Cleanup(func() { processMonitor = old })
	t.Setenv("SUB2API_RELEASE_MODE", "blue_green")
	t.Setenv("SUB2API_INSTANCE_ID", "297-green")
	t.Setenv("SUB2API_BACKGROUND_ACTIVATION_FILE", "")
	_, err := ConfigureReleaseMonitor()
	require.Error(t, err)
	t.Setenv("SUB2API_BACKGROUND_ACTIVATION_FILE", filepath.Join(t.TempDir(), "current"))
	first, err := ConfigureReleaseMonitor()
	require.NoError(t, err)
	t.Setenv("SUB2API_RELEASE_MODE", "")
	second, err := ConfigureReleaseMonitor()
	require.NoError(t, err)
	require.Equal(t, first.instanceID, second.instanceID)
	require.NotEqual(t, first.bootID, second.bootID)
	t.Setenv("SUB2API_RELEASE_MODE", "downtime")
	downtime, err := ConfigureReleaseMonitor()
	require.NoError(t, err)
	require.Equal(t, first.instanceID, downtime.instanceID)
	for public, internal := range map[string]string{":18080": "127.0.0.1:19080", "[::]:18081": "127.0.0.1:19081", ":8080": "127.0.0.1:18081"} {
		address, err := releaseAddress(public)
		require.NoError(t, err)
		require.Equal(t, internal, address)
	}
}

func TestReleaseMonitorRejectsUnrecordedRequests(t *testing.T) {
	directory := os.Getenv("SUB2API_TEST_SETTLEMENT_DIR")
	if directory == "" {
		command := exec.Command(os.Args[0], "-test.run=^TestReleaseMonitorRejectsUnrecordedRequests$")
		command.Env = append(os.Environ(), "SUB2API_TEST_SETTLEMENT_DIR="+t.TempDir())
		output, err := command.CombinedOutput()
		require.NoError(t, err, "%s", output)
		return
	}
	monitor := &ReleaseMonitor{started: time.Now(), instanceID: "blue", bootID: "one"}
	require.NoError(t, monitor.StartSettlements(directory, &service.GatewayService{}))
	server := gin.New()
	server.Use(monitor.observe)
	var socket net.Conn
	server.GET("/ws", func(ctx *gin.Context) {
		var err error
		socket, _, err = http.NewResponseController(ctx.Writer).Hijack()
		require.NoError(t, err)
	})
	server.GET("/overlap", func(ctx *gin.Context) {
		require.EqualValues(t, 2, monitor.snapshot(true).PendingDurable)
		ctx.Status(http.StatusOK)
	})
	server.GET("/blocked", func(ctx *gin.Context) { t.Fatal("handler admitted without a durable receipt") })
	client, peer := net.Pipe()
	defer peer.Close()
	server.ServeHTTP(&hijackRecorder{httptest.NewRecorder(), client}, httptest.NewRequest("GET", "/ws", nil))
	server.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest("GET", "/overlap", nil))
	require.EqualValues(t, 1, monitor.snapshot(true).PendingDurable)
	require.NoError(t, os.Remove(filepath.Join(directory, ".sub2api-settlements", "blue", "receipt.json")))
	for attempt := 0; attempt < 2; attempt++ {
		response := httptest.NewRecorder()
		server.ServeHTTP(response, httptest.NewRequest("GET", "/blocked", nil))
		require.Equal(t, http.StatusServiceUnavailable, response.Code)
		require.False(t, monitor.snapshot(true).Ready)
		require.False(t, monitor.snapshot(true).SettlementVerified)
		if attempt == 0 {
			require.NoError(t, socket.Close())
		}
	}
}

func TestReleaseMonitorDrainAndCancellation(t *testing.T) {
	monitor := &ReleaseMonitor{instanceID: "green", bootID: "this-boot", started: time.Now(), check: func(context.Context) bool { return true }}
	control := func(method, path, body string, expected int) releaseStatus {
		t.Helper()
		response := httptest.NewRecorder()
		monitor.ServeHTTP(response, httptest.NewRequest(method, path, strings.NewReader(body)))
		require.Equal(t, expected, response.Code)
		var state releaseStatus
		if expected == 200 {
			require.NoError(t, json.Unmarshal(response.Body.Bytes(), &state))
		}
		return state
	}
	streaming := make(chan struct{})
	returned := make(chan struct{})
	finish := make(chan struct{})
	router := gin.New()
	router.Use(monitor.observe)
	router.GET("/stream", func(ctx *gin.Context) {
		ctx.Header("Content-Type", "text/event-stream; charset=utf-8")
		ctx.Writer.Flush()
		close(streaming)
		<-ctx.Request.Context().Done()
		<-finish
	})
	router.GET("/fail", func(ctx *gin.Context) { ctx.Status(502) })
	router.GET("/health", func(ctx *gin.Context) { ctx.Status(200) })
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() {
		defer close(returned)
		router.ServeHTTP(httptest.NewRecorder(), httptest.NewRequestWithContext(ctx, "GET", "/stream", nil))
	}()
	<-streaming
	cancel()
	control("POST", "/internal/drain", "wrong-boot", 409)
	control("GET", "/internal/drain", "", 404)
	state := control("GET", "/internal/release", "", 200)
	require.True(t, state.Ready)
	require.EqualValues(t, 1, state.InflightHTTP)
	require.EqualValues(t, 1, state.InflightSSE)
	state = control("POST", "/internal/drain", "this-boot", 200)
	require.True(t, state.Draining)
	require.False(t, state.Ready)
	for path, code := range map[string]int{"/fail": 503, "/health": 200} {
		response := httptest.NewRecorder()
		router.ServeHTTP(response, httptest.NewRequest("GET", path, nil))
		require.Equal(t, code, response.Code)
	}
	close(finish)
	<-returned
	state = control("POST", "/internal/resume", "this-boot", 200)
	require.Zero(t, state.InflightSSE)
	require.Zero(t, state.InflightHTTP)
	require.False(t, state.Draining)
	router.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest("GET", "/fail", nil))
	state = monitor.snapshot(false)
	require.False(t, state.Ready)
	require.EqualValues(t, 2, state.RollingRequests)
	require.EqualValues(t, 1, state.RollingErrors)
	monitor.started = monitor.started.Add(-600 * time.Second)
	state = monitor.snapshot(true)
	require.EqualValues(t, 2, state.RequestsTotal)
	require.EqualValues(t, 1, state.ErrorsTotal)
	require.Zero(t, state.RollingErrors)
	require.Zero(t, state.RollingRequests)
}

type hijackRecorder struct {
	*httptest.ResponseRecorder
	conn net.Conn
}

func (recorder *hijackRecorder) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	return recorder.conn, bufio.NewReadWriter(bufio.NewReader(recorder.conn), bufio.NewWriter(recorder.conn)), nil
}

func TestReleaseMonitorTracksHijackUntilClose(t *testing.T) {
	monitor := &ReleaseMonitor{started: time.Now()}
	router := gin.New()
	router.Use(monitor.observe)
	var socket net.Conn
	router.GET("/ws", func(ctx *gin.Context) {
		var err error
		socket, _, err = http.NewResponseController(ctx.Writer).Hijack()
		require.NoError(t, err)
	})
	client, peer := net.Pipe()
	defer peer.Close()
	router.ServeHTTP(&hijackRecorder{httptest.NewRecorder(), client}, httptest.NewRequest("GET", "/ws", nil))
	require.EqualValues(t, 1, monitor.snapshot(true).InflightWS)
	require.NoError(t, socket.Close())
	_ = socket.Close()
	require.Zero(t, monitor.snapshot(true).InflightWS)
}

func TestReleaseMonitorHealthBypassesOnlyPublicProbes(t *testing.T) {
	monitor := &ReleaseMonitor{started: time.Now(), instanceID: "green", bootID: "private", draining: true}
	engine := gin.New()
	engine.Use(monitor.observe)
	routes.RegisterCommonRoutes(engine)
	for _, method := range []string{http.MethodGet, http.MethodHead} {
		w := httptest.NewRecorder()
		engine.ServeHTTP(w, httptest.NewRequest(method, "/health", nil))
		require.Equal(t, http.StatusOK, w.Code)
		require.Equal(t, sysutil.BootID(), w.Header().Get(sysutil.BootIDHeader))
		require.NotEqual(t, monitor.bootID, w.Header().Get(sysutil.BootIDHeader))
	}
	for _, req := range []*http.Request{
		httptest.NewRequest(http.MethodPost, "/health", nil),
		httptest.NewRequest(http.MethodHead, "/health/private", nil),
	} {
		w := httptest.NewRecorder()
		engine.ServeHTTP(w, req)
		require.Equal(t, http.StatusServiceUnavailable, w.Code)
		require.Empty(t, w.Header().Get(sysutil.BootIDHeader))
	}
	require.Zero(t, monitor.totals.requests)
	require.Zero(t, monitor.http)
	require.False(t, monitor.snapshot(true).Ready)
}
