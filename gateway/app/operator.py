"""Issue a local operator cookie from a trusted host shell, never via public HTTP."""

import asyncio
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.sandbox import credential
from app.db import make_engine
from app.models import Session
from app.seed import ENVIRONMENT


async def main():
    engine = make_engine()
    token = secrets.token_urlsafe(32)
    try:
        async with async_sessionmaker(engine).begin() as db:
            db.add(
                Session(
                    environment_id=ENVIRONMENT,
                    identity_ref="local-operator",
                    role="operator",
                    credential_ref=credential(token),
                    expires_at=datetime.now(UTC) + timedelta(hours=2),
                )
            )
        print(token)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
