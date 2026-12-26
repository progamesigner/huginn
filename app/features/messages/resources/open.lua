-- KEYS: meta, events, lease, index
-- ARGV: owner, token, lease ms, retention ms, capacity, id, keep, epoch
redis.call('zremrangebyscore', KEYS[4], '-inf', now())
if redis.call('zcard', KEYS[4]) >= tonumber(ARGV[5])
    and not (ARGV[7] == '1' and redis.call('zscore', KEYS[4], ARGV[6])) then
    return 0
end

if ARGV[7] == '1' then
    -- NOTE: resuming never undoes an ending; 2 tells the caller the turn already ended
    local state = redis.call('hget', KEYS[1], 'state')
    if state and state ~= 'running' then
        return 2
    end
    if not state then
        redis.call('del', KEYS[2])
    end
else
    redis.call('del', KEYS[1], KEYS[2])
end
if ARGV[8] and ARGV[8] ~= '' and not redis.call('hget', KEYS[1], 'epoch') then
    redis.call('hset', KEYS[1], 'epoch', ARGV[8])
end
redis.call('hset', KEYS[1], 'owner', ARGV[1], 'state', 'running')
redis.call('set', KEYS[3], ARGV[2], 'px', ARGV[3])
redis.call('zadd', KEYS[4], now() + ARGV[4], ARGV[6])
redis.call('pexpire', KEYS[4], ARGV[4])
redis.call('pexpire', KEYS[1], ARGV[4])
return 1
