"""Shared pytest fixtures for async SQLite-backed FastAPI and multi-agent tests."""

from collections.abc import AsyncGenerator
from pathlib import Path
import sys

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.database import Base, create_engine_and_sessionmaker, get_db
from app.main import app
from scripts.seed_db import seed_customers, seed_items


@pytest_asyncio.fixture
async def db_session_factory(tmp_path: Path):
    """Create a fresh SQLite async database seeded from the Excel master files."""
    db_file = tmp_path / "test_orders.db"
    engine, session_factory = create_engine_and_sessionmaker(
        f"sqlite+aiosqlite:///{db_file}"
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    data_dir = PROJECT_ROOT / "data"
    async with session_factory() as session:
        async with session.begin():
            await seed_customers(session, data_dir / "Dummy_Customer_Data.xlsx")
            await seed_items(session, data_dir / "Dummy_Items_Data.xlsx")

    yield session_factory

    await engine.dispose()


@pytest_asyncio.fixture
async def api_client(db_session_factory) -> AsyncGenerator[AsyncClient, None]:
    """Return an AsyncClient bound to the FastAPI app with overridden get_db."""

    async def _override_get_db():
        async with db_session_factory() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = _override_get_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client
    app.dependency_overrides.clear()
