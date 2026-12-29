import asyncio
from datetime import datetime
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import update

from voxbrief.db import Recording
from voxbrief.storage import MAX_BYTES, Storage


@pytest.mark.parametrize("suffix", ["wav", "Mp3", "m4a", "aac"])
async def test_upload_and_poll(client, tmp_path, suffix):
    audio = b"audio bytes"
    response = await client.post("/v1/recordings", files={"file": (f"周会.{suffix}", audio)})
    assert response.status_code == 202
    accepted = response.json()
    assert set(accepted) == {"task_id", "recording_id", "status"}
    assert accepted["status"] == "pending"
    assert response.headers["Location"] == "/v1/tasks/" + accepted["task_id"]
    poll = await client.get(response.headers["Location"])
    assert poll.status_code == 200
    result = poll.json()
    assert result["task_id"] == accepted["task_id"]
    assert result["status"] == "pending" and result["next_stage"] == "transcribing"
    assert result["task_error"] is None and result["started_at"] is None
    assert result["created_at"].endswith("Z")
    assert result["task_no"] == 1
    (stored,) = (tmp_path / "recordings").iterdir()
    assert stored.read_bytes() == audio


async def test_errors(client):
    for response, status, code in [
        (await client.post("/v1/recordings"), 400, "FILE_REQUIRED"),
        (await client.post("/v1/recordings", json={}), 415, "UNSUPPORTED_MEDIA_TYPE"),
        (
            await client.post("/v1/recordings", files={"file": ("a.txt", b"")}),
            400,
            "UNSUPPORTED_EXTENSION",
        ),
        (
            await client.post("/v1/recordings", files=[("file", ("a.wav", b""))] * 2),
            400,
            "INVALID_FILE_FIELD",
        ),
        (await client.get("/v1/tasks/bad"), 400, "INVALID_TASK_ID"),
        (await client.get(f"/v1/tasks/{uuid4()}"), 404, "TASK_NOT_FOUND"),
    ]:
        assert response.status_code == status
        assert response.json()["code"] == code
        assert response.headers["X-Request-ID"] == response.json()["request_id"]


async def test_recording_pages(client):
    assert (await client.get("/v1/recordings")).json() == {
        "page": 1,
        "page_size": 20,
        "total": 0,
        "items": [],
    }
    for qs in ("page=0", "page_size=101", "page=1&page=1", "page=2.0", "page="):
        response = await client.get("/v1/recordings?" + qs)
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_PAGINATION"
    for name in ["a.wav", "b.m4a", "c.mp3"]:
        latest = (await client.post("/v1/recordings", files={"file": (name, b"")})).json()

    page = (await client.get("/v1/recordings?page=1&page_size=2")).json()
    assert page["total"] == 3
    assert [item["original_filename"] for item in page["items"]] == ["c.mp3", "b.m4a"]
    assert "transcript" not in page["items"][0]
    assert (await client.get("/v1/recordings?page=4&page_size=1")).json()["items"] == []
    result = (await client.get("/v1/recordings/" + latest["recording_id"])).json()
    assert result["latest_task"]["task_id"] == latest["task_id"]
    assert result["result"] is None and result["transcript"] is None
    assert (await client.get("/v1/recordings/invalid")).status_code == 400
    assert (await client.get(f"/v1/recordings/{uuid4()}")).status_code == 404


async def test_upload_idempotency(client, tmp_path, monkeypatch):
    path = "/v1/recordings"

    async def send(key="Audio-1", content=b"audio", name="a.wav"):
        return await client.post(
            path, headers={"Idempotency-Key": key}, files={"file": (name, content)}
        )

    a, b = await asyncio.gather(send(), send())
    assert sorted((a.status_code, b.status_code)) == [200, 202]
    assert a.json() == b.json() and a.headers["location"] == b.headers["location"]
    rec = path + "/" + a.json()["recording_id"]
    assert (await send(name="renamed.MP3")).json() == a.json()
    assert (await client.get(rec)).json()["original_filename"] == "a.wav"
    conflict = await send(content=b"different")
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(list((tmp_path / "recordings").iterdir())) == 1
    assert (await send(key="audio-1")).status_code == 202
    with monkeypatch.context() as patch:
        patch.setattr(Storage, "remove", Mock(side_effect=PermissionError))
        assert (await client.delete(rec)).status_code == 503
    assert (await send(content=b"other")).json()["code"] == "RECORDING_DELETING"
    assert (await client.delete(rec)).status_code == 204
    new = await send()
    assert new.status_code == 202 and new.json()["recording_id"] != a.json()["recording_id"]
    assert (await client.get(path)).json()["total"] == 2
    assert len(list((tmp_path / "recordings").iterdir())) == 2


async def test_upload_key_validation(client):
    for keys in [("",), ("k" * 129,), ("has space",), ("one", "two")]:
        result = await client.post(
            "/v1/recordings",
            headers=[("Idempotency-Key", k) for k in keys],
            files={"file": ("a.wav", b"")},
        )
        assert result.status_code == 400 and result.json()["code"] == "INVALID_IDEMPOTENCY_KEY"
        assert result.json()["field"] == "Idempotency-Key"
    response = await client.post(
        "/v1/recordings", headers={"Idempotency-Key": "~" * 128}, files={"file": ("a.wav", b"")}
    )
    assert response.status_code == 202


async def test_file_size_boundary_and_filename(client, tmp_path):
    audio = tmp_path / "source.wav"
    # 用稀疏文件测试实际上传边界，不在进程内构造两个大字节串。
    with audio.open("w+b") as stream:
        stream.truncate(MAX_BYTES)
        response = await client.post(
            "/v1/recordings", files={"file": ("../../会议.WAV", stream, "application/octet-stream")}
        )
        assert response.status_code == 202
        rec = "/v1/recordings/" + response.json()["recording_id"]
        detail = (await client.get(rec)).json()
        assert detail["original_filename"] == "会议.WAV" and detail["size_bytes"] == MAX_BYTES
        (stored,) = (tmp_path / "recordings").iterdir()
        assert stored.name != "会议.WAV" and stored.stat().st_size == MAX_BYTES
        stream.truncate(MAX_BYTES + 1)
        stream.seek(0)
        response = await client.post("/v1/recordings", files={"file": ("a.wav", stream)})
    assert response.status_code == 413 and response.json()["code"] == "FILE_TOO_LARGE"
    assert not list((tmp_path / "staging").iterdir())
    assert list((tmp_path / "recordings").iterdir()) == [stored]
    assert (await client.get("/v1/recordings")).json()["total"] == 1


async def test_list_same_creation_time(client, sessions):
    ids = []
    for _ in range(3):
        response = await client.post("/v1/recordings", files={"file": ("same.m4a", b"x")})
        ids.append(response.json()["recording_id"])
    async with sessions.begin() as db:
        await db.execute(update(Recording).values(created_at=datetime(2026, 1, 1)))
    rows = (await client.get("/v1/recordings?page_size=100")).json()["items"]
    assert len(set(ids)) == 3
    assert [x["recording_id"] for x in rows] == sorted(ids, reverse=True)


async def test_form_and_route_errors(client):
    for response, status, code in [
        (
            await client.post(
                "/v1/recordings", content=b"broken", headers={"Content-Type": "multipart/form-data"}
            ),
            400,
            "INVALID_MULTIPART",
        ),
        (
            await client.post("/v1/recordings", files={"file": (None, "text")}),
            400,
            "INVALID_FILE_FIELD",
        ),
        (
            await client.post("/v1/recordings", files={"other": ("a.mp3", b"x")}),
            400,
            "FILE_REQUIRED",
        ),
        (await client.post("/v1/tasks/bad/retry"), 400, "INVALID_TASK_ID"),
        (await client.post(f"/v1/tasks/{uuid4()}/retry"), 404, "TASK_NOT_FOUND"),
        (await client.delete("/v1/recordings/bad"), 400, "INVALID_RECORDING_ID"),
        (await client.get("/v1/missing"), 404, "ROUTE_NOT_FOUND"),
        (await client.put("/v1/recordings"), 405, "METHOD_NOT_ALLOWED"),
    ]:
        assert response.status_code == status and response.json()["code"] == code
        assert set(response.json()) == {"code", "message", "field", "request_id"}
        assert response.headers["x-request-id"] == response.json()["request_id"]
        assert response.headers["cache-control"] == "no-store"


async def test_upload_requires_closing_boundary(client, tmp_path):
    headers = {"Content-Type": 'multipart/form-data; boundary="b"'}
    part = b'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\naudio'
    body = b"--b\r\n" + part + b"\r\n--b"
    for ending in (b"\r\n", b"\r\n" + part, b"-"):
        response = await client.post("/v1/recordings", headers=headers, content=body + ending)
        assert response.status_code == 400 and response.json()["code"] == "INVALID_MULTIPART"
    assert (await client.get("/v1/recordings")).json()["total"] == 0
    assert not list((tmp_path / "recordings").iterdir())

    async def chunks():
        yield body + b"-"
        yield b"-"

    response = await client.post("/v1/recordings", headers=headers, content=chunks())
    assert response.status_code == 202


async def test_allow_includes_all_methods_for_path(client):
    for path, expected in [
        ("/v1/recordings", {"GET", "HEAD", "POST"}),
        (f"/v1/recordings/{uuid4()}", {"GET", "HEAD", "DELETE"}),
        ("/docs", {"GET", "HEAD"}),
    ]:
        response = await client.put(path)
        assert response.status_code == 405
        assert {method.strip() for method in response.headers["Allow"].split(",")} == expected
