package service

import (
	"archive/zip"
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/csv"
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

type UsageExportTask struct {
	ID              int64          `json:"id"`
	CreatedBy       int64          `json:"created_by"`
	Format          string         `json:"format"`
	Status          string         `json:"status"`
	Filters         map[string]any `json:"filters"`
	CoverageStart   *time.Time     `json:"coverage_start,omitempty"`
	CoverageEnd     *time.Time     `json:"coverage_end,omitempty"`
	SourceWatermark *int64         `json:"source_watermark,omitempty"`
	TotalRows       int64          `json:"total_rows"`
	ProcessedRows   int64          `json:"processed_rows"`
	Progress        int            `json:"progress"`
	ObjectKey       *string        `json:"object_key,omitempty"`
	ObjectSHA256    *string        `json:"object_sha256,omitempty"`
	ObjectSize      *int64         `json:"object_size,omitempty"`
	ErrorMessage    *string        `json:"error_message,omitempty"`
	Attempts        int            `json:"attempts"`
	ExpiresAt       time.Time      `json:"expires_at"`
	StartedAt       *time.Time     `json:"started_at,omitempty"`
	FinishedAt      *time.Time     `json:"finished_at,omitempty"`
	CreatedAt       time.Time      `json:"created_at"`
	UpdatedAt       time.Time      `json:"updated_at"`
}

type UsageExportCreate struct {
	CreatedBy     int64
	Format        string
	Filters       map[string]any
	CoverageStart *time.Time
	CoverageEnd   *time.Time
}
type UsageExportRepository interface {
	CreateUsageExport(context.Context, UsageExportCreate) (*UsageExportTask, error)
	GetUsageExport(context.Context, int64) (*UsageExportTask, error)
	ClaimUsageExport(context.Context, int64, string, time.Duration) (*UsageExportTask, error)
	UpdateUsageExportProgress(context.Context, int64, string, int64, int64) error
	CompleteUsageExport(context.Context, int64, string, string, string, int64, int64) error
	FailUsageExport(context.Context, int64, string, string) error
	CancelUsageExport(context.Context, int64) error
	ListRunnableUsageExports(context.Context, int) ([]int64, error)
	WriteUsageExport(context.Context, *UsageExportTask, io.Writer, func(int64) error) (int64, int64, error)
}
type UsageExportObjectStore interface {
	Upload(context.Context, string, io.Reader, string) (int64, error)
	UploadFile(context.Context, string, string, string) (int64, error)
	Delete(context.Context, string) error
	PresignURL(context.Context, string, time.Duration) (string, error)
}
type UsageExportService struct {
	repo  UsageExportRepository
	store UsageExportObjectStore
	once  sync.Once
	stop  context.CancelFunc
}

func NewUsageExportService(repo UsageExportRepository, store UsageExportObjectStore) *UsageExportService {
	return &UsageExportService{repo: repo, store: store}
}
func (s *UsageExportService) Start(ctx context.Context) {
	s.once.Do(func() { ctx, c := context.WithCancel(ctx); s.stop = c; go s.worker(ctx) })
}
func (s *UsageExportService) Stop() {
	if s.stop != nil {
		s.stop()
	}
}
func (s *UsageExportService) Create(ctx context.Context, in UsageExportCreate) (*UsageExportTask, error) {
	if s.store == nil {
		return nil, errors.New("usage export object storage is not configured")
	}
	if in.Format == "" {
		in.Format = "csv"
	}
	if in.Format != "csv" && in.Format != "xlsx" {
		return nil, fmt.Errorf("unsupported export format %q", in.Format)
	}
	if in.CoverageStart == nil || in.CoverageEnd == nil || !in.CoverageStart.Before(*in.CoverageEnd) {
		return nil, errors.New("coverage_start and coverage_end must define a non-empty range")
	}
	if in.Filters == nil {
		in.Filters = map[string]any{}
	}
	t, e := s.repo.CreateUsageExport(ctx, in)
	if e != nil {
		return nil, e
	}
	go s.process(context.WithoutCancel(ctx), t.ID)
	return t, nil
}
func (s *UsageExportService) Get(ctx context.Context, id int64) (*UsageExportTask, error) {
	return s.repo.GetUsageExport(ctx, id)
}
func (s *UsageExportService) Cancel(ctx context.Context, id int64) error {
	return s.repo.CancelUsageExport(ctx, id)
}
func (s *UsageExportService) Download(ctx context.Context, id int64) (string, error) {
	t, e := s.repo.GetUsageExport(ctx, id)
	if e != nil {
		return "", e
	}
	if t.Status != "completed" || t.ObjectKey == nil {
		return "", errors.New("export is not ready")
	}
	if s.store == nil {
		return "", errors.New("usage export object storage is not configured")
	}
	return s.store.PresignURL(ctx, *t.ObjectKey, 15*time.Minute)
}
func (s *UsageExportService) worker(ctx context.Context) {
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			ids, e := s.repo.ListRunnableUsageExports(ctx, 2)
			if e == nil {
				for _, id := range ids {
					go s.process(ctx, id)
				}
			}
		}
	}
}
func (s *UsageExportService) process(ctx context.Context, id int64) {
	owner := strconv.FormatInt(time.Now().UnixNano(), 10)
	t, e := s.repo.ClaimUsageExport(ctx, id, owner, 2*time.Minute)
	if e != nil || t == nil {
		return
	}
	if s.store == nil {
		_ = s.repo.FailUsageExport(ctx, id, owner, "object storage is not configured")
		return
	}
	f, e := os.CreateTemp(os.TempDir(), "usage-export-*")
	if e != nil {
		_ = s.repo.FailUsageExport(ctx, id, owner, e.Error())
		return
	}
	p := f.Name()
	defer func() { _ = f.Close(); _ = os.Remove(p) }()
	progress := func(done int64) error { return s.repo.UpdateUsageExportProgress(ctx, id, owner, done, t.TotalRows) }
	_, maxID, e := s.repo.WriteUsageExport(ctx, t, f, progress)
	if e == nil {
		e = f.Close()
	}
	if e != nil {
		_ = s.repo.FailUsageExport(ctx, id, owner, e.Error())
		return
	}
	if t.Format == "xlsx" {
		if e = csvFileToXLSX(p); e != nil {
			_ = s.repo.FailUsageExport(ctx, id, owner, e.Error())
			return
		}
	}
	sum := fmt.Sprintf("%x", sha256.Sum256(mustReadFile(p)))
	ext := t.Format
	contentType := "text/csv"
	if ext == "xlsx" {
		contentType = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
	}
	base := fmt.Sprintf("usage-exports/%d-%s.%s", t.ID, sum[:12], ext)
	tmp := base + ".tmp"
	if _, e = s.store.UploadFile(ctx, tmp, p, contentType); e != nil {
		_ = s.repo.FailUsageExport(ctx, id, owner, e.Error())
		return
	}
	if _, e = s.store.UploadFile(ctx, base, p, contentType); e != nil {
		_ = s.store.Delete(ctx, tmp)
		_ = s.repo.FailUsageExport(ctx, id, owner, e.Error())
		return
	}
	_ = s.store.Delete(ctx, tmp)
	if e = s.repo.CompleteUsageExport(ctx, id, owner, base, sum, fileSize(p), maxID); e != nil {
		_ = s.store.Delete(ctx, base)
	}
}
func mustReadFile(p string) []byte { b, _ := os.ReadFile(p); return b }
func fileSize(p string) int64 {
	st, e := os.Stat(p)
	if e != nil {
		return 0
	}
	return st.Size()
}

func csvFileToXLSX(path string) error {
	in, err := os.Open(path)
	if err != nil {
		return err
	}
	defer in.Close()
	rows, err := csv.NewReader(bufio.NewReader(in)).ReadAll()
	if err != nil {
		return err
	}
	tmp := path + ".xlsx"
	out, err := os.Create(tmp)
	if err != nil {
		return err
	}
	zw := zip.NewWriter(out)
	files := map[string]string{
		"[Content_Types].xml":        `<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>`,
		"_rels/.rels":                `<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>`,
		"xl/workbook.xml":            `<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Usage" sheetId="1" r:id="rId1"/></sheets></workbook>`,
		"xl/_rels/workbook.xml.rels": `<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>`,
	}
	for name, body := range files {
		w, e := zw.Create(name)
		if e != nil {
			return e
		}
		if _, e = io.WriteString(w, body); e != nil {
			return e
		}
	}
	w, err := zw.Create("xl/worksheets/sheet1.xml")
	if err != nil {
		return err
	}
	io.WriteString(w, `<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>`)
	for i, row := range rows {
		io.WriteString(w, fmt.Sprintf(`<row r="%d">`, i+1))
		for j, value := range row {
			var escaped bytes.Buffer
			_ = xml.EscapeText(&escaped, []byte(value))
			io.WriteString(w, fmt.Sprintf(`<c r="%s%d" t="inlineStr"><is><t>%s</t></is></c>`, excelColumn(j), i+1, escaped.String()))
		}
		io.WriteString(w, `</row>`)
	}
	io.WriteString(w, `</sheetData></worksheet>`)
	if err = zw.Close(); err != nil {
		return err
	}
	if err = out.Close(); err != nil {
		return err
	}
	if err = in.Close(); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

func excelColumn(index int) string {
	var out string
	for index >= 0 {
		out = string(rune('A'+index%26)) + out
		index = index/26 - 1
	}
	return strings.ToUpper(out)
}

// ProvideUsageExportService wires the durable export repository and object store.
func ProvideUsageExportService(repo UsageExportRepository, store UsageExportObjectStore) *UsageExportService {
	return NewUsageExportService(repo, store)
}
