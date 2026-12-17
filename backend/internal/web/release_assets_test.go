//go:build embed

package web

import (
	"fmt"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"testing/fstest"

	"github.com/Wei-Shaw/sub2api/internal/pkg/releasefile"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

func TestReleaseAssetsBoundedWithRollback(t *testing.T) {
	directory := t.TempDir()
	marker := filepath.Join(t.TempDir(), "active")
	build := func(number int) fstest.MapFS {
		return fstest.MapFS{
			fmt.Sprintf("chunk-%08d.js", number): {Data: []byte(fmt.Sprint(number))},
			"shared-abcd0123.js":                 {Data: []byte("shared")},
		}
	}
	for number := 1; number <= 10; number++ {
		if number == 1 || number == 3 {
			require.NoError(t, os.WriteFile(marker, []byte(fmt.Sprint(min(number, 2))), 0600))
		}
		require.NoError(t, retainReleaseAssets(build(number), directory, fmt.Sprint(number), marker))
	}
	files, err := filepath.Glob(filepath.Join(directory, "chunk-*.js"))
	require.NoError(t, err)
	require.Len(t, files, 5)
	for _, number := range []int{1, 2, 8, 9, 10} {
		require.FileExists(t, filepath.Join(directory, fmt.Sprintf("chunk-%08d.js", number)))
	}
	require.NoError(t, retainReleaseAssets(build(1), directory, "1", marker))
	require.FileExists(t, filepath.Join(directory, "shared-abcd0123.js"))
	require.FileExists(t, filepath.Join(directory, "chunk-00000010.js"))
	require.Error(t, retainReleaseAssets(build(3), directory, "1", marker))
	lock, err := releasefile.TryLock(filepath.Join(directory, ".publish.lock"))
	require.NoError(t, err)
	require.NotNil(t, lock)
	defer lock.Close()
	require.Error(t, retainReleaseAssets(build(11), directory, "11", marker))
	require.NoFileExists(t, filepath.Join(directory, "chunk-00000011.js"))
}

func TestReleaseAssetsBidirectionalOverlap(t *testing.T) {
	prior := releaseAssetsDirectory
	t.Cleanup(func() { releaseAssetsDirectory = prior })
	directory := t.TempDir()
	releaseAssetsDirectory = directory
	old := fstest.MapFS{
		"page-123abcDE.js": {Data: []byte("export default 'old'")},
		"settings.js":      {Data: []byte("ignored")},
	}
	newer := fstest.MapFS{"page-123abcDF.js": {Data: []byte("export default 'new'")}}
	require.NoError(t, publishReleaseAssets(old, directory))
	require.NoError(t, publishReleaseAssets(newer, directory))
	require.NoError(t, publishReleaseAssets(old, directory))
	require.NoFileExists(t, filepath.Join(directory, "settings.js"))
	old["page-123abcDE.js"].Data = []byte("export default 'bad'")
	require.Error(t, publishReleaseAssets(old, directory))
	data, err := os.ReadFile(filepath.Join(directory, "page-123abcDE.js"))
	require.NoError(t, err)
	require.Equal(t, "export default 'old'", string(data))
	frontend, err := NewFrontendServer(nil)
	require.NoError(t, err)
	for _, middleware := range []gin.HandlerFunc{frontend.Middleware(), ServeEmbeddedFrontend()} {
		router := gin.New()
		router.Use(middleware)
		for name, content := range map[string]string{"page-123abcDE.js": "old", "page-123abcDF.js": "new"} {
			response := httptest.NewRecorder()
			router.ServeHTTP(response, httptest.NewRequest("GET", "/assets/"+name, nil))
			require.Equal(t, 200, response.Code)
			require.Equal(t, "export default '"+content+"'", response.Body.String())
			require.Equal(t, staticAssetsCacheControl, response.Header().Get("Cache-Control"))
		}
		for _, name := range []string{"missing-123abcDE.js", "settings.js", "..%2fpage-123abcDE.js", "..%5cpage-123abcDE.js"} {
			response := httptest.NewRecorder()
			router.ServeHTTP(response, httptest.NewRequest("GET", "/assets/"+name, nil))
			require.Equal(t, 404, response.Code)
		}
	}
}
