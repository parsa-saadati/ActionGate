"""One atomic breaker per environment and host. Redis supplies the shared clock."""

from datetime import UTC, datetime

HOST = "chaos-upstream"

_SCRIPT = """
local state, errors = KEYS[1], KEYS[2]
local op, token = ARGV[1], ARGV[2]
local t=redis.call('TIME')
local now=t[1]*1000+math.floor(t[2]/1000)
local until_ms=tonumber(redis.call('HGET',state,'until') or 0)
local probe=redis.call('HGET',state,'probe')
local probe_until=tonumber(redis.call('HGET',state,'probe_until') or 0)
redis.call('ZREMRANGEBYSCORE',errors,'-inf',now-60000)
local function close()
    redis.call('DEL',state,errors)
    until_ms=0
end
if op=='reset' then close() end
if op=='read' or op=='reset' then
    local status='closed'
    if until_ms>now then status='open'
    elseif until_ms>0 then status='half_open' end
    return {status,redis.call('ZCARD',errors),until_ms}
end
if op=='acquire' then
    if until_ms>now then return until_ms-now end
    if until_ms>0 then
        if probe_until>now then return math.min(1000,probe_until-now) end
        redis.call('HSET',state,'probe',token,'probe_until',now+30000)
        if ARGV[3]=='batch' then return -1 end
    end
    return 0
end
if until_ms>0 and probe~=token then
    if op~='success' or not probe then return 0 end
    for i=3,#ARGV do
        if ARGV[i]==probe then close() break end
    end
    return 0
end
if op=='success' then close()
else
    redis.call('ZADD',errors,now,token)
    redis.call('PEXPIRE',errors,61000)
    if probe==token or redis.call('ZCARD',errors)>=5 then
        redis.call('HSET',state,'until',now+30000)
        redis.call('HDEL',state,'probe','probe_until')
    end
end
return 0
"""


def keys(uid, host=HOST):
    prefix = f"ag:{{{uid}}}:circuit:{host}"
    return prefix, prefix + ":errors"


async def breaker(redis, uid, operation, token="", *, host=HOST):
    result = await redis.eval(_SCRIPT, 2, *keys(uid, host), operation, str(token))
    if operation not in {"read", "reset"}:
        return result
    state, failures, until_ms = result
    if isinstance(state, bytes):
        state = state.decode()
    data = {"host": host, "state": state, "failures": failures}
    if state == "open":
        data["open_until"] = (
            datetime.fromtimestamp(until_ms / 1000, UTC).isoformat().replace("+00:00", "Z")
        )
    return data


async def breaker_batch(redis, calls):
    """Coalesce like operations on one circuit. Keep mixed results in original order."""
    if not calls:
        return []
    uid, host, operation, token = calls[0]
    if len(calls) == 1:
        return [await breaker(redis, uid, operation, token, host=host)]
    if all(call[:3] == calls[0][:3] for call in calls):
        if operation == "acquire":
            wait = await redis.eval(_SCRIPT, 2, *keys(uid, host), operation, str(token), "batch")
            if wait == -1:  # The first token alone owns the half-open probe.
                return [0] + [1000] * (len(calls) - 1)
            return [wait] * len(calls)
        if operation == "success":
            await redis.eval(_SCRIPT, 2, *keys(uid, host), operation, *(str(c[3]) for c in calls))
            return [0] * len(calls)
    async with redis.pipeline(transaction=False) as pipe:
        for uid, host, operation, token in calls:
            pipe.eval(_SCRIPT, 2, *keys(uid, host), operation, str(token))
        return await pipe.execute()
