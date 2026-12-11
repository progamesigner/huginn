-- KEYS: meta, events, lease, index
-- ARGV: owner, token, lease ms, retention ms, capacity, id, idempotency record or empty,
--       '1' to keep the events a lapsed turn already has, and leave an ended one ended
if ARGV[7] ~= '' and (redis.call('hget', ARGV[7], 'claim') ~= ARGV[6] or redis.call('hget', ARGV[7], 'turn') ~= '') then
    return -1
end

redis.call('zremrangebyscore', KEYS[4], '-inf', now())
if redis.call('zcard', KEYS[4]) >= tonumber(ARGV[5]) then
    return 0
end

if ARGV[8] == '1' then
    -- NOTE: resuming never undoes an ending; 2 tells the caller the turn already ended
    local state = redis.call('hget', KEYS[1], 'state')
    if state and state ~= 'running' then
        return 2
    end
else
    redis.call('del', KEYS[1], KEYS[2])
end
redis.call('hset', KEYS[1], 'owner', ARGV[1], 'state', 'running')
redis.call('set', KEYS[3], ARGV[2], 'px', ARGV[3])
redis.call('zadd', KEYS[4], now() + ARGV[4], ARGV[6])
redis.call('pexpire', KEYS[4], ARGV[4])
redis.call('pexpire', KEYS[1], ARGV[4])
if ARGV[7] ~= '' then
    redis.call('hset', KEYS[1], 'idem', ARGV[7])
    redis.call('hset', ARGV[7], 'turn', ARGV[6])
    redis.call('pexpire', ARGV[7], ARGV[4])
end

return 1
