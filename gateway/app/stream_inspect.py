"""Compare one stream receipt with a read-only snapshot of the local receiver journal."""

import argparse
import asyncio
import json
import os
from uuid import UUID

import httpx
from sqlalchemy import select

from app.db import make_engine
from app.models import StreamAction, StreamResult
from app.seed import ENVIRONMENT, STREAM_AGENT


async def inspect_effect(client, key, amount, currency):
    # Only GET. In particular, an unavailable journal must never trigger a POST.
    before = (await client.get("/stats")).raise_for_status().json()["effects"]
    seen = 0
    result = "not_observed"
    async with client.stream("GET", "/effects") as response:
        response.raise_for_status()
        async for line in response.aiter_lines():
            uid, value, unit = line.split("\t")
            seen += 1
            if uid == key.hex:
                if result != "not_observed":
                    raise ValueError("Duplicate receiver key")
                result = "matched" if (int(value), unit) == (amount, currency) else "mismatch"
    after = (await client.get("/stats")).raise_for_status().json()["effects"]
    if before != seen or after != seen:
        raise ValueError("Journal changed or incomplete. Drain work before inspecting.")
    return result


async def compare(action_id):
    engine = make_engine()
    try:
        async with engine.connect() as db:
            query = (
                select(
                    StreamAction.upstream_key,
                    StreamAction.amount,
                    StreamAction.currency,
                    StreamResult.status,
                )
                .outerjoin(StreamResult, StreamResult.id == StreamAction.id)
                .where(
                    StreamAction.compact,
                    StreamAction.id == action_id,
                    StreamAction.environment_id == ENVIRONMENT,
                    StreamAction.agent_id == STREAM_AGENT,
                )
            )
            row = (await db.execute(query)).one_or_none()
    finally:
        await engine.dispose()
    if row is None:
        raise SystemExit("No directly admitted stream action found for this ID.")
    async with httpx.AsyncClient(
        base_url="http://stream-receiver:8000",
        headers={"X-Chaos-Token": os.environ["STREAM_RECEIVER_TOKEN"]},
        trust_env=False,
        timeout=60,
    ) as client:
        effect = await inspect_effect(client, row.upstream_key, row.amount, row.currency)
    return {
        "action_id": str(action_id),
        "status": row.status or "executing",
        "amount": row.amount,
        "currency": row.currency,
        "journal": effect,
        "read_only": True,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action_id", type=UUID)
    report = asyncio.run(compare(parser.parse_args().action_id))
    print(json.dumps(report))
    if report["journal"] != "matched" or report["status"] != "succeeded":
        raise SystemExit(1)
