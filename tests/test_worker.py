import asyncio
from unittest.mock import AsyncMock

import httpx

from voxbrief import worker
from voxbrief.ai import DeepSeek, Summary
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
