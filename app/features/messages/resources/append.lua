-- KEYS: meta, events, lease, index, optional attempt checkpoint
-- ARGV: token, frame, ending state, retention ms, id, optional sequence and checkpoint TTL ms
-- NOTE: a writer whose lease lapsed is fenced out even if it never noticed
if redis.call('get', KEYS[3]) ~= ARGV[1] then
    return -1
end

if redis.call('hget', KEYS[1], 'state') ~= 'running' then
    return 0
end

if KEYS[5] then
    -- Compare decimal strings without rounding large sequence numbers through a Lua double.
    local last = redis.call('get', KEYS[5])
    if last and (#last > #ARGV[6] or (#last == #ARGV[6] and last >= ARGV[6])) then
        return -2
    end
end

push(KEYS[1], KEYS[2], ARGV[2])
if KEYS[5] then
    redis.call('set', KEYS[5], ARGV[6], 'px', ARGV[7])
end
if ARGV[3] ~= '' then
    finish(KEYS[1], KEYS[2], KEYS[3], KEYS[4], ARGV[5], ARGV[4], ARGV[3])
else
    redis.call('pexpire', KEYS[2], ARGV[4])
end

return 1
