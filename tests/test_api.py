import asyncio
from unittest.mock import Mock
from uuid import uuid4

import pytest

from voxbrief.storage import Storage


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
