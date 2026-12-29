import asyncio
import logging
import random
from pathlib import Path
from typing import Annotated

import httpx
from pydantic import BaseModel, ConfigDict, StringConstraints

from .settings import Settings

logger = logging.getLogger(__name__)
NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Summary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    summary: NonEmpty
    key_points: list[NonEmpty]
    todos: list[NonEmpty]


class ProcessingError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


async def transcribe(path: Path) -> str:
    """按题目模拟 ASR，原始音频不离开本地。"""
    if not path.is_file():
        raise ProcessingError("FILE_NOT_FOUND", "找不到录音文件")
    await asyncio.sleep(random.uniform(5, 15))
    if random.random() < 0.2:
        raise ProcessingError("ASR_FAILED", "本次模拟转写失败")
    return (
        "今天的周会确定了录音功能的联调时间，安排在本周五。"
        "小林负责在周四之前准备三段测试录音，陈晨负责周五上午检查测试环境。"
        "这次只验证上传和摘要功能，音频播放留到下一版。"
    )


PROMPT = (
    "根据会议转写生成中文 JSON 对象，只返回以下格式："
    '{"summary":"一句话摘要","key_points":["讨论要点"],"todos":["待办事项"]}。'
    "保留原文中的负责人和期限，不要补充不存在的信息。没有要点或待办时对应字段用空数组。"
)


class DeepSeek:
    def __init__(self, client: httpx.AsyncClient, settings: Settings):
        self.client = client
        self.settings = settings

    # 调用 DeepSeek 生成摘要、要点和待办，并校验返回格式。
    async def summarize(self, transcript: str) -> Summary:
        cfg = self.settings
        try:
            # 只发一次请求，退避与重试由任务层统一控制。
            async with asyncio.timeout(cfg.llm_timeout_seconds):
                response = await self.client.post(
                    cfg.deepseek_base_url.rstrip("/") + "/chat/completions",
                    headers={"Authorization": f"Bearer {cfg.deepseek_api_key.get_secret_value()}"},
                    json={
                        "model": cfg.deepseek_model,
                        "messages": [
                            {"role": "system", "content": PROMPT},
                            {"role": "user", "content": transcript},
                        ],
                        "response_format": {"type": "json_object"},
                        "thinking": {"type": "disabled"},
                        "max_tokens": 512,
                    },
                    timeout=cfg.llm_timeout_seconds,
                )
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise ProcessingError("LLM_TIMEOUT", "摘要服务请求超时") from exc
        except httpx.HTTPError as exc:
            raise ProcessingError("LLM_UNAVAILABLE", "无法连接摘要服务") from exc

        if response.status_code == 429:
            raise ProcessingError("LLM_RATE_LIMITED", "摘要服务请求过于频繁")
        if response.status_code in (401, 403):
            raise ProcessingError("LLM_AUTH_FAILED", "摘要服务认证失败")
        if not response.is_success:
            raise ProcessingError("LLM_UNAVAILABLE", f"摘要服务返回 HTTP {response.status_code}")

        try:
            data = response.json()
            counts = data.get("usage") if isinstance(data, dict) else None
            if isinstance(counts, dict):
                logger.info(
                    "摘要用量 input=%s output=%s",
                    counts.get("prompt_tokens"),
                    counts.get("completion_tokens"),
                )
            choice = data["choices"][0]
            if choice["finish_reason"] != "stop":
                raise ValueError("incomplete response")
            return Summary.model_validate_json(choice["message"]["content"])
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise ProcessingError("LLM_INVALID_OUTPUT", "摘要内容不符合预期格式") from exc
