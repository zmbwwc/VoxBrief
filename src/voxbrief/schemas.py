from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import UUID4, BaseModel, BeforeValidator, PlainSerializer

from .ai import Summary


def standard_uuid(value):
    if isinstance(value, str) and str(UUID(value)) != value.lower():
        raise ValueError("请使用带连字符的 UUID")
    return value


PathID = Annotated[UUID4, BeforeValidator(standard_uuid)]
Timestamp = Annotated[
    datetime, PlainSerializer(lambda dt: dt.isoformat(timespec="microseconds") + "Z", str)
]
Status = Literal["pending", "transcribing", "summarizing", "done", "failed"]


class Accepted(BaseModel):
    recording_id: UUID
    task_id: UUID
    status: Status


class TaskError(BaseModel):
    stage: str
    code: str
    message: str


class TaskInfo(Accepted):
    task_no: int
    source_task_id: UUID | None
    run_no: int
    retry_count: int
    next_stage: Literal["transcribing", "summarizing"] | None
    next_run_at: Timestamp | None
    task_error: TaskError | None
    created_at: Timestamp
    updated_at: Timestamp
    started_at: Timestamp | None
    finished_at: Timestamp | None


class LatestTask(BaseModel):
    task_id: UUID
    task_no: int
    status: Status


class RecordingItem(BaseModel):
    recording_id: UUID
    original_filename: str
    size_bytes: int
    created_at: Timestamp
    latest_task: LatestTask


class RecordingDetail(RecordingItem):
    transcript: str | None
    result: Summary | None


class RecordingPage(BaseModel):
    page: int
    page_size: int
    total: int
    items: list[RecordingItem]
