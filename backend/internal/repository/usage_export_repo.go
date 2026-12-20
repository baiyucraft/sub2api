package repository

import (
	"context"
	"database/sql"
	"encoding/csv"
	"encoding/json"
	"fmt"
	"io"
	"strconv"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
)

type UsageExportRepository struct{ db *sql.DB }

func NewUsageExportRepository(db *sql.DB) *UsageExportRepository {
	return &UsageExportRepository{db: db}
}

var _ service.UsageExportRepository = (*UsageExportRepository)(nil)

func (r *UsageExportRepository) CreateUsageExport(ctx context.Context, in service.UsageExportCreate) (*service.UsageExportTask, error) {
	b, e := json.Marshal(in.Filters)
	if e != nil {
		return nil, e
	}
	row := r.db.QueryRowContext(ctx, `INSERT INTO usage_export_tasks(created_by,format,filters,coverage_start,coverage_end) VALUES($1,$2,$3,$4,$5) RETURNING id,status,expires_at,created_at,updated_at`, in.CreatedBy, in.Format, b, in.CoverageStart, in.CoverageEnd)
	t := &service.UsageExportTask{CreatedBy: in.CreatedBy, Format: in.Format, Status: "pending", Filters: in.Filters}
	if e = row.Scan(&t.ID, &t.Status, &t.ExpiresAt, &t.CreatedAt, &t.UpdatedAt); e != nil {
		return nil, e
	}
	return t, nil
}
func (r *UsageExportRepository) GetUsageExport(ctx context.Context, id int64) (*service.UsageExportTask, error) {
	return r.scanTask(r.db.QueryRowContext(ctx, `SELECT id,created_by,format,status,filters,coverage_start,coverage_end,source_watermark,total_rows,processed_rows,progress,object_key,object_sha256,object_size,error_message,attempts,expires_at,started_at,finished_at,created_at,updated_at FROM usage_export_tasks WHERE id=$1`, id))
}
func (r *UsageExportRepository) scanTask(row *sql.Row) (*service.UsageExportTask, error) {
	var t service.UsageExportTask
	var raw []byte
	var source sql.NullInt64
	var key, sha, errMsg sql.NullString
	var size sql.NullInt64
	if e := row.Scan(&t.ID, &t.CreatedBy, &t.Format, &t.Status, &raw, &t.CoverageStart, &t.CoverageEnd, &source, &t.TotalRows, &t.ProcessedRows, &t.Progress, &key, &sha, &size, &errMsg, &t.Attempts, &t.ExpiresAt, &t.StartedAt, &t.FinishedAt, &t.CreatedAt, &t.UpdatedAt); e != nil {
		return nil, e
	}
	_ = json.Unmarshal(raw, &t.Filters)
	if source.Valid {
		t.SourceWatermark = &source.Int64
	}
	if key.Valid {
		t.ObjectKey = &key.String
	}
	if sha.Valid {
		t.ObjectSHA256 = &sha.String
	}
	if size.Valid {
		t.ObjectSize = &size.Int64
	}
	if errMsg.Valid {
		t.ErrorMessage = &errMsg.String
	}
	return &t, nil
}
func (r *UsageExportRepository) ClaimUsageExport(ctx context.Context, id int64, owner string, lease time.Duration) (*service.UsageExportTask, error) {
	row := r.db.QueryRowContext(ctx, `UPDATE usage_export_tasks SET status='running',lease_owner=$2,lease_until=NOW()+($3 * INTERVAL '1 second'),attempts=attempts+1,started_at=COALESCE(started_at,NOW()),updated_at=NOW() WHERE id=$1 AND status IN ('pending','failed') AND (lease_until IS NULL OR lease_until<NOW()) AND expires_at>NOW() RETURNING id,created_by,format,status,filters,coverage_start,coverage_end,source_watermark,total_rows,processed_rows,progress,object_key,object_sha256,object_size,error_message,attempts,expires_at,started_at,finished_at,created_at,updated_at`, id, owner, int64(lease.Seconds()))
	return r.scanTask(row)
}
func (r *UsageExportRepository) UpdateUsageExportProgress(ctx context.Context, id int64, owner string, done, total int64) error {
	p := 0
	if total > 0 {
		p = int(done * 100 / total)
		if p > 99 {
			p = 99
		}
	}
	_, e := r.db.ExecContext(ctx, `UPDATE usage_export_tasks SET processed_rows=$3,total_rows=GREATEST(total_rows,$4),progress=$5,updated_at=NOW() WHERE id=$1 AND status='running' AND lease_owner=$2`, id, owner, done, total, p)
	return e
}
func (r *UsageExportRepository) CompleteUsageExport(ctx context.Context, id int64, owner, key, sha string, size, watermark int64) error {
	_, e := r.db.ExecContext(ctx, `UPDATE usage_export_tasks SET status='completed',progress=100,processed_rows=total_rows,object_key=$3,object_sha256=$4,object_size=$5,source_watermark=$6,lease_owner=NULL,lease_until=NULL,finished_at=NOW(),updated_at=NOW() WHERE id=$1 AND status='running' AND lease_owner=$2`, id, owner, key, sha, size, watermark)
	return e
}
func (r *UsageExportRepository) FailUsageExport(ctx context.Context, id int64, owner, msg string) error {
	_, e := r.db.ExecContext(ctx, `UPDATE usage_export_tasks SET status='failed',error_message=$3,lease_owner=NULL,lease_until=NULL,updated_at=NOW() WHERE id=$1 AND status='running' AND lease_owner=$2`, id, owner, msg)
	return e
}
func (r *UsageExportRepository) CancelUsageExport(ctx context.Context, id int64) error {
	_, e := r.db.ExecContext(ctx, `UPDATE usage_export_tasks SET status='canceled',canceled_at=NOW(),lease_owner=NULL,lease_until=NULL,updated_at=NOW() WHERE id=$1 AND status IN ('pending','running','failed')`, id)
	return e
}
func (r *UsageExportRepository) ListRunnableUsageExports(ctx context.Context, limit int) ([]int64, error) {
	rows, e := r.db.QueryContext(ctx, `SELECT id FROM usage_export_tasks WHERE status IN ('pending','failed') AND (lease_until IS NULL OR lease_until<NOW()) AND expires_at>NOW() ORDER BY created_at,id LIMIT $1`, limit)
	if e != nil {
		return nil, e
	}
	defer rows.Close()
	var out []int64
	for rows.Next() {
		var id int64
		if e = rows.Scan(&id); e != nil {
			return nil, e
		}
		out = append(out, id)
	}
	return out, rows.Err()
}
func (r *UsageExportRepository) WriteUsageExport(ctx context.Context, t *service.UsageExportTask, w io.Writer, progress func(int64) error) (int64, int64, error) {
	cw := csv.NewWriter(w)
	if e := cw.Write([]string{"id", "created_at", "user_id", "api_key_id", "account_id", "group_id", "model", "input_tokens", "output_tokens", "total_cost", "actual_cost"}); e != nil {
		return 0, 0, e
	}
	f := t.Filters
	where := []string{"created_at >= $1", "created_at < $2"}
	args := []any{t.CoverageStart, t.CoverageEnd}
	add := func(k string, v any) {
		where = append(where, k+" = $"+strconv.Itoa(len(args)+1))
		args = append(args, v)
	}
	if v, ok := f["user_id"].(float64); ok && v > 0 {
		add("user_id", int64(v))
	}
	if v, ok := f["api_key_id"].(float64); ok && v > 0 {
		add("api_key_id", int64(v))
	}
	if v, ok := f["account_id"].(float64); ok && v > 0 {
		add("account_id", int64(v))
	}
	if v, ok := f["group_id"].(float64); ok && v > 0 {
		add("group_id", int64(v))
	}
	if v, ok := f["model"].(string); ok && strings.TrimSpace(v) != "" {
		add("model", v)
	}
	q := fmt.Sprintf(`SELECT id,created_at,user_id,api_key_id,account_id,group_id,model,input_tokens,output_tokens,total_cost,actual_cost FROM usage_logs WHERE %s ORDER BY id`, strings.Join(where, " AND "))
	rows, e := r.db.QueryContext(ctx, q, args...)
	if e != nil {
		return 0, 0, e
	}
	defer rows.Close()
	var n, last int64
	for rows.Next() {
		var id, uid, ak, acc, gid, inp, out int64
		var created time.Time
		var model sql.NullString
		var total, actual any
		if e = rows.Scan(&id, &created, &uid, &ak, &acc, &gid, &model, &inp, &out, &total, &actual); e != nil {
			return n, last, e
		}
		if e = cw.Write([]string{strconv.FormatInt(id, 10), created.UTC().Format(time.RFC3339), strconv.FormatInt(uid, 10), strconv.FormatInt(ak, 10), strconv.FormatInt(acc, 10), strconv.FormatInt(gid, 10), model.String, strconv.FormatInt(inp, 10), strconv.FormatInt(out, 10), fmt.Sprint(total), fmt.Sprint(actual)}); e != nil {
			return n, last, e
		}
		n++
		last = id
		if n%500 == 0 {
			if e = progress(n); e != nil {
				return n, last, e
			}
		}
	}
	cw.Flush()
	if e = cw.Error(); e != nil {
		return n, last, e
	}
	if e = progress(n); e != nil {
		return n, last, e
	}
	return n, last, nil
}
