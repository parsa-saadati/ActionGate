"""Exercise the actual Python client and an MCP stdio session on a local gateway."""

import asyncio
import os
import sys
from pathlib import Path
from uuid import uuid4

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from python_sdk_client import configured


async def exercise():
    with httpx.Client(base_url=os.environ["AG_URL"], timeout=10, trust_env=False) as client:
        sdk = configured(client)
        key = str(uuid4())
        target = os.environ["AG_TARGET"]
        body = {"amount": 80, "currency": "USD"}
        action = sdk.follow(sdk.execute(target, body, key=key))
        assert action["status"] == "succeeded"
        assert sdk.execute(target, body, key=key) == action
        print("Python SDK submission, polling and saved response passed")
    server = StdioServerParameters(
        command=sys.executable,
        args=[str(Path(__file__).with_name("mcp_tool_wrapper.py"))],
        env={k: os.environ[k] for k in ("AG_URL", "AG_TARGET", "AG_AGENT_ID", "AG_SECRET")},
    )
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        tools = await session.list_tools()
        assert {t.name for t in tools.tools} == {"refund", "action_status"}
        result = await session.call_tool("refund", {"amount": 75, "request_id": str(uuid4())})
        assert not result.isError and result.structuredContent
        uid = result.structuredContent["action_id"]
        for _ in range(10):
            response = await session.call_tool("action_status", {"action_id": uid})
            assert not response.isError
            if response.structuredContent["status"] == "succeeded":
                break
            await asyncio.sleep(0.2)
        assert response.structuredContent["response_body"] == {"refunded": 75}
        print("MCP stdio refund and action_status passed")


if __name__ == "__main__":
    asyncio.run(exercise())
