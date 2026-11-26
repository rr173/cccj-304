"""业务异常，由 FastAPI 异常处理器统一转成 HTTP 响应。"""
from __future__ import annotations

from typing import Any


class ServiceError(Exception):
    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        code: str | None = None,
        details: dict[str, Any] | list[Any] | None = None,
    ):
        self.status_code = status_code
        self.detail = detail
        self.code = code
        self.details = details
        super().__init__(detail)


class NotFound(ServiceError):
    def __init__(self, detail: str = "资源不存在", **kwargs: Any):
        super().__init__(404, detail, **kwargs)


class Conflict(ServiceError):
    def __init__(self, detail: str = "请求与当前状态冲突", **kwargs: Any):
        super().__init__(409, detail, **kwargs)


class ValidationFailed(ServiceError):
    def __init__(self, detail: str = "请求数据不合法", **kwargs: Any):
        super().__init__(422, detail, **kwargs)


class Forbidden(ServiceError):
    def __init__(self, detail: str = "无权执行该操作", **kwargs: Any):
        super().__init__(403, detail, **kwargs)
