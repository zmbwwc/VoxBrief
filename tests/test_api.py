from uuid import uuid4

import pytest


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
