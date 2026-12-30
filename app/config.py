"""默认读取项目根目录的 .env。ECM_ENV_FILE 可指定独立配置，系统环境变量优先。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PureWindowsPath

ROOT = Path(__file__).resolve().parent.parent


def project_path(value: str) -> Path:
    """配置中的相对路径以项目根目录为准，与服务启动目录无关。"""
    if os.name != "nt" and PureWindowsPath(value).drive:
        raise ValueError("当前系统不能使用 Windows 盘符或共享路径，请改用本机路径")
    return (ROOT / Path(value).expanduser()).resolve()


def read_env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    return env


@dataclass(frozen=True)
class Settings:
    miaoshou_app_key: str = ""
    miaoshou_app_secret: str = ""
    miaoshou_sub_account_id: str = ""
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_text_model: str = "deepseek-flash"
    deepseek_vision_model: str = "deepseek-flash"
    oss_access_key_id: str = ""
    oss_access_key_secret: str = ""
    oss_endpoint: str = ""
    oss_bucket: str = ""
    comfyui_base_url: str = "http://127.0.0.1:8188"
    image_backend: str = "auto"
    comfyui_workflow_dir: str = "F:/MiniMaxH3/api_workflows" if os.name == "nt" else "api_workflows"
    overlay_font_path: str = ""
    overlay_font_index: int | None = None
    ecm_data_dir: str = "data"
    ecm_legacy_data_dir: str = ""
    haiying_username: str = ""
    haiying_password: str = ""
    haiying_daily_pages: float = 30.0  # 海鹰每天最多查多少页（每页 20 条）
    browser_backend: str = "ego"
    muse_allow_writes: bool = False
    muse_timeout_seconds: float = 120
    wecom_webhook_shopee: str = ""
    wecom_webhook_tiktok: str = ""
    wecom_bot_id: str = ""
    wecom_bot_secret: str = ""
    wecom_bot_chat_id: str = ""
    wecom_bot_approver_ids: str = ""
    app_access_token: str = ""  # 非本机访问时要输入的口令
    public_base_url: str = ""  # 手机访问的地址（内网穿透后的地址），用于提醒里的链接
    database_url: str = ""
    worker_enabled: bool = True
    worker_interval_seconds: float = 5.0
    order_sync_minutes: float = 30.0  # 多久从妙手同步一次订单；0 表示不同步
    fulfillment_tick_minutes: float = 30.0  # 多久推进一次自动采购与履约；0 表示停用
    miaoshou_keepalive_minutes: float = 20.0  # 多久对妙手网页会话做一次只读保活；0 表示停用
    approved_delist_minutes: float = 60.0  # 多久执行一次已批准的 Shopee 台湾店下架任务；0 表示停用
    approved_delist_batch_limit: int = 10  # 每轮最多处理多少条已批准的下架任务
    shopee_delist_browser_profile: str = ""  # Shopee 下架脚本固定使用的 Ego Profile；留空用 business.toml，再回落 Profile 1

    def __post_init__(self):
        if self.image_backend not in {"auto", "comfyui", "external"}:
            raise ValueError("IMAGE_BACKEND 只能是 auto、comfyui 或 external")
        if self.browser_backend not in {"ego", "muse"}:
            raise ValueError("BROWSER_BACKEND 只能是 ego 或 muse")
        if not 0 < self.muse_timeout_seconds <= 120:
            raise ValueError("MUSE_TIMEOUT_SECONDS 必须大于 0 且不超过 120 秒")
        if self.browser_backend == "muse" and self.muse_allow_writes and self.muse_timeout_seconds <= 5:
            raise ValueError("允许写操作时必须保留最后 5 秒用于回传结果，请调大 MUSE_TIMEOUT_SECONDS")

    @property
    def image_engine(self) -> str:
        if self.image_backend == "auto":
            return "external" if self.browser_backend == "muse" else "comfyui"
        return self.image_backend

    @property
    def db_url(self) -> str:
        return self.database_url or f"sqlite:///{(project_path(self.ecm_data_dir) / 'app.db').as_posix()}"


@lru_cache
def get_settings() -> Settings:
    custom = os.environ.get("ECM_ENV_FILE")
    path = project_path(custom) if custom else ROOT / ".env"
    if custom and not path.is_file():
        raise FileNotFoundError(f"找不到 ECM_ENV_FILE 指定的配置文件：{path}")
    raw = {**read_env_file(path), **os.environ}
    values = {}
    for name, field in Settings.__dataclass_fields__.items():
        text = raw.get(name.upper(), "")
        if text == "":
            continue
        if field.type == "bool":
            values[name] = text.lower() in ("1", "true", "yes", "on")
        elif field.type in ("int", "int | None"):
            values[name] = int(text)
        elif field.type == "float":
            values[name] = float(text)
        else:
            values[name] = text
    return Settings(**values)


# 与数据库引擎、日志和海鹰配额文件一样，目录在进程启动时确定。
DATA_DIR = project_path(get_settings().ecm_data_dir)
LEGACY_DATA_DIR = get_settings().ecm_legacy_data_dir
