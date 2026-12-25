"""One atomic, rolling 60-second budget for both the environment and its agent."""

from uuid import UUID, uuid4

from redis.asyncio import Redis

_WINDOW = """
local now = redis.call('TIME')
local ms = now[1]*1000 + math.floor(now[2]/1000)
local retry = 0
for i,key in ipairs(KEYS) do
  redis.call('ZREMRANGEBYSCORE',key,'-inf',ms-60000)
  local excess = redis.call('ZCARD',key) - tonumber(ARGV[i])
  if excess >= 0 then
    local entry = redis.call('ZRANGE',key,excess,excess,'WITHSCORES')
    retry = math.max(retry, tonumber(entry[2]) + 60000 - ms)
  end
end
if retry == 0 then
  for _,key in ipairs(KEYS) do
    redis.call('ZADD',key,ms,ARGV[#KEYS+1])
    redis.call('PEXPIRE',key,60000)
  end
end
return math.ceil(retry/1000)
"""


async def consume(
    redis: Redis,
    environment_id: UUID,
    max_rpm: int,
    agent_id: UUID | None = None,
    agent_rpm: int | None = None,
) -> int:
    """Return 0 to admit or the Retry-After seconds. Redis errors propagate to the caller."""
    prefix = f"ag:{{{environment_id}}}:rpm"
    keys, limits = [prefix], [max_rpm]
    if agent_id is not None:
        if agent_rpm is None:
            raise ValueError("Missing agent quota")
        keys.append(f"{prefix}:{agent_id}")
        limits.append(agent_rpm)
    if min(limits) < 1:
        raise ValueError("Invalid quota")
    return await redis.eval(_WINDOW, len(keys), *keys, *limits, uuid4().hex)
