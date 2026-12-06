-- KEYS: idempotency record
-- ARGV: claim id
-- NOTE: a record already bound to a turn belongs to that turn and lapses with it
if redis.call('hget', KEYS[1], 'claim') == ARGV[1] and redis.call('hget', KEYS[1], 'turn') == '' then
    return redis.call('del', KEYS[1])
end

return 0
