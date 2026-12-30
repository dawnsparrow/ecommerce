#!/bin/sh
# 从任意工作目录启动，留在前台供 Muse 进程管理器接管。
set -eu
umask 077
cd "$(dirname "$0")/.."
export TZ="${TZ:-Asia/Shanghai}"
export ECM_ENV_FILE="${ECM_ENV_FILE:-.env.muse}"
export BROWSER_BACKEND=muse
if [ ! -f "$ECM_ENV_FILE" ]; then
    echo "找不到 ECM_ENV_FILE 指定的 $ECM_ENV_FILE。首次启动请复制 deploy/muse.env.example 为 .env.muse" >&2
    exit 1
fi
python="${UV_PROJECT_ENVIRONMENT:-.venv}/bin/python"
if [ ! -x "$python" ]; then
    echo '请先在项目根目录运行 uv sync --locked --no-dev --python 3.12' >&2
    exit 1
fi
case "$*" in
    --check) exec "$python" -m app.doctor --offline ;;
    "")
        export WORKER_ENABLED=false WECOM_BOT_ID="" MUSE_ALLOW_WRITES=false
        echo "Muse 试跑模式，后台 Worker、企微机器人和浏览器写操作已停用，手动 API 仍可写入。" >&2
        ;;
    --live) ;;  # 明确切换后才按配置文件及环境变量启用后台服务
    *) echo '用法：sh deploy/start-muse.sh [--check|--live]' >&2; exit 2 ;;
esac
exec "$python" -m uvicorn app.main:app --host 127.0.0.1 --port "${ECM_PORT:-8010}" --workers 1
