from uuid import UUID

from sqlalchemy import select

from .db import Task
from .errors import ApiError
from .schemas import TaskError, TaskInfo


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
