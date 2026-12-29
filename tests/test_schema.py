from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

from voxbrief.db import Recording, Task, make_engine


def test_database_password_is_not_parsed_as_url(monkeypatch):
    password = "p@ss%2F:/?#"
    monkeypatch.setenv("DB_PASSWORD", password)
    url = make_engine("mysql+asyncmy://voxbrief@db:3306/voxbrief").url
    assert url.host == "db" and url.password == password
    explicit = make_engine("mysql+asyncmy://user:local%40pw@localhost/test").url
    assert explicit.password == "local@pw"


async def test_active_slot_and_history(sessions):
    async with sessions.begin() as db:
        recording = Recording(original_filename="采访.mp3", storage_key="a.mp3", size_bytes=32)
        db.add(recording)
        await db.flush()
        task = Task(recording_id=recording.id, task_no=1)
        db.add(task)
        await db.flush()
        await db.refresh(task)
        assert task.status == "pending"
        assert task.active_slot == 1

    async with sessions() as db:
        current = await db.get(Task, task.id)
        assert current.recording_id == recording.id
        db.add(Task(recording_id=recording.id, task_no=2, source_task_id=task.id))
        with pytest.raises(IntegrityError, match="uq_tasks_active"):
            await db.flush()


async def test_task_requires_recording_and_valid_size(sessions):
    async with sessions() as db:
        db.add(Recording(original_filename="a.mp3", storage_key="a.mp3", size_bytes=52428801))
        with pytest.raises(OperationalError, match="ck_recordings_size"):
            await db.flush()
    async with sessions() as db:
        db.add(Task(recording_id=uuid4(), task_no=1))
        with pytest.raises(IntegrityError, match="fk_tasks_recording"):
            await db.flush()
