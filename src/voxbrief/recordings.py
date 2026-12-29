import asyncio
import logging
from typing import BinaryIO
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import undefer

from .db import NOW, Recording, Task
from .errors import ApiError
from .schemas import Accepted, LatestTask, RecordingDetail, RecordingItem, RecordingPage
from .storage import Storage

log = logging.getLogger(__name__)


# 核对同一幂等键下的文件内容，一致时返回原录音和首个任务。
async def existing_upload(sessions, key: bytes, digest: bytes) -> Accepted:
    async with sessions() as db:
        # 删除中的录音可能已经没有任务，仍应保留对幂等键的占用。
        query = (
            select(Recording, Task)
            .outerjoin(Task, (Task.recording_id == Recording.id) & (Task.task_no == 1))
            .where(Recording.idempotency_key == key)
        )
        row = (await db.execute(query)).one_or_none()
        if row is None:
            raise ApiError(503, "SERVICE_UNAVAILABLE", "录音状态已改变，请重新上传")
        recording, first = row
        if recording.deleting_at is not None:
            raise ApiError(409, "RECORDING_DELETING", "该录音正在清理")
        if recording.content_sha256 != digest:
            raise ApiError(409, "IDEMPOTENCY_CONFLICT", "同一幂等键对应的文件内容不一致")
        return Accepted(recording_id=recording.id, task_id=first.id, status=first.status)


# 保存录音文件，在同一事务中创建录音记录和首个处理任务。
async def upload(
    sessions, storage: Storage, stream: BinaryIO, name: str, request_id: str, key: bytes | None
) -> tuple[Accepted, bool]:
    saved = await asyncio.to_thread(storage.save, stream, name, key is not None)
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
                    idempotency_key=key,
                    content_sha256=saved.digest,
                )
            )
            await db.flush()
            db.add(Task(id=task_id, recording_id=recording_id, task_no=1))
            await db.flush()
            flushed = True
    except Exception as exc:
        # 提交确认丢失时文件可能已被引用，不能贸然清理。
        if not flushed:
            await asyncio.to_thread(storage.remove, saved.key)
        if isinstance(exc, IntegrityError) and key is not None and exc.orig.args[0] == 1062:
            hit = await existing_upload(sessions, key, saved.digest)
            log.info(
                "request=%s recording=%s task=%s 幂等命中",
                request_id,
                hit.recording_id,
                hit.task_id,
            )
            return hit, False
        raise
    log.info("request=%s recording=%s task=%s status=pending", request_id, recording_id, task_id)
    return Accepted(recording_id=recording_id, task_id=task_id, status="pending"), True


def latest_query():
    # 用同一条关联查询匹配最大任务序号，避免按录音逐条查库。
    latest_no = (
        select(func.max(Task.task_no))
        .where(Task.recording_id == Recording.id)
        .correlate(Recording)
        .scalar_subquery()
    )
    return (
        select(Recording, Task)
        .join(Task, Task.recording_id == Recording.id)
        .where(Recording.deleting_at.is_(None), Task.task_no == latest_no)
    )


def item(recording: Recording, task: Task) -> RecordingItem:
    return RecordingItem(
        recording_id=recording.id,
        original_filename=recording.original_filename,
        size_bytes=recording.size_bytes,
        created_at=recording.created_at,
        latest_task=LatestTask(task_id=task.id, task_no=task.task_no, status=task.status),
    )


# 按创建时间倒序分页查询录音，附带每条录音的最新任务状态。
async def list_recordings(sessions, page: int, page_size: int) -> RecordingPage:
    async with sessions() as db:
        await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        total = await db.scalar(
            select(func.count(Recording.id)).where(Recording.deleting_at.is_(None))
        )
        offset = (page - 1) * page_size
        items = []
        if offset < total:
            query = (
                latest_query()
                .order_by(Recording.created_at.desc(), Recording.id.desc())
                .limit(page_size)
                .offset(offset)
            )
            items = [item(rec, task) for rec, task in await db.execute(query)]
        return RecordingPage(page=page, page_size=page_size, total=total, items=items)


# 查询录音详情，返回最新任务已生成的转写文本和摘要。
async def detail(sessions, recording_id: UUID) -> RecordingDetail:
    async with sessions() as db:
        query = (
            latest_query()
            .where(Recording.id == recording_id)
            .options(undefer(Task.transcript), undefer(Task.result))
        )
        row = (await db.execute(query)).one_or_none()
        if row is None:
            raise ApiError(404, "RECORDING_NOT_FOUND", "录音不存在")
        rec, task = row
        return RecordingDetail(
            **item(rec, task).model_dump(), transcript=task.transcript, result=task.result
        )


# 移除音频文件，再清除已标记删除的录音记录。
async def finish_delete(sessions, storage: Storage, recording_id: UUID, key: str):
    try:
        await asyncio.to_thread(storage.remove, key)
        async with sessions.begin() as db:
            await db.execute(
                delete(Recording).where(
                    Recording.id == recording_id, Recording.deleting_at.is_not(None)
                )
            )
    except (OSError, SQLAlchemyError) as exc:
        log.warning("recording=%s 清理未完成 %s", recording_id, type(exc).__name__)
        raise ApiError(503, "CLEANUP_PENDING", "录音已隐藏，请稍后再次删除") from exc
    log.info("recording=%s 清理完成", recording_id)


# 删除录音及其全部任务和音频文件。
async def remove(sessions, storage: Storage, recording_id: UUID, request_id: str):
    # 先撤销可见性和写入权。文件暂时被占用时，保留记录供下次清理。
    async with sessions.begin() as db:
        rec = await db.get(Recording, recording_id, with_for_update=True)
        if rec is None:
            raise ApiError(404, "RECORDING_NOT_FOUND", "录音不存在")
        key = rec.storage_key
        if rec.deleting_at is None:
            rec.deleting_at = NOW
            await db.execute(delete(Task).where(Task.recording_id == recording_id))
    log.info("request=%s recording=%s 开始清理", request_id, recording_id)
    await finish_delete(sessions, storage, recording_id, key)


# 服务启动时继续清理已标记删除的录音。
async def resume_deletions(sessions, storage: Storage):
    async with sessions() as db:
        pending = (
            await db.execute(
                select(Recording.id, Recording.storage_key).where(
                    Recording.deleting_at.is_not(None)
                )
            )
        ).all()
    for recording_id, key in pending:
        try:
            await finish_delete(sessions, storage, recording_id, key)
        except ApiError:
            # 保留删除标记，单个文件错误不影响其他录音启动。
            continue
