"""Migrations use the application DSN or an explicitly supplied test connection."""

import asyncio

from alembic import context
from sqlalchemy.engine import Connection

from app.db import database_url, make_engine
from app.models import Base


def migrate(connection: Connection | None = None) -> None:
    context.configure(
        connection=connection,
        url=database_url() if connection is None else None,
        target_metadata=Base.metadata,
        compare_server_default=True,
        literal_binds=context.is_offline_mode(),
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_online() -> None:
    engine = make_engine()
    try:
        async with engine.connect() as conn:
            await conn.run_sync(migrate)
    finally:
        await engine.dispose()


if context.is_offline_mode() or "connection" in context.config.attributes:
    migrate(context.config.attributes.get("connection"))
else:
    asyncio.run(run_online())
