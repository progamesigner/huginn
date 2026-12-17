-- KEYS: meta, events, lease
-- ARGV: owner, cursor, limit
-- NOTE: a turn that is missing and one that belongs to someone else look the same
if redis.call('hget', KEYS[1], 'owner') ~= ARGV[1] then
    return false
end

local count = redis.call('llen', KEYS[2])
local limit = tonumber(ARGV[3])
local frames = {}
if limit > 0 and tonumber(ARGV[2]) < count then
    frames = redis.call('lrange', KEYS[2], ARGV[2], tonumber(ARGV[2]) + limit - 1)
end

return {redis.call('hget', KEYS[1], 'state'), redis.call('exists', KEYS[3]), count, frames, redis.call('hget', KEYS[1], 'epoch') or ''}
