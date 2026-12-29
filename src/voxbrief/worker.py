import asyncio
import logging
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import undefer

from .ai import DeepSeek, ProcessingError, transcribe
from .db import NOW, Recording, Task
from .storage import Storage

log = logging.getLogger(__name__)
BACKOFF = (2, 4, 8)


@dataclass(frozen=True)
class Job:
    id: UUID
    recording_id: UUID
    token: UUID
    run_no: int
    retry_count: int
    key: str
    transcript: str | None


async def claim(sessions) -> Job | None:
    """只在领取时持有行锁，耗时处理开始前释放连接。"""
    async with sessions.begin() as db:
        task = await db.scalar(
            select(Task)
            .options(undefer(Task.transcript))
            .where(Task.status == "pending", Task.next_run_at <= NOW)
            .order_by(Task.next_run_at, Task.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if task is None:
            return None
        key = await db.scalar(
            select(Recording.storage_key).where(Recording.id == task.recording_id)
        )
        task.status = "summarizing" if task.transcript else "transcribing"
        task.claim_token = uuid4()
        task.run_no += 1
        if task.started_at is None:
            task.started_at = NOW
        task.next_run_at = None
        task.error_stage = task.error_code = task.error_message = None
        job = Job(
            task.id,
            task.recording_id,
            task.claim_token,
            task.run_no,
            task.retry_count,
            key,
            task.transcript,
        )

    log.info(
        "recording=%s task=%s run=%d status=%s", job.recording_id, job.id, job.run_no, task.status
    )
    return job


async def transition(sessions, job: Job, stage: str, status: str, **values) -> bool:
    # 删除或重启后，旧协程的结果没有写入权。
    stmt = (
        update(Task)
        .where(
            Task.id == job.id,
            Task.status == stage,
            Task.run_no == job.run_no,
            Task.claim_token == job.token,
        )
        .values(status=status, **values)
    )
    async with sessions.begin() as db:
        changed = (await db.execute(stmt)).rowcount == 1
    if changed:
        log.info(
            "task=%s run=%d %s -> %s error=%s",
            job.id,
            job.run_no,
            stage,
            status,
            values.get("error_code"),
        )
    else:
        log.info("task=%s run=%d 丢弃过期结果", job.id, job.run_no)
    return changed


async def process(sessions, storage: Storage, model: DeepSeek, job: Job):
    transcript = job.transcript
    stage = "summarizing" if transcript else "transcribing"
    try:
        if not transcript:
            transcript = await transcribe(storage.recordings / job.key)
            if not await transition(sessions, job, stage, "summarizing", transcript=transcript):
                return
            stage = "summarizing"

        summary = await model.summarize(transcript)
    except SQLAlchemyError:
        raise
    except Exception as exc:
        if isinstance(exc, ProcessingError):
            error = exc
        else:
            log.error("task=%s %s unexpected=%s", job.id, stage, type(exc).__name__)
            error = ProcessingError("PROCESSING_FAILED", "处理任务时出现异常")
        failure = dict(
            claim_token=None, error_stage=stage, error_code=error.code, error_message=error.message
        )
        # 两个阶段共用重试次数，退避期间释放协程去领取其他任务。
        if job.retry_count < len(BACKOFF):
            delay = BACKOFF[job.retry_count]
            await transition(
                sessions,
                job,
                stage,
                "pending",
                retry_count=job.retry_count + 1,
                next_run_at=func.timestampadd(text("SECOND"), delay, NOW),
                **failure,
            )
        else:
            await transition(sessions, job, stage, "failed", finished_at=NOW, **failure)
        return
    await transition(
        sessions, job, stage, "done", result=summary.model_dump(), claim_token=None, finished_at=NOW
    )


async def consume(sessions, storage, model, interval: float):
    while True:
        try:
            job = await claim(sessions)
            if job is None:
                await asyncio.sleep(interval)
            else:
                await process(sessions, storage, model, job)
        except SQLAlchemyError as exc:
            log.error("数据库操作失败 %s", type(exc).__name__)
            await asyncio.sleep(2)
