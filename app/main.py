"""入口：uv run uvicorn app.main:app --port 8010"""
from __future__ import annotations

import asyncio
import logging
from logging.handlers import RotatingFileHandler
import sys
from pathlib import Path
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Form
from fastapi.responses import FileResponse, RedirectResponse

from app.agents.engine import Worker
from app import jobs  # noqa: F401  注册定时作业
from app.fulfillment import purchasing  # noqa: F401  注册采购任务（骨架）
from app.listing import pipeline  # noqa: F401  注册上架流水线的执行器
from app.selection import pipeline as selection_pipeline  # noqa: F401  注册选品任务（骨架）
from app.api.routes import router
from app.harness.routes import router as harness_router
from app.config import DATA_DIR, get_settings
from app.db import init_db, session_scope
from app.notify.wecom_bot import run_bot
from app.seed import seed
from app.web import auth

def _setup_logging() -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers):
        stream = logging.StreamHandler()
        stream.setFormatter(fmt)
        root.addHandler(stream)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # 请求地址里可能带签名，不进日志
    if "pytest" in sys.modules:
        return  # 测试进程不写入正式服务日志 data/service.log
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_path = (DATA_DIR / "service.log").resolve()
    if not any(isinstance(h, logging.FileHandler) and Path(getattr(h, "baseFilename", "")).resolve() == log_path for h in root.handlers):
        file_handler = RotatingFileHandler(log_path, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)


_setup_logging()


def _disable_windows_quick_edit() -> None:
    """关闭 Windows 控制台 QuickEdit 模式，避免误点终端导致日志输出与数据库锁冻结。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        if handle in (0, -1):
            return
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, (mode.value & ~0x0040) | 0x0080)
    except Exception:
        pass


@asynccontextmanager
async def lifespan(_: FastAPI):
    _disable_windows_quick_edit()
    init_db()
    with session_scope() as session:
        seed(session)
    settings = get_settings()
    worker = Worker(settings.worker_interval_seconds) if settings.worker_enabled else None
    if worker:
        worker.start()
    bot = asyncio.create_task(run_bot(settings)) if settings.wecom_bot_id else None
    try:
        yield
    finally:
        if worker:
            worker.stop()
        if bot:
            bot.cancel()
            with suppress(asyncio.CancelledError):
                await bot


app = FastAPI(title="跨境电商自动化", lifespan=lifespan)
app.add_middleware(auth.AccessMiddleware)
app.include_router(router)
app.include_router(harness_router)
MOBILE_PAGE = Path(__file__).parent / "web" / "mobile.html"


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/m")


@app.get("/m", include_in_schema=False)
def mobile():
    return FileResponse(MOBILE_PAGE, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/m/login", include_in_schema=False)
def login_form():
    return auth.login_page()


@app.post("/m/login", include_in_schema=False)
def login(token: str = Form("")):
    return auth.login_response(token)


@app.get("/api/health")
def health():
    return {"ok": True}
