-- KEYS: idempotency record
-- ARGV: fingerprint, pending ms
if redis.call('hsetnx', KEYS[1], 'fp', ARGV[1]) == 1 then
    redis.call('hset', KEYS[1], 'turn', '')
    redis.call('pexpire', KEYS[1], ARGV[2])
    return {1}
end

return {0, redis.call('hget', KEYS[1], 'fp'), redis.call('hget', KEYS[1], 'turn')}
