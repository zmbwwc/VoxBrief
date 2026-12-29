import asyncio
import logging
from typing import BinaryIO
from uuid import uuid4

from .db import Recording, Task
from .schemas import Accepted
from .storage import Storage

log = logging.getLogger(__name__)


async def upload(sessions, storage: Storage, stream: BinaryIO, name: str, request_id: str):
    saved = await asyncio.to_thread(storage.save, stream, name)
    recording_id, task_id = uuid4(), uuid4()
    flushed = False
    try:
        async with sessions.begin() as db:
            db.add(
                Recording(
                    id=recording_id,
                    original_filename=saved.name,
                    storage_key=saved.key,
                    size_bytes=saved.size,
                )
            )
            await db.flush()
            db.add(Task(id=task_id, recording_id=recording_id, task_no=1))
            await db.flush()
            flushed = True
    except Exception:
        # 提交确认丢失时文件可能已被引用，不能贸然清理。
        if not flushed:
            await asyncio.to_thread(storage.remove, saved.key)
        raise
    log.info("request=%s recording=%s task=%s status=pending", request_id, recording_id, task_id)
    return Accepted(recording_id=recording_id, task_id=task_id, status="pending")
