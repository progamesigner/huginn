-- KEYS: meta
-- ARGV: owner
if redis.call('hget', KEYS[1], 'owner') ~= ARGV[1] then
    return false
end

local state = redis.call('hget', KEYS[1], 'state')
if state == 'running' then
    redis.call('hset', KEYS[1], 'cancel', 1)
end

return state
