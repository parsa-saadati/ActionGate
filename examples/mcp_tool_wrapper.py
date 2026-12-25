"""Run with stdio. Target and credentials are owned by the operator."""

import os
from typing import Any
from uuid import UUID

import httpx
from mcp.server.fastmcp import FastMCP

from python_sdk_client import configured

mcp = FastMCP("ActionGate")


def client():
    return httpx.Client(base_url=os.environ["AG_URL"], timeout=10, trust_env=False)


@mcp.tool()
def refund(amount: int, request_id: UUID) -> dict[str, Any]:
    """Submit one USD refund. Always reuse the same request_id for the same intent."""
    if amount <= 0:
        raise ValueError("Amount must be positive")
    with client() as http:
        api = configured(http)
        receipt = api.execute(
            os.environ["AG_TARGET"], {"amount": amount, "currency": "USD"}, key=str(request_id)
        )
        return api.follow(receipt, polls=1)


@mcp.tool()
def action_status(action_id: UUID) -> dict[str, Any]:
    """Get the current state without submitting another request."""
    with client() as http:
        return configured(http).get(str(action_id))


if __name__ == "__main__":
    mcp.run(transport="stdio")
