package repository

import (
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
	"github.com/stretchr/testify/require"
)

func TestGatewayCache_RebindSessionAccountIDIfMatch(t *testing.T) {
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	cache := &gatewayCache{rdb: rdb}
	ctx := t.Context()
	const (
		groupID          int64 = 7
		originalAccount  int64 = 101
		retryAccount     int64 = 102
		concurrentWinner int64 = 103
		originalTTL            = time.Minute
		retryTTL               = 75*time.Second + 25*time.Millisecond
	)

	t.Run("replace matching account", func(t *testing.T) {
		const session = "replace"
		require.NoError(t, cache.SetSessionAccountID(ctx, groupID, session, originalAccount, originalTTL))

		changed, err := cache.RebindSessionAccountIDIfMatch(ctx, groupID, session, originalAccount, retryAccount, retryTTL)
		require.NoError(t, err)
		require.True(t, changed)

		accountID, err := cache.GetSessionAccountID(ctx, groupID, session)
		require.NoError(t, err)
		require.Equal(t, retryAccount, accountID)
		require.Equal(t, retryTTL, mr.TTL(buildSessionKey(groupID, session)))
	})

	t.Run("preserve newer binding and its expiration", func(t *testing.T) {
		const session = "concurrent-winner"
		require.NoError(t, cache.SetSessionAccountID(ctx, groupID, session, originalAccount, originalTTL))
		require.NoError(t, cache.SetSessionAccountID(ctx, groupID, session, concurrentWinner, originalTTL))
		mr.FastForward(10 * time.Second)

		changed, err := cache.RebindSessionAccountIDIfMatch(ctx, groupID, session, originalAccount, retryAccount, retryTTL)
		require.NoError(t, err)
		require.False(t, changed)

		accountID, err := cache.GetSessionAccountID(ctx, groupID, session)
		require.NoError(t, err)
		require.Equal(t, concurrentWinner, accountID)
		require.Equal(t, originalTTL-10*time.Second, mr.TTL(buildSessionKey(groupID, session)))
	})

	t.Run("bind missing key with expiration", func(t *testing.T) {
		const session = "missing"
		changed, err := cache.RebindSessionAccountIDIfMatch(ctx, groupID, session, originalAccount, retryAccount, retryTTL)
		require.NoError(t, err)
		require.True(t, changed)

		accountID, err := cache.GetSessionAccountID(ctx, groupID, session)
		require.NoError(t, err)
		require.Equal(t, retryAccount, accountID)
		require.Equal(t, retryTTL, mr.TTL(buildSessionKey(groupID, session)))

		mr.FastForward(retryTTL)
		_, err = cache.GetSessionAccountID(ctx, groupID, session)
		require.ErrorIs(t, err, service.ErrStickySessionNotFound)
	})
}
