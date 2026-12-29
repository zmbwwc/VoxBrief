import logging
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException
from starlette.routing import Match

log = logging.getLogger(__name__)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, field: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.field = field


def install_errors(app: FastAPI, router: APIRouter):
    def error_body(request, error, headers=None):
        return JSONResponse(
            status_code=error.status,
            content={
                "code": error.code,
                "message": error.message,
                "field": error.field,
                "request_id": request.state.request_id,
            },
            headers=headers,
        )

    @app.middleware("http")
    async def trace(request: Request, call_next):
        request.state.request_id = str(uuid4())
        try:
            response = await call_next(request)
        except (SQLAlchemyError, OSError) as exc:
            log.error("request=%s unavailable=%s", request.state.request_id, type(exc).__name__)
            response = error_body(request, ApiError(503, "SERVICE_UNAVAILABLE", "服务暂时不可用"))
        except Exception as exc:
            log.error("request=%s unexpected=%s", request.state.request_id, type(exc).__name__)
            response = error_body(request, ApiError(500, "INTERNAL_ERROR", "服务内部错误"))
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ApiError)
    async def api_error(request, exc):
        return error_body(request, exc)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request, exc):
        param = exc.errors()[0]["loc"][-1]
        if param in ("page", "page_size"):
            err = ApiError(400, "INVALID_PAGINATION", "分页参数不合法", param)
        elif param == "task_id":
            err = ApiError(400, "INVALID_TASK_ID", "任务 ID 格式错误", param)
        else:
            err = ApiError(400, "INVALID_RECORDING_ID", "录音 ID 格式错误", "id")
        return error_body(request, err)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        headers = dict(exc.headers or {})
        if exc.status_code == 405:
            err = ApiError(405, "METHOD_NOT_ALLOWED", "不支持该请求方法")
            # 框架只返回首条匹配路由的方法，合并同一路径的其他方法和隐式 HEAD。
            methods = set()
            for route in router.routes:
                if route.matches(request.scope)[0] == Match.PARTIAL:
                    methods.update(route.methods)
            if "GET" in methods:
                methods.add("HEAD")
            if methods:
                headers["Allow"] = ", ".join(sorted(methods))
        elif exc.status_code == 400:
            err = ApiError(400, "INVALID_MULTIPART", "表单格式错误", "file")
        else:
            err = ApiError(404, "ROUTE_NOT_FOUND", "接口不存在")
        return error_body(request, err, headers)
