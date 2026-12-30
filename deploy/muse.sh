#!/bin/sh
# 浏览器与外部任务队列的同机命令。不要把登录口令作为参数。
set -eu
umask 077
cd "$(dirname "$0")/.."
export TZ="${TZ:-Asia/Shanghai}"
export ECM_ENV_FILE="${ECM_ENV_FILE:-.env.muse}"
export BROWSER_BACKEND=muse
exec "${UV_PROJECT_ENVIRONMENT:-.venv}/bin/python" -m app.muse "$@"
