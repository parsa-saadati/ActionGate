from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from app.db import database_url
from app.seed import seed


def migrate(conn: Connection, operation, *args):
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.attributes["connection"] = conn
    operation(config, *args)


@pytest.fixture
async def engine():
    # A generated search_path with no public fallback keeps even downgrade tests isolated.
    schema = "ag_test_" + uuid4().hex
    url = database_url()
    admin = create_async_engine(url)
    test_engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema}}, hide_parameters=True
    )
    try:
        async with admin.begin() as conn:
            await conn.execute(CreateSchema(schema))
        try:
            async with test_engine.begin() as conn:
                assert await conn.scalar(text("select current_schema()")) == schema
                await conn.run_sync(migrate, command.upgrade, "head")
                await seed(conn)
            yield test_engine
        finally:
            await test_engine.dispose()
            async with admin.begin() as conn:
                await conn.execute(DropSchema(schema, cascade=True))
    finally:
        await admin.dispose()


@pytest.fixture
def sessions(engine):
    return async_sessionmaker(engine, expire_on_commit=False)
