"""Deliver a JSON event to a pinned, certificate-verified HTTPS address."""

import asyncio

import httpx

from app.core.security import AgentIdentity, authorize_target
from app.core.webhook import configured, credential
from app.engine.retry import UNKNOWN, Result, retry_after


async def deliver(job):
    endpoint = configured()
    if not endpoint or job.target != endpoint.url or job.cached_only:
        return UNKNOWN
    agent = AgentIdentity(job.environment_id, endpoint.agent_id, b"", (endpoint.origin,), 1)
    try:
        token = credential("AG_WEBHOOK_TOKEN")
        async with asyncio.timeout(5):
            destination = await authorize_target(agent, endpoint.url)
    except (PermissionError, ValueError):
        return Result("failed_fast", "permanent_failure")
    except (OSError, TimeoutError):
        return Result("dlq", "retryable_failure")
    headers = {
        "Host": endpoint.host,
        "Idempotency-Key": str(job.upstream_key),
        "Authorization": "Bearer " + token,
    }
    url = httpx.URL(endpoint.url).copy_with(host=destination.address, port=destination.port)
    try:
        # Keep the simulator credentials and cookie jar out of the outbound client.
        async with (
            asyncio.timeout(12),
            httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=10) as client,
            client.stream(
                "POST",
                url,
                headers=headers,
                json=job.body,
                extensions={"sni_hostname": endpoint.host},
            ) as response,
        ):
            status = response.status_code
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        return Result("dlq", "retryable_failure")
    except (httpx.HTTPError, TimeoutError):
        return UNKNOWN
    # Success confirms HTTP delivery only. No receiver response body is persisted.
    if 200 <= status < 300:
        return Result("succeeded", "success", status, {"delivered": True})
    if status in {400, 401, 403, 404, 405, 413, 415, 422}:
        return Result("failed_fast", "permanent_failure", status)
    if status == 429:
        return Result(
            "dlq",
            "retryable_failure",
            status,
            retry_after=retry_after(response.headers.get("Retry-After", "")),
        )
    return Result("outcome_unknown", "uncertain", status)
