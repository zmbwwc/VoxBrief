import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import APIRouter, FastAPI, Query, Request, Response
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from . import recordings, tasks
from .ai import DeepSeek
from .db import make_engine
from .errors import ApiError, install_errors
from .schemas import Accepted, PathID, RecordingDetail, RecordingPage, TaskInfo
from .settings import Settings
from .storage import Storage
from .worker import consume, recover

router = APIRouter(prefix="/v1")

UPLOAD_BODY = {
    "parameters": [
        {
            "name": "Idempotency-Key",
            "in": "header",
            "required": False,
            "schema": {"type": "string", "pattern": "^[!-~]{1,128}$"},
            "description": "同一次上传重发时使用相同的键",
        }
    ],
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {"file": {"type": "string", "format": "binary"}},
                }
            }
        },
    },
}


class UploadParser(MultiPartParser):
    complete = False

    def on_end(self) -> None:
        self.complete = True


@asynccontextmanager
async def upload_form(request: Request):
    async def chunks():
        async for chunk in request.stream():
            yield chunk
        # 在解析器内报错，让它同时关闭已完成和未完成的临时文件。
        if not parser.complete:
            raise MultiPartException("缺少表单结束边界")

    parser = UploadParser(request.headers, chunks())
    try:
        form = await parser.parse()
    except MultiPartException as exc:
        raise ApiError(400, "INVALID_MULTIPART", "表单格式错误", "file") from exc
    try:
        yield form
    finally:
        await form.close()


@router.post(
    "/recordings",
    status_code=202,
    openapi_extra=UPLOAD_BODY,
    summary="上传录音",
    responses={200: {"model": Accepted, "description": "重复上传命中原始任务"}},
)
async def upload_recording(request: Request, response: Response) -> Accepted:
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if request.headers.get("content-length") == "0":
        raise ApiError(400, "FILE_REQUIRED", "请上传录音", "file")
    if media_type != "multipart/form-data":
        raise ApiError(415, "UNSUPPORTED_MEDIA_TYPE", "请使用 multipart/form-data 上传")

    keys = request.headers.getlist("Idempotency-Key")
    key = keys[0].encode("latin-1") if keys else None
    if key is not None and (
        len(keys) != 1 or not 1 <= len(key) <= 128 or any(b < 33 or b > 126 for b in key)
    ):
        raise ApiError(
            400, "INVALID_IDEMPOTENCY_KEY", "请使用 1 至 128 个可见 ASCII 字符", "Idempotency-Key"
        )

    state = request.app.state
    async with upload_form(request) as form:
        files = form.getlist("file")
        if not files:
            raise ApiError(400, "FILE_REQUIRED", "请上传录音", "file")
        file = files[0]
        if len(files) != 1 or not isinstance(file, UploadFile) or not file.filename:
            raise ApiError(400, "INVALID_FILE_FIELD", "请提交一个有文件名的录音", "file")
        accepted, created = await recordings.upload(
            state.sessions,
            state.storage,
            file.file,
            file.filename,
            request.state.request_id,
            key,
        )

    if not created:
        response.status_code = 200
    response.headers["Location"] = f"/v1/tasks/{accepted.task_id}"
    return accepted


@router.get("/tasks/{task_id}", summary="查询任务进度")
async def task_status(task_id: PathID, request: Request) -> TaskInfo:
    return await tasks.get_task(request.app.state.sessions, task_id)


@router.post(
    "/tasks/{task_id}/retry",
    status_code=202,
    responses={200: {"model": Accepted, "description": "已存在后继任务"}},
    summary="重试失败任务",
)
async def retry_task(task_id: PathID, request: Request, response: Response) -> Accepted:
    accepted, created = await tasks.retry(
        request.app.state.sessions, task_id, request.state.request_id
    )
    if not created:
        response.status_code = 200
    response.headers["Location"] = f"/v1/tasks/{accepted.task_id}"
    return accepted


@router.get("/recordings", summary="分页查询录音")
async def recording_list(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> RecordingPage:
    for field in ("page", "page_size"):
        values = request.query_params.getlist(field)
        if len(values) > 1 or (values and not (values[0].isascii() and values[0].isdigit())):
            raise ApiError(400, "INVALID_PAGINATION", "分页参数必须是单个正整数", field)
    return await recordings.list_recordings(request.app.state.sessions, page, page_size)


@router.get("/recordings/{id}", summary="查询转写和摘要")
async def recording_detail(id: PathID, request: Request) -> RecordingDetail:
    return await recordings.detail(request.app.state.sessions, id)


@router.delete("/recordings/{id}", status_code=204, summary="删除录音及全部任务")
async def delete_recording(id: PathID, request: Request) -> Response:
    state = request.app.state
    await recordings.remove(state.sessions, state.storage, id, request.state.request_id)
    return Response(status_code=204)


def create_app(settings: Settings | None = None, *, start_workers: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg = settings or Settings()
        if not cfg.deepseek_api_key.get_secret_value().strip():
            raise RuntimeError("请配置 DEEPSEEK_API_KEY")
        logging.basicConfig(
            level=cfg.log_level,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        app.state.storage = Storage(cfg.storage_root)
        engine = make_engine(cfg.database_url)
        app.state.sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with httpx.AsyncClient() as client:
                model = DeepSeek(client, cfg)
                workers = []
                if start_workers:
                    await recordings.resume_deletions(app.state.sessions, app.state.storage)
                    await recover(app.state.sessions)
                    for _ in range(cfg.worker_concurrency):
                        workers.append(
                            asyncio.create_task(
                                consume(
                                    app.state.sessions,
                                    app.state.storage,
                                    model,
                                    cfg.poll_interval_seconds,
                                )
                            )
                        )
                try:
                    yield
                finally:
                    for worker in workers:
                        worker.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
        finally:
            await engine.dispose()

    app = FastAPI(title="VoxBrief", version="1.0", lifespan=lifespan)
    install_errors(app, router)
    app.include_router(router)
    return app


app = create_app()
