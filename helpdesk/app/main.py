"""FastAPI 应用入口。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .database import init_db
from .exceptions import ServiceError
from .routers import directory, incidents, invitations, maintenance, reports, spares


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="服务台报障处理后端",
    version="1.0.0",
    description=(
        "本地模拟系统报障接入、分组值班、处置摘要/结案与移交邀请。"
        "不接外部告警源、自动分派或通知。"
    ),
    lifespan=lifespan,
)

app.include_router(directory.router)
app.include_router(reports.router)
app.include_router(invitations.router)
app.include_router(maintenance.router)
app.include_router(spares.router)
app.include_router(incidents.router)


@app.exception_handler(ServiceError)
def handle_service_error(_: Request, exc: ServiceError) -> JSONResponse:
    content: dict[str, object] = {"detail": exc.detail}
    if exc.code is not None:
        content["code"] = exc.code
        # 机器可读错误码的常见别名，方便不同调用约定读取
        content["error"] = exc.code
        content["error_code"] = exc.code
    if exc.details is not None:
        content["details"] = exc.details
    return JSONResponse(status_code=exc.status_code, content=content)


@app.get("/health", tags=["meta"])
def health() -> dict:
    return {"status": "ok"}
