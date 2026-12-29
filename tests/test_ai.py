import json

import httpx
import pytest

from voxbrief.ai import DeepSeek, ProcessingError, Summary, transcribe
from voxbrief.settings import Settings


def model(handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    settings = Settings(_env_file=None, database_url="unused", deepseek_api_key="test")
    return DeepSeek(client, settings)


def reply(content, reason="stop"):
    return httpx.Response(
        200, json={"choices": [{"finish_reason": reason, "message": {"content": content}}]}
    )


async def test_summary():
    def handler(request):
        body = json.loads(request.content)
        assert body["messages"][-1]["content"] == "周五联调"
        assert body["response_format"]["type"] == "json_object"
        return reply('{"summary":"周五联调","key_points":["联调"],"todos":[]}')

    service = model(handler)
    async with service.client:
        result = await service.summarize("周五联调")
    assert result == Summary(summary="周五联调", key_points=["联调"], todos=[])


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="bad envelope"),
        httpx.Response(200, json={"choices": []}),
        reply("   "),
        reply("not json"),
        reply("{}"),
        reply('{"summary":"x","key_points":[],"todos":"bad"}'),
        reply('{"summary":"   ","key_points":[],"todos":[]}'),
        reply('{"summary":"x","key_points":[],"todos":[]}', "length"),
    ],
)
async def test_bad_summary(response):
    service = model(lambda request: response)
    async with service.client:
        with pytest.raises(ProcessingError) as err:
            await service.summarize("sample")
    assert err.value.code == "LLM_INVALID_OUTPUT"


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "LLM_AUTH_FAILED"),
        (429, "LLM_RATE_LIMITED"),
        (503, "LLM_UNAVAILABLE"),
        (None, "LLM_TIMEOUT"),
    ],
)
async def test_network_error(status, code):
    def handler(request):
        if status is None:
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(status)

    service = model(handler)
    async with service.client:
        with pytest.raises(ProcessingError) as err:
            await service.summarize("sample")
    assert err.value.code == code


async def test_mock_transcribe(tmp_path, monkeypatch):
    path = tmp_path / "audio.aac"
    with pytest.raises(ProcessingError, match="找不到"):
        await transcribe(path)
    path.touch()

    async def wait(seconds):
        assert 5 <= seconds <= 15

    monkeypatch.setattr("voxbrief.ai.asyncio.sleep", wait)
    monkeypatch.setattr("voxbrief.ai.random.random", lambda: 0.19)
    with pytest.raises(ProcessingError, match="转写失败"):
        await transcribe(path)
    monkeypatch.setattr("voxbrief.ai.random.random", lambda: 0.21)
    assert "周五" in await transcribe(path)
