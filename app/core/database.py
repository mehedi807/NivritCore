from typing import Any

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import DatabaseSettings

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def connect_args(settings: DatabaseSettings) -> dict[str, Any]:
    url = make_url(settings.database_url.get_secret_value())
    if url.query.get("ssl") == "require":
        return {"ssl": "require"}
    host = (url.host or "").lower()
    if host and host not in LOCAL_HOSTS:
        return {"ssl": "require"}
    return {}


def make_engine(settings: DatabaseSettings) -> AsyncEngine:
    return create_async_engine(
        settings.database_url.get_secret_value(),
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args=connect_args(settings),
    )
