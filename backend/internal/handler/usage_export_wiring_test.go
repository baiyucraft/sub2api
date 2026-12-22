//go:build unit

package handler

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

type usageExportWiringRepo struct {
	service.UsageExportRepository
	id int64
}

func (r *usageExportWiringRepo) GetUsageExport(_ context.Context, id int64) (*service.UsageExportTask, error) {
	r.id = id
	key := "task.csv"
	return &service.UsageExportTask{ID: id, Status: "completed", ObjectKey: &key}, nil
}

func TestAdminUsageExportWiring(t *testing.T) {
	repo := &usageExportWiringRepo{}
	exports := service.ProvideUsageExportService(repo, nil)
	h := ProvideAdminUsageHandler(nil, nil, nil, nil, nil, exports)
	rec := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(rec)
	c.Request = httptest.NewRequest(http.MethodGet, "/usage/exports/42", nil)
	c.Params = gin.Params{{Key: "id", Value: "42"}}
	h.GetUsageExport(c)
	require.Equal(t, http.StatusOK, rec.Code)
	require.Equal(t, int64(42), repo.id)
	_, err := exports.Download(t.Context(), 42)
	require.ErrorContains(t, err, "object storage is not configured")
}
