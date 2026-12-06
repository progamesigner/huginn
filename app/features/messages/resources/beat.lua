-- KEYS: meta, events, lease, index
-- ARGV: token, lease ms, retention ms, id
if redis.call('get', KEYS[3]) ~= ARGV[1] then
    return -1
end

redis.call('pexpire', KEYS[3], ARGV[2])
retain(KEYS[1], KEYS[2], KEYS[4], ARGV[4], ARGV[3])
if redis.call('hexists', KEYS[1], 'cancel') == 1 then
    return 0
end

return 1
