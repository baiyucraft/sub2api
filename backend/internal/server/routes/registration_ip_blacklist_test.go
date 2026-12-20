package routes

import (
	"context"
	"database/sql"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/ent/enttest"
	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/handler"
	"github.com/Wei-Shaw/sub2api/internal/handler/admin"
	"github.com/Wei-Shaw/sub2api/internal/repository"
	"github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
	_ "modernc.org/sqlite"
)

type registrationIPUsers struct {
	service.UserRepository
	users map[int64]*service.User
}

func (r registrationIPUsers) GetUserAvatar(context.Context, int64) (*service.UserAvatar, error) {
	return nil, nil
}

func (r registrationIPUsers) GetByID(_ context.Context, id int64) (*service.User, error) {
	user := *r.users[id]
	return &user, nil
}

func TestRegistrationIPAdminPermissionsAndPersistence(t *testing.T) {
	ctx := t.Context()
	db, err := sql.Open("sqlite", "file:registration_ip_settings?mode=memory&cache=shared&_pragma=foreign_keys(1)")
	require.NoError(t, err)
	t.Cleanup(func() { _ = db.Close() })
	client := enttest.NewClient(t, enttest.WithOptions(dbent.Driver(entsql.OpenDB(dialect.SQLite, db))))
	t.Cleanup(func() { _ = client.Close() })
	repo := repository.NewSettingRepository(client)
	cfg := &config.Config{JWT: config.JWTConfig{Secret: "test-secret", ExpireHour: 1}}
	settings := service.NewSettingService(repo, cfg)
	require.NoError(t, repo.Set(ctx, service.SettingKeyRegistrationEnabled, "true"))
	require.NoError(t, repo.Set(ctx, service.SettingKeyRegistrationEmailBlacklist, `["other@example.com"]`))
	auth := service.NewAuthService(nil, nil, nil, nil, cfg, service.NewSettingService(repo, cfg), nil, nil, nil, nil, nil, nil, nil)
	users := registrationIPUsers{users: map[int64]*service.User{
		1: {ID: 1, Role: service.RoleAdmin, Status: service.StatusActive, Email: "admin@example.com"},
		2: {ID: 2, Role: service.RoleUser, Status: service.StatusActive, Email: "user@example.com"},
	}}
	adminToken, err := auth.GenerateToken(ctx, users.users[1])
	require.NoError(t, err)
	ordinaryToken, err := auth.GenerateToken(ctx, users.users[2])
	require.NoError(t, err)
	router := gin.New()
	group := router.Group("/api/v1/admin", gin.HandlerFunc(middleware.NewAdminAuthMiddleware(auth, service.NewUserService(users, nil, nil, nil), settings, nil)))
	registerSettingsRoutes(group, &handler.Handlers{Admin: &handler.AdminHandlers{Setting: admin.NewSettingHandler(settings, nil, nil, nil, nil, nil, nil)}}, func(c *gin.Context) { c.Next() })
	request := func(token, suffix, body string, want int) string {
		t.Helper()
		method := http.MethodPost
		if suffix == "" {
			method = http.MethodGet
		}
		req := httptest.NewRequest(method, "/api/v1/admin/settings/registration-ip-blacklist"+suffix, strings.NewReader(body))
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		router.ServeHTTP(rec, req)
		require.Equal(t, want, rec.Code, rec.Body.String())
		return rec.Body.String()
	}
	const batch = `{"text":"192.0.2.7\n::ffff:192.0.2.7\ninvalid"}`
	result := request(adminToken, "/import", batch, 200)
	for _, field := range []string{`"added":1`, `"duplicates":1`, `"invalid":1`, `"line":3`} {
		require.Contains(t, result, field)
	}
	for suffix, body := range map[string]string{"": "", "/import": batch, "/remove": `{"entry":"192.0.2.7"}`} {
		request("", suffix, body, 401)
		require.NotContains(t, request(ordinaryToken, suffix, body, 403), "192.0.2.7")
	}
	request(adminToken, "/import", `{"entries":[]}`, 400)
	request(adminToken, "/remove", `{"entry":""}`, 400)
	require.Contains(t, request(adminToken, "", "", 200), `"entries":["192.0.2.7"]`)
	blocked := service.WithRegistrationIP(ctx, "192.0.2.7")
	require.ErrorIs(t, auth.SendVerifyCode(blocked, "other@example.com"), service.ErrRegistrationIPBlocked)
	request(adminToken, "/import", `{"text":"2001:db8::1"}`, 200)
	require.Contains(t, request(adminToken, "/remove", `{"entry":"192.0.2.7"}`, 200), `"entries":["2001:db8::1"]`)
	require.ErrorIs(t, auth.SendVerifyCode(blocked, "other@example.com"), service.ErrEmailBlocked)
	require.Contains(t, request(adminToken, "/remove", `{"entry":"2001:db8::1"}`, 200), `"entries":[]`)
	stored, err := repo.GetValue(ctx, service.SettingKeyRegistrationIPBlacklist)
	require.NoError(t, err)
	require.Equal(t, "[]", stored)
}
