import asyncio
import logging
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeout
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


# 将中断的任务重新排队，保留已有转写和重试次数。
async def recover(sessions, token: UUID | None = None):
    """完整恢复只在单实例启动前进行，运行时只恢复本协程持有的任务。"""
    conditions = [Task.status.in_(("transcribing", "summarizing"))]
    if token is not None:
        conditions.append(Task.claim_token == token)
    async with sessions.begin() as db:
        ids = (await db.scalars(select(Task.id).where(*conditions).with_for_update())).all()
        if ids:
            await db.execute(
                update(Task)
                .where(Task.id.in_(ids))
                .values(status="pending", claim_token=None, next_run_at=NOW)
            )
    for task_id in ids:
        log.info("task=%s 中断恢复 status=pending", task_id)


# 领取一条到期任务，根据是否已有转写文本确定起始阶段。
async def claim(sessions, token: UUID | None = None) -> Job | None:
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
        task.claim_token = token or uuid4()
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


# 仅当本轮仍持有执行权时，才更新任务状态和处理结果。
async def transition(sessions, job: Job, stage: str, status: str, **values) -> bool:
    # 删除或重启后，旧协程的结果没有写入权。
    owner = (Task.id == job.id, Task.run_no == job.run_no, Task.claim_token == job.token)
    stmt = update(Task).where(*owner, Task.status == stage).values(status=status, **values)
    retrying = False
    while True:
        try:
            async with sessions.begin() as db:
                changed = (await db.execute(stmt)).rowcount == 1
                # 转写可能已提交但确认丢失，只有本轮仍持有任务才能继续摘要。
                if retrying and not changed and status == "summarizing":
                    current = select(Task.id).where(*owner, Task.status == status)
                    changed = await db.scalar(current) is not None
            break
        except (OperationalError, InterfaceError, PoolTimeout) as exc:
            # 保留本轮结果，只重试写库，不重复转写或调用模型。
            log.warning("task=%s 写回暂时失败，稍后重试 %s", job.id, type(exc).__name__)
            retrying = True
            await asyncio.sleep(2)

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


# 执行一轮录音处理，复用已有转写，失败时按剩余次数决定是否重试。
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


# 循环领取并处理到期任务，空闲时等待下一次轮询。
async def consume(sessions, storage, model, interval: float):
    while True:
        token = uuid4()
        try:
            job = await claim(sessions, token)
            if job is None:
                await asyncio.sleep(interval)
            else:
                await process(sessions, storage, model, job)
        except Exception as exc:
            log.error("任务调度中断 %s", type(exc).__name__)
            # 领取时丢失提交确认或出现意外异常，按本轮标识查回未结束的任务。
            while True:
                await asyncio.sleep(2)
                try:
                    await recover(sessions, token)
                    break
                except SQLAlchemyError as error:
                    log.warning("等待数据库恢复 %s", type(error).__name__)
