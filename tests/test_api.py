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
