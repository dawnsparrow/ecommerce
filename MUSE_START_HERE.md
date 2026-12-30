# Muse 首次接管

把仓库克隆到 Ubuntu 24.04 持久化磁盘，使用普通账号。准备 uv、Python 3.12、Node.js、tzdata 和 fonts-noto-cjk。出图使用外部 Codex 或 agy，无需本机 GPU。

在独立开发副本中运行以下命令。保留已有私有设置，首次验收使用空库并清除外部数据库覆盖。

```sh
umask 077
uv sync --locked --python 3.12
.venv/bin/python deploy/handover.py test
test -e .env.muse || install -m 600 deploy/muse.env.example .env.muse
sh deploy/start-muse.sh --check
sh deploy/start-muse.sh
```

另开终端执行 `curl -fsS http://127.0.0.1:8010/api/health`。正常响应为 `{"ok":true}`。试跑时只启动一个服务实例，保留回环监听和关闭的后台任务。手动 API 仍有写入能力。

1. 先按 [部署说明](deploy/README.md) 做离线验证，再按 [浏览器指南](skills/muse-ecommerce/SKILL.md) 联调授权的只读任务。记录版本、测试、依赖及缺失权限。
2. 生产配置和数据需要通过私有渠道另行提供。按 [运行手册](docs/muse-runbook.md) 核对备份、恢复、切换及回退。未完成核对前不要开启生产写入。避免 Windows 和 Muse 同时处理同一店铺。
3. 在独立副本开发与回归。按 [任务指南](skills/ecommerce-harness/SKILL.md) 和 [巡店指南](skills/shopee-tw-ops/SKILL.md) 执行已授权工作。运行记录保存在私有目录。
