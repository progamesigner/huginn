-- KEYS: meta, events, lease, index
-- ARGV: ending state, frame, retention ms, id
-- NOTE: only a turn whose owner lost its lease may be ended by someone else
if redis.call('hget', KEYS[1], 'state') ~= 'running' then
    return 0
end

if redis.call('exists', KEYS[3]) == 1 then
    return 0
end

push(KEYS[2], ARGV[2])
finish(KEYS[1], KEYS[2], KEYS[3], KEYS[4], ARGV[4], ARGV[3], ARGV[1])

return 1
