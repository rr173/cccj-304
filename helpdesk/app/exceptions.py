"""业务异常，由 FastAPI 异常处理器统一转成 HTTP 响应。"""
from __future__ import annotations


class ServiceError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


class NotFound(ServiceError):
    def __init__(self, detail: str = "资源不存在"):
        super().__init__(404, detail)


class Conflict(ServiceError):
    def __init__(self, detail: str = "请求与当前状态冲突"):
        super().__init__(409, detail)


class ValidationFailed(ServiceError):
    def __init__(self, detail: str = "请求数据不合法"):
        super().__init__(422, detail)


class Forbidden(ServiceError):
    def __init__(self, detail: str = "无权执行该操作"):
        super().__init__(403, detail)
