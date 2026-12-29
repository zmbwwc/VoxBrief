import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
from sqlalchemy import update
from sqlalchemy.exc import OperationalError

from voxbrief import recordings, worker
from voxbrief.ai import DeepSeek, ProcessingError, Summary
from voxbrief.db import NOW, Task
from voxbrief.main import create_app
from voxbrief.settings import Settings
from voxbrief.storage import Storage


async def upload(client):
    response = await client.post("/v1/recordings", files={"file": ("demo.wav", b"test")})
    assert response.status_code == 202
    return response.json()


async def test_complete_flow(client, sessions, tmp_path, monkeypatch):
    ids = await upload(client)
    task = "/v1/tasks/" + ids["task_id"]
    detail = "/v1/recordings/" + ids["recording_id"]
    job = await worker.claim(sessions)
    assert job.run_no == 1
    assert (await client.get(task)).json()["status"] == "transcribing"
    assert await worker.claim(sessions) is None

    async def summarize(text):
        info = (await client.get(detail)).json()
        assert info["latest_task"]["status"] == "summarizing"
        assert info["transcript"] == text
        return Summary(summary="周五联调", key_points=["联调"], todos=[])

    model = AsyncMock()
    model.summarize = summarize
    monkeypatch.setattr(worker, "transcribe", AsyncMock(return_value="测试原文"))
    await worker.process(sessions, Storage(tmp_path), model, job)
    info = (await client.get(task)).json()
    assert info["status"] == "done" and info["finished_at"]
    data = (await client.get(detail)).json()
    assert data["result"]["todos"] == [] and data["transcript"] == "测试原文"


async def test_write_retry_keeps_processing_results(client, sessions, tmp_path, monkeypatch):
    ids = await upload(client)
    job = await worker.claim(sessions)
    asr = AsyncMock(return_value="原文")
    monkeypatch.setattr(worker, "transcribe", asr)
    model = AsyncMock()
    model.summarize.return_value = Summary(summary="首次生成的摘要", key_points=[], todos=[])
    begin = sessions.begin
    attempts = 0

    @asynccontextmanager
    async def unreliable_begin():
        nonlocal attempts
        attempts += 1
        async with begin() as db:
            yield db
            if attempts == 3:
                # 摘要已生成，但第一次写回回滚。
                raise OperationalError(None, None, Exception("lock timeout"))
        if attempts == 1:
            # 转写已提交，只有提交确认丢失。
            raise OperationalError(None, None, Exception("connection lost"))

    monkeypatch.setattr(sessions, "begin", unreliable_begin)
    async with asyncio.timeout(10):
        await worker.process(sessions, Storage(tmp_path), model, job)

    asr.assert_awaited_once()
    model.summarize.assert_awaited_once_with("原文")
    task = (await client.get("/v1/tasks/" + ids["task_id"])).json()
    assert (task["status"], task["run_no"], task["retry_count"]) == ("done", 1, 0)
    data = (await client.get("/v1/recordings/" + ids["recording_id"])).json()
    assert data["result"]["summary"] == "首次生成的摘要"


async def test_competing_consumers(client, sessions):
    ids = await upload(client)
    jobs = await asyncio.gather(worker.claim(sessions), worker.claim(sessions))
    assert [str(job.id) for job in jobs if job] == [ids["task_id"]]


async def test_worker_limit(database_url, sessions, tmp_path, monkeypatch):
    blocked = asyncio.Event()
    ready = asyncio.Event()
    running = peak = completed = 0

    async def asr(path):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        if running == 3:
            ready.set()
        await blocked.wait()
        running -= 1
        return "会议"

    async def summary(self, text):
        nonlocal completed
        completed += 1
        return Summary(summary=text, key_points=[], todos=[])

    monkeypatch.setattr(worker, "transcribe", asr)
    monkeypatch.setattr(DeepSeek, "summarize", summary)
    cfg = Settings(
        _env_file=None,
        database_url=database_url,
        storage_root=tmp_path,
        deepseek_api_key="offline",
        worker_concurrency=3,
        poll_interval_seconds=0.02,
    )
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for _ in range(10):
                await upload(client)
            await asyncio.wait_for(ready.wait(), 5)

            async def states():
                return [
                    x["latest_task"]["status"]
                    for x in (await client.get("/v1/recordings")).json()["items"]
                ]

            assert (await states()).count("pending") == 7
            blocked.set()
            async with asyncio.timeout(8):
                while (await states()).count("done") != 10:
                    await asyncio.sleep(0.02)
    assert peak == 3 and completed == 10


async def fail_summary(sessions):
    job = await worker.claim(sessions)
    if not job.transcript:
        assert await worker.transition(
            sessions, job, "transcribing", "summarizing", transcript="测试原文"
        )
    assert await worker.transition(
        sessions,
        job,
        "summarizing",
        "failed",
        claim_token=None,
        finished_at=NOW,
        error_stage="summarizing",
        error_code="LLM_TIMEOUT",
        error_message="摘要服务请求超时",
    )


async def test_retry_keeps_history_and_reuses_transcript(client, sessions):
    request = {
        "files": {"file": ("demo.wav", b"test")},
        "headers": {"Idempotency-Key": "retry-test"},
    }
    ids = (await client.post("/v1/recordings", **request)).json()
    task = "/v1/tasks/" + ids["task_id"]
    rec = "/v1/recordings/" + ids["recording_id"]
    retry = task + "/retry"
    assert (await client.post(retry)).status_code == 409
    await fail_summary(sessions)
    old = (await client.get(task)).json()
    assert old["status"] == "failed" and old["task_error"]["code"] == "LLM_TIMEOUT"

    results = await asyncio.gather(client.post(retry), client.post(retry))
    assert sorted(r.status_code for r in results) == [200, 202]
    assert results[0].json() == results[1].json()
    task2 = results[0].headers["location"]
    assert task2 != task and task2 == results[1].headers["location"]
    info = (await client.get(task2)).json()
    assert info["task_no"] == 2 and info["source_task_id"] == ids["task_id"]
    assert info["run_no"] == info["retry_count"] == 0
    assert info["next_stage"] == "summarizing"
    assert (await client.get(rec)).json()["transcript"] == "测试原文"

    await fail_summary(sessions)
    third = await client.post(task2 + "/retry")
    assert third.status_code == 202
    repeated = await client.post(retry)
    assert repeated.status_code == 200 and repeated.headers["location"] == task2
    assert repeated.json()["status"] == "failed"
    assert (await client.get(task)).json() == old
    original = await client.post("/v1/recordings", **request)
    assert original.status_code == 200 and original.json() == {**ids, "status": "failed"}
    latest = (await client.get(rec)).json()["latest_task"]
    assert latest["task_no"] == 3 and latest["task_id"] == third.json()["task_id"]
    assert (await client.get("/v1/recordings")).json()["items"][0]["latest_task"] == latest


async def test_delete_while_summarizing(client, sessions, tmp_path):
    ids = await upload(client)
    task = "/v1/tasks/" + ids["task_id"]
    rec = "/v1/recordings/" + ids["recording_id"]
    await fail_summary(sessions)
    successor = (await client.post(task + "/retry")).headers["location"]
    job = await worker.claim(sessions)
    started, resume = asyncio.Event(), asyncio.Event()

    async def summarize(text):
        started.set()
        await resume.wait()
        return Summary(summary=text, key_points=[], todos=[])

    model = AsyncMock()
    model.summarize = summarize
    run = asyncio.create_task(worker.process(sessions, Storage(tmp_path), model, job))
    try:
        await asyncio.wait_for(started.wait(), 3)
        response = await client.delete(rec)
        assert response.status_code == 204 and response.content == b""
        assert response.headers["X-Request-ID"]
        assert not list((tmp_path / "recordings").iterdir())
    finally:
        resume.set()
        await run

    assert (await client.get("/v1/recordings")).json()["total"] == 0
    for path in (rec, task, successor):
        assert (await client.get(path)).status_code == 404
    assert (await client.post(task + "/retry")).status_code == 404
    assert (await client.delete(rec)).status_code == 404


async def test_delete_can_resume_after_file_error(client, monkeypatch, tmp_path):
    ids = await upload(client)
    rec = "/v1/recordings/" + ids["recording_id"]

    with monkeypatch.context() as patch:
        patch.setattr(Storage, "remove", Mock(side_effect=PermissionError))
        response = await client.delete(rec)
    assert response.status_code == 503 and response.json()["code"] == "CLEANUP_PENDING"
    assert (await client.get(rec)).status_code == 404
    assert (await client.get("/v1/tasks/" + ids["task_id"])).status_code == 404
    assert (await client.get("/v1/recordings")).json()["total"] == 0
    assert len(list((tmp_path / "recordings").iterdir())) == 1
    assert (await client.delete(rec)).status_code == 204
    assert not list((tmp_path / "recordings").iterdir())


async def test_retry_budget_is_shared_across_stages(client, sessions, tmp_path, monkeypatch):
    ids = await upload(client)
    path = "/v1/tasks/" + ids["task_id"]
    asr = AsyncMock(side_effect=[ProcessingError("ASR_FAILED", "转写失败"), "原文"])
    monkeypatch.setattr(worker, "transcribe", asr)
    model = AsyncMock()
    model.summarize.side_effect = ProcessingError("LLM_TIMEOUT", "请求超时")

    for run, delay in enumerate((2, 4, 8, None), 1):
        job = await worker.claim(sessions)
        assert job.run_no == run
        assert (await client.get(path)).json()["task_error"] is None
        await worker.process(sessions, Storage(tmp_path), model, job)
        info = (await client.get(path)).json()
        assert info["task_error"]["code"] == ("ASR_FAILED" if run == 1 else "LLM_TIMEOUT")
        assert info["retry_count"] == min(run, 3)
        if delay:
            assert info["status"] == "pending"
            assert info["next_stage"] == ("transcribing" if run == 1 else "summarizing")
            due = datetime.fromisoformat(info["next_run_at"])
            assert due - datetime.fromisoformat(info["updated_at"]) == timedelta(seconds=delay)
            assert (await client.post(path + "/retry")).status_code == 409
            assert await worker.claim(sessions) is None
            # 只推进这条任务的到期时间，无需让测试真实等待 14 秒。
            async with sessions.begin() as db:
                await db.execute(update(Task).where(Task.id == job.id).values(next_run_at=NOW))

    assert info["status"] == "failed" and info["finished_at"] and not info["next_run_at"]
    assert asr.await_count == 2 and model.summarize.await_count == 3
    assert (await client.get("/v1/recordings/" + ids["recording_id"])).json()[
        "transcript"
    ] == "原文"
    retry = await client.post(path + "/retry")
    assert retry.status_code == 202
    assert (await client.get(retry.headers["location"])).json()["next_stage"] == "summarizing"


async def test_recover_resumes_interrupted_stage_only(client, sessions):
    first = await upload(client)
    transcribing = await worker.claim(sessions)
    second = await upload(client)
    summarizing = await worker.claim(sessions)
    assert await worker.transition(
        sessions, summarizing, "transcribing", "summarizing", transcript="已保存"
    )
    queued = await upload(client)
    path = "/v1/tasks/"
    before = (await client.get(path + queued["task_id"])).json()

    await worker.recover(sessions, transcribing.token)
    assert (await client.get(path + second["task_id"])).json()["status"] == "summarizing"
    await worker.recover(sessions)
    for data, expected in [(first, "transcribing"), (second, "summarizing")]:
        info = (await client.get(path + data["task_id"])).json()
        assert info["status"] == "pending" and info["next_stage"] == expected
        assert info["run_no"] == 1 and info["retry_count"] == 0
    assert (await client.get(path + queued["task_id"])).json() == before

    jobs = [await worker.claim(sessions) for _ in range(3)]
    continued = next(job for job in jobs if job.id == summarizing.id)
    assert continued.transcript == "已保存" and continued.run_no == 2
    assert not await worker.transition(
        sessions,
        summarizing,
        "summarizing",
        "done",
        result={"summary": "过期结果", "todos": [], "key_points": []},
        claim_token=None,
        finished_at=NOW,
    )
    assert (await client.get(path + second["task_id"])).json()["status"] == "summarizing"


async def test_resume_incomplete_delete(client, sessions, tmp_path, monkeypatch):
    deleted = await upload(client)
    path = "/v1/recordings/" + deleted["recording_id"]
    with monkeypatch.context() as patch:
        patch.setattr(Storage, "remove", Mock(side_effect=PermissionError))
        assert (await client.delete(path)).status_code == 503

    kept = await upload(client)
    await recordings.resume_deletions(sessions, Storage(tmp_path))
    assert (await client.delete(path)).status_code == 404
    assert (await client.get("/v1/recordings/" + kept["recording_id"])).status_code == 200
    assert len(list((tmp_path / "recordings").iterdir())) == 1
