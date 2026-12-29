import logging
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import undefer

from .db import Recording, Task
from .errors import ApiError
from .schemas import Accepted, TaskError, TaskInfo

log = logging.getLogger(__name__)


# 查询指定任务的进度和错误信息，排队时给出下一处理阶段。
async def get_task(sessions, task_id: UUID) -> TaskInfo:
    async with sessions() as db:
        row = (
            await db.execute(select(Task, Task.transcript.is_not(None)).where(Task.id == task_id))
        ).one_or_none()
        if row is None:
            raise ApiError(404, "TASK_NOT_FOUND", "任务不存在")
        task, has_text = row
        next_stage = None
        if task.status == "pending":
            next_stage = "summarizing" if has_text else "transcribing"
        error = None
        if task.error_code:
            error = TaskError(
                stage=task.error_stage, code=task.error_code, message=task.error_message
            )
        return TaskInfo(
            task_id=task.id,
            recording_id=task.recording_id,
            task_no=task.task_no,
            source_task_id=task.source_task_id,
            status=task.status,
            retry_count=task.retry_count,
            run_no=task.run_no,
            next_stage=next_stage,
            next_run_at=task.next_run_at,
            task_error=error,
            created_at=task.created_at,
            updated_at=task.updated_at,
            started_at=task.started_at,
            finished_at=task.finished_at,
        )


# 为失败任务创建重试任务，重复请求返回同一个后继任务。
async def retry(sessions, task_id: UUID, request_id: str) -> tuple[Accepted, bool]:
    async with sessions.begin() as db:
        # 重试和删除都先锁录音，再读取任务，避免两个请求同时创建后继。
        recording_id = await db.scalar(select(Task.recording_id).where(Task.id == task_id))
        recording = (
            await db.get(Recording, recording_id, with_for_update=True) if recording_id else None
        )
        if recording is None or recording.deleting_at is not None:
            raise ApiError(404, "TASK_NOT_FOUND", "任务不存在")

        successor = await db.scalar(select(Task).where(Task.source_task_id == task_id))
        if successor:
            return Accepted(
                recording_id=recording_id, task_id=successor.id, status=successor.status
            ), False

        latest = await db.scalar(
            select(Task)
            .options(undefer(Task.transcript))
            .where(Task.recording_id == recording_id)
            .order_by(Task.task_no.desc())
            .limit(1)
        )
        if latest.id != task_id or latest.status != "failed":
            raise ApiError(409, "TASK_NOT_RETRYABLE", "只能重试最新的失败任务")

        new_id = uuid4()
        db.add(
            Task(
                id=new_id,
                recording_id=recording_id,
                source_task_id=task_id,
                task_no=latest.task_no + 1,
                transcript=latest.transcript,
            )
        )
    log.info(
        "request=%s recording=%s source=%s task=%s status=pending",
        request_id,
        recording_id,
        task_id,
        new_id,
    )
    return Accepted(recording_id=recording_id, task_id=new_id, status="pending"), True
