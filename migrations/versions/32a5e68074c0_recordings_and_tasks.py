"""recordings and tasks"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "32a5e68074c0"
down_revision = None


def upgrade():
    op.create_table(
        "recordings",
        sa.Column("id", sa.BINARY(16), nullable=False),
        sa.Column("original_filename", sa.Text(), nullable=False),
        sa.Column("storage_key", sa.String(length=36), nullable=False),
        sa.Column("size_bytes", mysql.INTEGER(unsigned=True), nullable=False),
        sa.Column("idempotency_key", sa.VARBINARY(length=128), nullable=True),
        sa.Column("content_sha256", sa.BINARY(length=32), nullable=True),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("CURRENT_TIMESTAMP(6)"),
            nullable=False,
        ),
        sa.Column("deleting_at", mysql.DATETIME(fsp=6), nullable=True),
        sa.CheckConstraint(
            "(idempotency_key IS NULL AND content_sha256 IS NULL) OR (idempotency_key IS NOT NULL AND length(idempotency_key) > 0 AND content_sha256 IS NOT NULL)",
            name="ck_recordings_idempotency",
        ),
        sa.CheckConstraint("size_bytes <= 52428800", name="ck_recordings_size"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key", name="uq_recordings_idempotency"),
        sa.UniqueConstraint("storage_key", name="uq_recordings_storage"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_bin",
        mysql_engine="InnoDB",
    )
    op.create_index(
        "ix_recordings_page", "recordings", ["deleting_at", "created_at", "id"], unique=False
    )
    op.create_table(
        "tasks",
        sa.Column("id", sa.BINARY(16), nullable=False),
        sa.Column("recording_id", sa.BINARY(16), nullable=False),
        sa.Column("task_no", mysql.INTEGER(unsigned=True), nullable=False),
        sa.Column("source_task_id", sa.BINARY(16), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column(
            "active_slot",
            mysql.TINYINT(unsigned=True),
            sa.Computed(
                "IF(status IN ('pending','transcribing','summarizing'), 1, NULL)", persisted=False
            ),
            nullable=True,
        ),
        sa.Column(
            "next_run_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("CURRENT_TIMESTAMP(6)"),
            nullable=True,
        ),
        sa.Column("retry_count", mysql.TINYINT(unsigned=True), server_default="0", nullable=False),
        sa.Column("run_no", mysql.INTEGER(unsigned=True), server_default="0", nullable=False),
        sa.Column("claim_token", sa.BINARY(16), nullable=True),
        sa.Column("transcript", mysql.MEDIUMTEXT(), nullable=True),
        sa.Column("result", mysql.JSON(none_as_null=True), nullable=True),
        sa.Column("error_stage", sa.String(length=16), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.String(length=512), nullable=True),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("CURRENT_TIMESTAMP(6)"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("CURRENT_TIMESTAMP(6)"),
            nullable=False,
        ),
        sa.Column("started_at", mysql.DATETIME(fsp=6), nullable=True),
        sa.Column("finished_at", mysql.DATETIME(fsp=6), nullable=True),
        sa.CheckConstraint(
            "(run_no > 0) = (started_at IS NOT NULL) AND (status NOT IN ('transcribing','summarizing','done') OR run_no > 0) AND (status IN ('failed','done')) = (finished_at IS NOT NULL)",
            name="ck_tasks_times",
        ),
        sa.CheckConstraint(
            "(status <> 'failed' AND error_stage IS NULL AND error_code IS NULL AND error_message IS NULL) OR (status IN ('pending','failed') AND error_stage IS NOT NULL AND error_stage IN ('pending','transcribing','summarizing') AND error_code IS NOT NULL AND error_message IS NOT NULL)",
            name="ck_tasks_error",
        ),
        sa.CheckConstraint(
            "(status = 'pending') = (next_run_at IS NOT NULL) AND (status IN ('transcribing','summarizing')) = (claim_token IS NOT NULL)",
            name="ck_tasks_dispatch",
        ),
        sa.CheckConstraint(
            "(transcript IS NULL OR length(transcript) > 0) AND (status <> 'transcribing' OR transcript IS NULL) AND (status NOT IN ('summarizing','done') OR transcript IS NOT NULL) AND ((status = 'done' AND result IS NOT NULL AND JSON_TYPE(result) = 'OBJECT') OR (status <> 'done' AND result IS NULL))",
            name="ck_tasks_payload",
        ),
        sa.CheckConstraint(
            "status IN ('pending','transcribing','summarizing','done','failed')",
            name="ck_tasks_status",
        ),
        sa.CheckConstraint(
            "(task_no = 1 AND source_task_id IS NULL) OR (task_no > 1 AND source_task_id IS NOT NULL AND source_task_id <> id)",
            name="ck_tasks_origin",
        ),
        sa.CheckConstraint("retry_count <= 3", name="ck_tasks_retry"),
        sa.ForeignKeyConstraint(
            ["recording_id"], ["recordings.id"], name="fk_tasks_recording", ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("recording_id", "active_slot", name="uq_tasks_active"),
        sa.UniqueConstraint("recording_id", "task_no", name="uq_tasks_recording_no"),
        sa.UniqueConstraint("source_task_id", name="uq_tasks_source"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_bin",
        mysql_engine="InnoDB",
    )
    op.create_index("ix_tasks_ready", "tasks", ["status", "next_run_at", "id"], unique=False)


def downgrade():
    op.drop_table("tasks")
    op.drop_table("recordings")
