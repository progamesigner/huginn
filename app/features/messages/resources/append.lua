-- KEYS: meta, events, lease, index
-- ARGV: token, frame, ending state or empty, retention ms, id
-- NOTE: a writer whose lease lapsed is fenced out even if it never noticed
if redis.call('get', KEYS[3]) ~= ARGV[1] then
    return -1
end

if redis.call('hget', KEYS[1], 'state') ~= 'running' then
    return 0
end

push(KEYS[1], KEYS[2], ARGV[2])
if ARGV[3] ~= '' then
    finish(KEYS[1], KEYS[2], KEYS[3], KEYS[4], ARGV[5], ARGV[4], ARGV[3])
else
    redis.call('pexpire', KEYS[2], ARGV[4])
end

return 1
