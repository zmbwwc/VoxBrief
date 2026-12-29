import os
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    Computed,
    ForeignKey,
    Index,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.mysql import (
    BINARY,
    DATETIME,
    INTEGER,
    JSON,
    MEDIUMTEXT,
    TINYINT,
    VARBINARY,
)
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


def make_engine(url: str) -> AsyncEngine:
    # Compose 单独传入原始密码，避免 @、% 等字符被当作 URL 语法解析。
    database = make_url(url)
    password = os.getenv("DB_PASSWORD")
    if database.password is None and password is not None:
        database = database.set(password=password)
    return create_async_engine(
        database,
        isolation_level="READ COMMITTED",
        pool_pre_ping=True,
        connect_args={"init_command": "SET time_zone = '+00:00'"},
    )


class UUID16(TypeDecorator):
    """API 使用 UUID，MySQL 使用固定 16 字节。"""

    impl = BINARY(16)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return value.bytes if value is not None else None

    def process_result_value(self, value, dialect):
        return UUID(bytes=value) if value is not None else None


class Base(DeclarativeBase):
    metadata = MetaData()
    type_annotation_map = {UUID: UUID16, datetime: DATETIME(fsp=6)}


TABLE_OPTIONS = {
    "mysql_engine": "InnoDB",
    "mysql_charset": "utf8mb4",
    "mysql_collate": "utf8mb4_0900_bin",
}
NOW = text("CURRENT_TIMESTAMP(6)")


class Recording(Base):
    __tablename__ = "recordings"
    __table_args__ = (
        UniqueConstraint("storage_key", name="uq_recordings_storage"),
        UniqueConstraint("idempotency_key", name="uq_recordings_idempotency"),
        CheckConstraint("size_bytes <= 52428800", name="ck_recordings_size"),
        CheckConstraint(
            "(idempotency_key IS NULL AND content_sha256 IS NULL) OR "
            "(idempotency_key IS NOT NULL AND length(idempotency_key) > 0 "
            "AND content_sha256 IS NOT NULL)",
            name="ck_recordings_idempotency",
        ),
        Index("ix_recordings_page", "deleting_at", "created_at", "id"),
        TABLE_OPTIONS,
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    original_filename: Mapped[str] = mapped_column(Text)
    storage_key: Mapped[str] = mapped_column(String(36))
    size_bytes: Mapped[int] = mapped_column(INTEGER(unsigned=True))
    idempotency_key: Mapped[bytes | None] = mapped_column(VARBINARY(128))
    content_sha256: Mapped[bytes | None] = mapped_column(BINARY(32))
    created_at: Mapped[datetime] = mapped_column(server_default=NOW)
    deleting_at: Mapped[datetime | None]


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        UniqueConstraint("recording_id", "task_no", name="uq_tasks_recording_no"),
        UniqueConstraint("source_task_id", name="uq_tasks_source"),
        UniqueConstraint("recording_id", "active_slot", name="uq_tasks_active"),
        Index("ix_tasks_ready", "status", "next_run_at", "id"),
        CheckConstraint(
            "(task_no = 1 AND source_task_id IS NULL) OR "
            "(task_no > 1 AND source_task_id IS NOT NULL AND source_task_id <> id)",
            name="ck_tasks_origin",
        ),
        CheckConstraint(
            "status IN ('pending','transcribing','summarizing','done','failed')",
            name="ck_tasks_status",
        ),
        CheckConstraint("retry_count <= 3", name="ck_tasks_retry"),
        CheckConstraint(
            "(status = 'pending') = (next_run_at IS NOT NULL) AND "
            "(status IN ('transcribing','summarizing')) = (claim_token IS NOT NULL)",
            name="ck_tasks_dispatch",
        ),
        CheckConstraint(
            "(transcript IS NULL OR length(transcript) > 0) AND "
            "(status <> 'transcribing' OR transcript IS NULL) AND "
            "(status NOT IN ('summarizing','done') OR transcript IS NOT NULL) AND "
            "((status = 'done' AND result IS NOT NULL AND JSON_TYPE(result) = 'OBJECT') OR "
            "(status <> 'done' AND result IS NULL))",
            name="ck_tasks_payload",
        ),
        CheckConstraint(
            "(status <> 'failed' AND error_stage IS NULL AND error_code IS NULL "
            "AND error_message IS NULL) OR "
            "(status IN ('pending','failed') AND error_stage IS NOT NULL AND "
            "error_stage IN ('pending','transcribing','summarizing') "
            "AND error_code IS NOT NULL AND error_message IS NOT NULL)",
            name="ck_tasks_error",
        ),
        CheckConstraint(
            "(run_no > 0) = (started_at IS NOT NULL) AND "
            "(status NOT IN ('transcribing','summarizing','done') OR run_no > 0) AND "
            "(status IN ('failed','done')) = (finished_at IS NOT NULL)",
            name="ck_tasks_times",
        ),
        TABLE_OPTIONS,
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    recording_id: Mapped[UUID] = mapped_column(
        ForeignKey("recordings.id", name="fk_tasks_recording", ondelete="RESTRICT")
    )
    task_no: Mapped[int] = mapped_column(INTEGER(unsigned=True))
    source_task_id: Mapped[UUID | None]
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    # 非终态占用唯一槽位，历史终态为 NULL，可以同时保留多条。
    active_slot: Mapped[int | None] = mapped_column(
        TINYINT(unsigned=True),
        Computed(
            "IF(status IN ('pending','transcribing','summarizing'), 1, NULL)", persisted=False
        ),
    )
    next_run_at: Mapped[datetime | None] = mapped_column(server_default=NOW)
    retry_count: Mapped[int] = mapped_column(TINYINT(unsigned=True), server_default="0")
    run_no: Mapped[int] = mapped_column(INTEGER(unsigned=True), server_default="0")
    claim_token: Mapped[UUID | None]
    transcript: Mapped[str | None] = mapped_column(MEDIUMTEXT, deferred=True)
    result: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), deferred=True)
    error_stage: Mapped[str | None] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(server_default=NOW)
    updated_at: Mapped[datetime] = mapped_column(server_default=NOW, onupdate=NOW)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
