package repository

import (
	"context"
	"strconv"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/redis/go-redis/v9"
)

func adaptiveConcurrencyKey(target service.ConcurrencyTarget) string {
	return "concurrency:adaptive:v1:" + target.Key()
}

// Admission and feedback share one hash per real pool. The snapshot revision
// orders *changes* of (ceiling, start). Unrelated row writes advance the fence
// without resetting the controller. Old snapshots can neither increase the
// current limit nor overwrite a newer configuration.
const adaptiveConcurrencyLua = `
local function adaptiveLimit(key, ceiling, start, revision)
	local state = redis.call('HMGET', key, 'ceiling', 'start', 'revision', 'limit', 'generation')
	local oldRevision = tonumber(state[3]) or 0
	local limit = tonumber(state[4])
	local generation = tonumber(state[5]) or 0
	if not limit or tonumber(state[1]) ~= ceiling or tonumber(state[2]) ~= start then
		if limit and oldRevision > tonumber(revision) then
			return math.max(1, math.min(ceiling, limit)), -1
		end
		limit = start
		generation = generation + 1
		redis.call('HSET', key, 'ceiling', ceiling, 'start', start, 'revision', revision,
			'limit', limit, 'generation', generation, 'successes', 0, 'next_ms', 0, 'demand_until', 0)
	elseif oldRevision < tonumber(revision) then
		redis.call('HSET', key, 'revision', revision)
	end
	redis.call('EXPIRE', key, 86400)
	return math.max(1, math.min(ceiling, limit)), generation
end

local function admissionLimit(key, ceiling, start, revision, occupied, now)
	local limit, generation = adaptiveLimit(key, tonumber(ceiling), tonumber(start), revision)
	-- Remember a blocked attempt even if the queue has drained by completion.
	if generation > 0 and occupied >= limit then
		redis.call('HSET', key, 'demand_until', now + 60)
	end
	return limit, generation
end
`

var observeAdaptiveConcurrencyScript = redis.NewScript(adaptiveConcurrencyLua + `
	redis.replicate_commands()
	local key = KEYS[1]
	local ceiling = tonumber(ARGV[1])
	local admitted = tonumber(ARGV[7])
	if admitted ~= 0 and admitted ~= tonumber(redis.call('HGET', key, 'generation')) then return 0 end
	local limit, generation = adaptiveLimit(key, ceiling, tonumber(ARGV[2]), ARGV[3])
	if generation < 0 or (admitted ~= 0 and admitted ~= generation) then return limit end

	local t = redis.call('TIME')
	local now = tonumber(t[1])
	local ms = now * 1000 + math.floor(tonumber(t[2]) / 1000)
	local state = redis.call('HMGET', key, 'successes', 'next_ms', 'demand_until')
	local successes = 0
	local nextLimit = limit
	local ready = ms >= tonumber(state[2])
	if ARGV[4] == 'overload' then
		if ready then nextLimit = math.max(1, math.floor(limit * 4 / 5)) end
	elseif ARGV[4] == 'success' then
		successes = math.min(20, tonumber(state[1]) + 1)
		if ready and successes == 20 and limit < ceiling then
			-- Some callers release their slot before reporting the outcome.
			-- Include waits, recent contention and still-active ordinary/Live slots.
			local demand = tonumber(state[3]) > now or tonumber(redis.call('GET', KEYS[2]) or '0') > 0
			if not demand then
				local regular = redis.call('ZCOUNT', KEYS[3], '(' .. (now - tonumber(ARGV[5])), '+inf')
				local live = redis.call('ZCOUNT', KEYS[4], '(' .. (now - tonumber(ARGV[6])), '+inf')
				demand = regular + live >= limit
			end
			if demand then nextLimit = limit + 1 end
		end
	end
	if nextLimit ~= limit then
		redis.call('HSET', key, 'limit', nextLimit, 'generation', generation + 1,
			'successes', 0, 'next_ms', ms + 60000, 'demand_until', 0)
		return {limit, nextLimit}
	else
		redis.call('HSET', key, 'successes', successes)
	end
	return nextLimit
`)

func (c *concurrencyCache) ObserveAdaptiveConcurrency(ctx context.Context, target service.ConcurrencyTarget, generation int64, success, overload bool) (*service.AdaptiveState, error) {
	p := target.Adaptive
	if !service.AdaptiveConcurrencyEnabled(ctx) || p.Ceiling <= 0 || target.Limit <= 0 {
		return nil, nil
	}
	outcome := "failure"
	if overload {
		outcome = "overload"
	} else if success {
		outcome = "success"
	}
	slot, live, wait, _, _ := targetKeys(target)
	raw, err := observeAdaptiveConcurrencyScript.Run(ctx, c.rdb, []string{adaptiveConcurrencyKey(target), wait, slot, live},
		p.Ceiling, p.Start, p.Revision, outcome, c.slotTTLSeconds, liveLeaseTTLSeconds, generation).Result()
	if err != nil {
		return nil, err
	}
	// Only the Redis writer that actually changed the limit receives the pair.
	// A stale receipt, unchanged limit or cooldown returns a scalar.
	pair, changed := raw.([]any)
	if !changed {
		return nil, nil
	}
	oldLimit, newLimit, err := scriptInt64Pair(pair)
	if err != nil {
		return nil, err
	}
	reason := "concurrency_decreased"
	if newLimit > oldLimit {
		reason = "concurrency_increased"
	}
	return &service.AdaptiveState{Reason: reason, PreviousConcurrency: int(oldLimit), EffectiveConcurrency: int(newLimit), RetryAfterSeconds: 60}, nil
}

// Use the same pipelined read for scheduler loads and diagnostics. No per-key
// Redis round trip, initialization, TTL refresh or demand signal on reads.
type adaptiveLimitRead struct {
	policy service.AdaptiveConcurrencyPolicy
	cmd    *redis.SliceCmd
}

func readAdaptiveLimit(ctx context.Context, pipe redis.Pipeliner, target service.ConcurrencyTarget) adaptiveLimitRead {
	return adaptiveLimitRead{policy: target.Adaptive, cmd: pipe.HMGet(ctx, adaptiveConcurrencyKey(target), "ceiling", "start", "revision", "limit")}
}

func (r adaptiveLimitRead) effective() int {
	p := r.policy
	fields, err := r.cmd.Result()
	if err != nil || len(fields) != 4 {
		return p.Start
	}
	var state [4]int64
	for i, v := range fields {
		value, ok := v.(string)
		if !ok {
			return p.Start
		}
		state[i], err = strconv.ParseInt(value, 10, 64)
		if err != nil {
			return p.Start
		}
	}
	if (state[0] != int64(p.Ceiling) || state[1] != int64(p.Start)) && state[2] <= p.Revision {
		return p.Start
	}
	return max(1, min(p.Ceiling, int(state[3])))
}

func (c *concurrencyCache) GetAdaptiveConcurrencyBatch(ctx context.Context, targets []service.ConcurrencyTarget) (map[string]int, error) {
	pipe := c.rdb.Pipeline()
	reads := make(map[string]adaptiveLimitRead, len(targets))
	for _, target := range targets {
		key := target.Key()
		if _, ok := reads[key]; !ok {
			reads[key] = readAdaptiveLimit(ctx, pipe, target)
		}
	}
	if _, err := pipe.Exec(ctx); err != nil {
		return nil, err
	}
	limits := make(map[string]int, len(reads))
	for key, read := range reads {
		limits[key] = read.effective()
	}
	return limits, nil
}
