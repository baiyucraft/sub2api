-- One atomic operation per observation or claim. The only clock is Redis.
-- Each domain has a state hash and a bounded sorted set of counters.
local clock = redis.call('TIME')
local sec = tonumber(clock[1])
local now = sec * 1000 + math.floor(tonumber(clock[2]) / 1000)
local op = ARGV[1]

local function number(v)
    return tonumber(v) or 0
end

local function load(key, window, width)
    local v = redis.call('HMGET', key, 'until', 'delay', 'owner', 'lease', 'overload',
                         'samples', 'failures', 'last', 'trip_n', 'trip_f')
    return {key=key, window=window, width=width, deadline=number(v[1]), delay=number(v[2]),
            owner=v[3], lease=number(v[4]), overload=number(v[5]), samples=number(v[6]),
            failures=number(v[7]), last=number(v[8]), trip_n=number(v[9]), trip_f=number(v[10])}
end

-- The member at second S holds totals just before S's first observation.
-- Subtracting the first in-range member yields a sliding window without
-- storing one entry per request or scanning all 300 seconds on the hot path.
local function counts(d, first)
    if d.last < first then return 0, 0 end
    local base = redis.call('ZRANGEBYSCORE', d.window, first, '+inf', 'LIMIT', 0, 1)
    if not base[1] then return 0, 0 end
    local n, f = string.match(base[1], '^(%d+):(%d+)$')
    return d.samples - tonumber(n), d.failures - tonumber(f)
end

local function record(d, failed)
    if sec ~= d.last then
        redis.call('ZREMRANGEBYSCORE', d.window, '-inf', sec - d.width)
        redis.call('ZADD', d.window, sec, d.samples .. ':' .. d.failures)
        redis.call('EXPIRE', d.window, d.width + 1)
        d.last = sec
    end
    d.samples = d.samples + 1
    if failed then d.failures = d.failures + 1 end
    redis.call('HSET', d.key, 'samples', d.samples, 'failures', d.failures, 'last', sec)
    redis.call('EXPIRE', d.key, math.max(d.width + 1, math.ceil((d.overload - now) / 1000)))
    return counts(d, sec - d.width + 1)
end

local function state(d)
    if not d or d.deadline == 0 then return 'healthy' end
    if d.deadline > now then return 'open' end
    return 'half_open'
end

-- Mask historical state per candidate, without deleting another request's
-- lease or counters. Recent overload shares storage with the account breaker
-- but remains an independent policy.
local function visible(a, r, hide_account, hide_route, hide_overload)
    if hide_account then
        a.deadline, a.lease, a.last = 0, 0, 0
    end
    if hide_route then r = nil end
    if hide_overload then a.overload = 0 end
    return a, r
end
local function apply_policy(a, r, mask)
    return visible(a, r, mask % 2 == 1, math.floor(mask / 2) % 2 == 1, mask >= 4)
end

local function snapshot(a, r, event)
    local rs, as = state(r), state(a)
    local probe = a.lease > now or (r and r.lease > now)
    local wait = math.max(0, a.deadline - now, a.lease - now,
                          r and r.deadline - now or 0, r and r.lease - now or 0)
    local n, f, reason
    if rs ~= 'healthy' then
        n, f, reason = r.trip_n, r.trip_f, 'route_' .. rs
    elseif as ~= 'healthy' then
        n, f, reason = a.trip_n, a.trip_f, 'account_' .. as
    else
        n, f = counts(a, sec - a.width + 1)
        if r and n == 0 then n, f = counts(r, sec - r.width + 1) end
        reason = a.overload > now and 'recent_overload' or ''
        if a.overload > now then wait = a.overload - now end
    end
    return {rs, as, event or reason, f, n, math.ceil(wait / 1000),
            probe and 1 or 0, a.overload > now and 1 or 0}
end

-- KEYS per ID: account, account window, route, route window. For independent
-- accounts the last two keys repeat the first two and are never read twice.
if op == 'read' then
    local routes, rows = {}, {}
    for i = 1, #KEYS, 4 do
        local a = load(KEYS[i], KEYS[i+1], 300)
        local key = KEYS[i+2]
        local r
        if key ~= a.key then
            r = routes[key] or load(key, KEYS[i+3], 60)
            routes[key] = r
        end
        a, r = apply_policy(a, r, number(ARGV[#rows+2]))
        rows[#rows+1] = snapshot(a, r)
    end
    return rows
end

local a = load(KEYS[1], KEYS[2], 300)
local r
if KEYS[3] ~= KEYS[1] then r = load(KEYS[3], KEYS[4], 60) end
local token, credential = ARGV[2], ARGV[3]
-- Bind a random lease generation to the full selection. A route lease cannot
-- be settled by a different account sharing that route, even with its token.
local owner = token .. ':' .. a.key .. ':' .. KEYS[3] .. ':' .. credential
local function owns(d)
    return d and d.owner == owner and d.lease > now
end
local account_probe, route_probe = owns(a), owns(r)
local function reserve(d)
    redis.call('HSET', d.key, 'owner', owner, 'lease', now + 30000)
    redis.call('EXPIRE', d.key, math.max(86400, math.ceil((d.overload - now) / 1000)))
end
if op == 'claim' then
    a, r = apply_policy(a, r, number(ARGV[4]))
    if a.deadline > now or a.lease > now or (r and (r.deadline > now or r.lease > now)) then
        return 0
    end
    if a.deadline == 0 and (not r or r.deadline == 0) then return 0 end
    if a.deadline > 0 then reserve(a) end
    if r and r.deadline > 0 then reserve(r) end
    return 1
end
if op == 'renew' then
    if not account_probe and not route_probe then return 0 end
    if account_probe then reserve(a) end
    if route_probe then reserve(r) end
    return 1
end

local outcome = ARGV[4]
local route_delay, account_delay, overload_ttl = tonumber(ARGV[5]), tonumber(ARGV[6]), tonumber(ARGV[7])
if token ~= '' then
    if not account_probe and not route_probe then return nil end
    local function release(d)
        redis.call('HDEL', d.key, 'owner', 'lease')
        d.lease = 0
    end
    if account_probe then release(a) end
    if route_probe then release(r) end
end
if outcome == 'cancel' then return nil end
local function transition(event)
    local account, route = visible(a, r, account_delay == 0, route_delay == 0, overload_ttl == 0)
    return snapshot(account, route, event)
end
local event
local failed = outcome ~= 'success'
local overloaded = outcome == 'overload' or outcome == 'shared_overload'
local shared = outcome == 'shared_overload'
if overloaded and overload_ttl > 0 then
    if a.overload <= now then event = 'recent_overload' end
    a.overload = now + overload_ttl * 1000
    redis.call('HSET', a.key, 'overload', a.overload)
    if redis.call('TTL', a.key) < overload_ttl then redis.call('EXPIRE', a.key, overload_ttl) end
end
-- An ordinary request already in flight when either breaker opened can still
-- signal recent overload, but must not affect samples or settle a probe.
if token == '' and ((account_delay > 0 and a.deadline > 0) or
                   (route_delay > 0 and r and r.deadline > 0)) then
    if event then return transition(event) end
    return nil
end

local function trip(d, delay, n, f)
    d.deadline, d.delay, d.trip_n, d.trip_f = now + delay * 1000, delay, n, f
    redis.call('HSET', d.key, 'until', d.deadline, 'delay', delay, 'trip_n', n, 'trip_f', f)
    -- Retain a quiet half-open breaker well past cooldown without retaining
    -- abandoned account or old route identities indefinitely.
    redis.call('EXPIRE', d.key, math.max(86400, math.ceil((d.overload - now) / 1000)))
end

local function recover(d)
    redis.call('DEL', d.key, d.window)
    d.deadline, d.delay, d.samples, d.failures, d.last = 0, 0, 0, 0, 0
    if d.overload > now then
        redis.call('HSET', d.key, 'overload', d.overload)
        redis.call('PEXPIRE', d.key, d.overload - now)
    end
end

-- For each failure class, remember the most recent key and the last time
-- another key failed. Repeating a key (even via another account) cannot
-- extend the other key's evidence. Missing credentials never prove sharing.
local function corroborated()
    if shared then redis.call('HSET', r.key, 'explicit', sec) end
    local kind = overloaded and 'overload_' or 'failure_'
    local v = redis.call('HMGET', r.key, kind .. 'key', kind .. 'at', kind .. 'other', 'explicit')
    local other = number(v[3])
    if credential ~= '' then
        if v[1] and v[1] ~= credential then other = number(v[2]) end
        redis.call('HSET', r.key, kind .. 'key', credential, kind .. 'at', sec, kind .. 'other', other)
    end
    return other > sec - 60 or (overloaded and number(v[4]) > sec - 60)
end

if r and route_delay > 0 then
    if route_probe then
        if failed then
            shared = true
            trip(r, math.min(300, r.delay * 2), r.trip_n, r.trip_f)
            event = 'route_reopen'
        else
            recover(r)
            event = 'route_recovered'
        end
    elseif r.deadline == 0 then
        local n, f = record(r, failed)
        local streak = false
        local evidence = false
        if failed then
            shared = corroborated()
            evidence = shared
            local prev = redis.call('HMGET', r.key, 'prev', 'prev2')
            streak = number(prev[2]) > sec - 60
            redis.call('HSET', r.key, 'prev', sec, 'prev2', number(prev[1]))
        else
            redis.call('HDEL', r.key, 'prev', 'prev2')
            if n >= 6 and f * 2 >= n then
                -- A success can be the sixth observation of a 3/6 window.
                local v = redis.call('HMGET', r.key, 'failure_other', 'overload_other', 'explicit')
                evidence = math.max(number(v[1]), number(v[2]), number(v[3])) > sec - 60
            end
        end
        if evidence and (streak or (n >= 6 and f * 2 >= n)) then
            trip(r, route_delay, n, f)
            event = 'route_open'
        end
    end
end

-- Participants are accounts with attributable observations in five minutes.
-- Include poor ratios before the trip sample minimum so a simultaneous outage
-- can suppress the first new breaker, not just the very last one.
local function platform_guard(abnormal, eligible)
    for i = 5, 6 do
        redis.call('ZREMRANGEBYSCORE', KEYS[i], '-inf', sec - 300)
    end
    redis.call('ZADD', KEYS[5], sec, a.key)
    redis.call('EXPIRE', KEYS[5], 301)
    if abnormal then
        redis.call('ZADD', KEYS[6], sec, a.key)
        redis.call('EXPIRE', KEYS[6], 301)
    else
        redis.call('ZREM', KEYS[6], a.key)
    end
    if not eligible then return false end
    local active = redis.call('ZCARD', KEYS[5])
    if active < 3 or redis.call('ZCARD', KEYS[6]) ~= active then return false end
    if redis.call('SET', KEYS[7], 1, 'NX', 'EX', 60) then
        event = 'platform_all_unhealthy'
    end
    return true
end

if account_delay > 0 and not shared then
    if account_probe then
        if failed then
            trip(a, math.min(900, a.delay * 2), a.trip_n, a.trip_f)
            event = 'account_reopen'
        else
            recover(a)
            event = 'account_recovered'
        end
        platform_guard(failed, false)
    elseif a.deadline == 0 and not route_probe then
        local n, f = record(a, failed)
        local recent, bad = counts(a, math.floor(sec / 30) * 30 - 30)
        local burst = recent >= 100 and recent == bad
        local high = f * 100 > n * 95
        local eligible = failed and (burst or (n >= 20 and high))
        if not platform_guard(high or burst, eligible) and eligible then
            if burst then n, f = recent, bad end
            trip(a, account_delay, n, f)
            event = 'account_open'
        end
    end
end

if event then return transition(event) end
return nil
