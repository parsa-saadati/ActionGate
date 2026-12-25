"""Shared PostgreSQL configuration for host tools and Compose services."""

import os
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

ROOT = Path(__file__).resolve().parents[2]


def database_url() -> URL:
    values = {**dotenv_values(ROOT / ".env"), **os.environ}
    if override := values.get("DATABASE_URL"):
        url = make_url(override)
        if url.get_backend_name() != "postgresql":
            raise ValueError("ActionGate requires PostgreSQL")
        return url.set(drivername="postgresql+asyncpg")
    return URL.create(
        "postgresql+asyncpg",
        username=values.get("POSTGRES_USER") or "actiongate",
        password=values.get("POSTGRES_PASSWORD") or "local-actiongate-only",
        host=values.get("POSTGRES_HOST") or "127.0.0.1",
        port=int(values.get("POSTGRES_PORT") or "55432"),
        database=values.get("POSTGRES_DB") or "actiongate",
    )


def make_engine() -> AsyncEngine:
    return create_async_engine(
        database_url(), pool_pre_ping=True, hide_parameters=True, isolation_level="READ COMMITTED"
    )
