"""One atomic, rolling 60-second budget for both the environment and its agent."""

from uuid import UUID, uuid4

from redis.asyncio import Redis

_WINDOW = """
local now = redis.call('TIME')
local ms = now[1]*1000 + math.floor(now[2]/1000)
local count = tonumber(ARGV[#KEYS+1])
local prefix = ARGV[#KEYS+2]
local allowed = count
local retry = 0
for i,key in ipairs(KEYS) do
  redis.call('ZREMRANGEBYSCORE',key,'-inf',ms-60000)
  local excess = redis.call('ZCARD',key) - tonumber(ARGV[i])
  allowed = math.min(allowed, math.max(0, -excess))
  if excess >= 0 then
    local entry = redis.call('ZRANGE',key,excess,excess,'WITHSCORES')
    retry = math.max(retry, tonumber(entry[2]) + 60000 - ms)
  end
end
if allowed > 0 then
  local members = {}
  for j=1,allowed do
    members[2*j-1]=ms
    members[2*j]=prefix..':'..j
  end
  for _,key in ipairs(KEYS) do
    redis.call('ZADD',key,unpack(members))
    redis.call('PEXPIRE',key,60000)
  end
end
if allowed == count then return 0 end
if allowed == 0 then return math.ceil(retry/1000) end
for i,key in ipairs(KEYS) do
  if redis.call('ZCARD',key) >= tonumber(ARGV[i]) then
    local entry = redis.call('ZRANGE',key,0,0,'WITHSCORES')
    retry = math.max(retry, tonumber(entry[2]) + 60000 - ms)
  end
end
return {allowed,math.ceil(retry/1000)}
"""


async def consume(
    redis: Redis,
    environment_id: UUID,
    max_rpm: int,
    agent_id: UUID | None = None,
    agent_rpm: int | None = None,
) -> int:
    """Return 0 to admit or the Retry-After seconds. Redis errors propagate to the caller."""
    return (await consume_batch(redis, environment_id, max_rpm, agent_id, agent_rpm, 1))[0]


async def consume_batch(redis, environment_id, max_rpm, agent_id, agent_rpm, count):
    """Charge both rolling windows in one atomic operation, including partial grants."""
    if not 1 <= count <= 128:
        raise ValueError("Invalid batch size")
    prefix = f"ag:{{{environment_id}}}:rpm"
    keys, limits = [prefix], [max_rpm]
    if agent_id is not None:
        if agent_rpm is None:
            raise ValueError("Missing agent quota")
        keys.append(f"{prefix}:{agent_id}")
        limits.append(agent_rpm)
    if min(limits) < 1:
        raise ValueError("Invalid quota")
    result = await redis.eval(_WINDOW, len(keys), *keys, *limits, count, uuid4().hex)
    if isinstance(result, int):
        return [result] * count
    allowed, retry = result
    return [0] * allowed + [retry] * (count - allowed)
