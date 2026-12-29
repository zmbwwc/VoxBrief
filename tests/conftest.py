import os
import subprocess
import sys

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker

from voxbrief.db import Recording, Task, make_engine
from voxbrief.main import create_app
from voxbrief.settings import Settings


@pytest.fixture(scope="session")
def database_url():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("MySQL 集成测试需要 TEST_DATABASE_URL")
    if not (make_url(url).database or "").endswith("_test"):
        pytest.fail("仅允许使用库名以 _test 结尾的独立测试库")
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "DATABASE_URL": url},
        check=True,
    )
    return url


@pytest.fixture
async def sessions(database_url):
    engine = make_engine(database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as db:
            if await db.scalar(select(Recording.id).limit(1)):
                pytest.fail("测试库含有录音，请换用空的独立测试库")
        try:
            yield factory
        finally:
            async with factory.begin() as db:
                await db.execute(delete(Task))
                await db.execute(delete(Recording))
    finally:
        await engine.dispose()


@pytest.fixture
async def client(sessions, database_url, tmp_path):
    cfg = Settings(
        _env_file=None, database_url=database_url, storage_root=tmp_path, deepseek_api_key="offline"
    )
    app = create_app(cfg, start_workers=False)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
