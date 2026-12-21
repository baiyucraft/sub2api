package server

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
)

type releaseSample struct {
	second, requests, failures int64
}

type ReleaseMonitor struct {
	mu                 sync.Mutex
	instanceID, bootID string
	started            time.Time
	draining           bool
	http, sse, ws      int64
	totals             releaseSample
	window             [600]releaseSample
	check              func(context.Context) bool
}

func (monitor *ReleaseMonitor) StartSettlements(dataDir string, gateway *service.GatewayService) error {
	return gateway.StartReleaseSettlements(dataDir, monitor.instanceID, monitor.bootID)
}

var processMonitor *ReleaseMonitor

func ConfigureReleaseMonitor() (*ReleaseMonitor, error) {
	mode := os.Getenv("SUB2API_RELEASE_MODE")
	marker := strings.TrimSpace(os.Getenv("SUB2API_BACKGROUND_ACTIVATION_FILE"))
	if marker == "" && mode == "" {
		return nil, nil
	}
	if mode != "" && mode != "blue_green" && mode != "downtime" {
		return nil, errors.New("invalid release mode")
	}
	if !filepath.IsAbs(marker) || releaseInstanceID() == "" {
		return nil, errors.New("release requires an absolute activation file and valid instance ID")
	}
	processMonitor = &ReleaseMonitor{instanceID: releaseInstanceID(), bootID: uuid.NewString(), started: time.Now()}
	return processMonitor, nil
}

func releaseAddress(publicAddress string) (string, error) {
	_, port, err := net.SplitHostPort(publicAddress)
	if err != nil {
		return "", err
	}
	switch port {
	case "18080":
		return "127.0.0.1:19080", nil
	case "18081":
		return "127.0.0.1:19081", nil
	default:
		return "127.0.0.1:18081", nil
	}
}

func (monitor *ReleaseMonitor) Start(publicAddress string, check func(context.Context) bool) (*http.Server, error) {
	address, err := releaseAddress(publicAddress)
	if err != nil {
		return nil, err
	}
	listener, err := net.Listen("tcp4", address)
	if err != nil {
		return nil, err
	}
	monitor.check = check
	control := &http.Server{Handler: monitor, ReadTimeout: 3 * time.Second, WriteTimeout: 5 * time.Second, IdleTimeout: 5 * time.Second, MaxHeaderBytes: 4096}
	go func() {
		_ = control.Serve(listener)
	}()
	return control, nil
}

func (monitor *ReleaseMonitor) ServeHTTP(writer http.ResponseWriter, request *http.Request) {
	writer.Header().Set("Cache-Control", "no-store")
	switch request.Method + " " + request.URL.Path {
	case "GET /internal/release":
	case "POST /internal/drain", "POST /internal/resume":
		body, err := io.ReadAll(http.MaxBytesReader(writer, request.Body, 64))
		if err != nil || string(body) != monitor.bootID {
			writer.WriteHeader(http.StatusConflict)
			return
		}
		monitor.mu.Lock()
		monitor.draining = request.URL.Path == "/internal/drain"
		monitor.mu.Unlock()
	default:
		writer.WriteHeader(http.StatusNotFound)
		return
	}
	ctx, cancel := context.WithTimeout(request.Context(), 2*time.Second)
	defer cancel()
	healthy := monitor.check(ctx)
	writer.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(writer).Encode(monitor.snapshot(healthy))
}

type releaseStatus struct {
	Schema           int    `json:"schema"`
	InstanceID       string `json:"instance_id"`
	BootID           string `json:"boot_id"`
	Ready            bool   `json:"ready"`
	BillingManaged   bool   `json:"billing_managed"`
	Draining         bool   `json:"draining"`
	BackgroundReady  bool   `json:"background_ready"`
	BackgroundFailed bool   `json:"background_failed"`
	InflightHTTP     int64  `json:"inflight_http"`
	InflightSSE      int64  `json:"inflight_sse"`
	InflightWS       int64  `json:"inflight_ws"`
	RequestsTotal    int64  `json:"requests_total"`
	ErrorsTotal      int64  `json:"errors_5xx_total"`
	RollingRequests  int64  `json:"rolling_requests_600s"`
	RollingErrors    int64  `json:"rolling_errors_5xx_600s"`
	UptimeSeconds    int64  `json:"uptime_seconds"`
	service.ReleaseSettlements
}

func (monitor *ReleaseMonitor) snapshot(healthy bool) releaseStatus {
	monitor.mu.Lock()
	defer monitor.mu.Unlock()
	uptime := int64(time.Since(monitor.started) / time.Second)
	failed := service.ReleaseBackgroundActivationFailed()
	status := releaseStatus{
		Schema: 1, InstanceID: monitor.instanceID, BootID: monitor.bootID, UptimeSeconds: uptime,
		Ready: healthy && !monitor.draining && !failed && !service.ReleaseStopping(), Draining: monitor.draining,
		BackgroundReady: service.ReleaseBackgroundActivationReady(), BackgroundFailed: failed,
		InflightHTTP: monitor.http, InflightSSE: monitor.sse, InflightWS: monitor.ws,
		RequestsTotal: monitor.totals.requests, ErrorsTotal: monitor.totals.failures,
		ReleaseSettlements: service.PendingReleaseSettlements(),
	}
	status.Ready = status.Ready && !status.Unavailable
	status.BillingManaged = status.ReceiptSHA256 != ""
	for _, sample := range monitor.window {
		if uptime-sample.second < int64(len(monitor.window)) {
			status.RollingRequests += sample.requests
			status.RollingErrors += sample.failures
		}
	}
	return status
}

func (monitor *ReleaseMonitor) observe(ctx *gin.Context) {
	if (ctx.Request.Method == http.MethodGet || ctx.Request.Method == http.MethodHead) && ctx.Request.URL.Path == "/health" {
		ctx.Next()
		return
	}
	monitor.mu.Lock()
	if monitor.draining {
		monitor.mu.Unlock()
		ctx.Header("Retry-After", "1")
		ctx.AbortWithStatus(http.StatusServiceUnavailable)
		return
	}
	finish := service.BeginReleaseRequest()
	if finish == nil {
		monitor.mu.Unlock()
		ctx.Header("Retry-After", "1")
		ctx.AbortWithStatus(http.StatusServiceUnavailable)
		return
	}
	monitor.http++
	monitor.mu.Unlock()
	writer := &releaseWriter{ResponseWriter: ctx.Writer, monitor: monitor, finish: finish, refs: 1}
	ctx.Writer = writer
	defer writer.complete()
	ctx.Next()
}

type releaseWriter struct {
	gin.ResponseWriter
	monitor *ReleaseMonitor
	stream  bool
	finish  func()
	refs    int
}

func (writer *releaseWriter) Unwrap() http.ResponseWriter { return writer.ResponseWriter }

func (writer *releaseWriter) markStream() {
	if !writer.stream && strings.HasPrefix(strings.ToLower(writer.Header().Get("Content-Type")), "text/event-stream") {
		writer.stream = true
		writer.monitor.mu.Lock()
		writer.monitor.sse++
		writer.monitor.mu.Unlock()
	}
}

func (writer *releaseWriter) WriteHeaderNow() {
	writer.markStream()
	writer.ResponseWriter.WriteHeaderNow()
}

func (writer *releaseWriter) Write(data []byte) (int, error) {
	writer.markStream()
	return writer.ResponseWriter.Write(data)
}

func (writer *releaseWriter) WriteString(data string) (int, error) {
	writer.markStream()
	return writer.ResponseWriter.WriteString(data)
}

func (writer *releaseWriter) Flush() {
	writer.markStream()
	writer.ResponseWriter.Flush()
}

type releaseConn struct {
	net.Conn
	once   sync.Once
	writer *releaseWriter
}

func (conn *releaseConn) Close() error {
	err := conn.Conn.Close()
	conn.once.Do(func() {
		monitor := conn.writer.monitor
		monitor.mu.Lock()
		monitor.ws--
		conn.writer.releaseRef()
		monitor.mu.Unlock()
	})
	return err
}

func (writer *releaseWriter) releaseRef() {
	writer.refs--
	if writer.refs == 0 {
		writer.finish()
	}
}

func (writer *releaseWriter) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	conn, buffer, err := writer.ResponseWriter.Hijack()
	if err != nil {
		return nil, nil, err
	}
	writer.monitor.mu.Lock()
	writer.monitor.ws++
	writer.refs++
	writer.monitor.mu.Unlock()
	return &releaseConn{Conn: conn, writer: writer}, buffer, nil
}

func (writer *releaseWriter) complete() {
	monitor := writer.monitor
	monitor.mu.Lock()
	defer monitor.mu.Unlock()
	monitor.http--
	writer.releaseRef()
	if writer.stream {
		monitor.sse--
	}
	second := int64(time.Since(monitor.started) / time.Second)
	sample := &monitor.window[second%int64(len(monitor.window))]
	if sample.second != second {
		*sample = releaseSample{second: second}
	}
	sample.requests++
	monitor.totals.requests++
	if writer.Status() >= 500 && writer.Status() < 600 {
		sample.failures++
		monitor.totals.failures++
	}
}
