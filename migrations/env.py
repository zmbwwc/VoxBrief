import asyncio
import os

from alembic import context
from dotenv import load_dotenv

from voxbrief.db import UUID16, Base, make_engine


def render_item(kind, obj, autogen_context):
    if kind == "type" and isinstance(obj, UUID16):
        return "sa.BINARY(16)"
    return False


def migrate(connection):
    context.configure(connection=connection, target_metadata=Base.metadata, render_item=render_item)
    with context.begin_transaction():
        context.run_migrations()


async def run():
    load_dotenv()
    engine = make_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


asyncio.run(run())
