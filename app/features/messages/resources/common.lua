-- NOTE: the index score is the instant a turn stops counting against capacity
local function now()
    local t = redis.call('time')
    return t[1] * 1000 + math.floor(t[2] / 1000)
end

local function retain(meta, events, index, id, retention)
    redis.call('pexpire', meta, retention)
    redis.call('pexpire', events, retention)
    redis.call('zadd', index, 'XX', now() + retention, id)
    -- NOTE: an idle index would otherwise outlive the last turn it ever counted
    redis.call('pexpire', index, retention)

end

-- NOTE: the id is assigned here, so concurrent writers could never skip or repeat one
local function push(meta, events, frame)
    local id = redis.call('llen', events) + 1
    local epoch = redis.call('hget', meta, 'epoch')
    local cursor = epoch and (epoch .. ':' .. id) or id
    redis.call('rpush', events, 'id: ' .. cursor .. '\n' .. frame)
end

local function finish(meta, events, lease, index, id, retention, state)
    redis.call('hset', meta, 'state', state)
    redis.call('del', lease)
    retain(meta, events, index, id, retention)
end
