# 跨境电商管理系统

面向 Shopee 台湾站，串联选品、商品上架、图片处理、审批、订单同步、采购履约和经营巡检。后端使用 FastAPI、SQLAlchemy 和 SQLite。支持 Windows 本地运行和 Ubuntu 上的 Muse 浏览器与外部出图。

**此仓库只提供代码和示例。** 不含登录凭据、店铺经营配置、在途任务、业务库、商品素材、运营报告或备份。测试中的店铺、订单和商品标识仅用于模拟。示例定价、物流和货代参数不能直接用于经营。

## 本地试跑

准备 Python 3.12、uv 和 Node.js。Node.js 用于浏览器脚本及相关测试。Windows 在项目根目录运行 PowerShell 命令。

```powershell
uv sync --locked --python 3.12
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
uv run --locked python deploy/handover.py test
uv run --locked uvicorn app.main:app --host 127.0.0.1 --port 8010
```

也可在准备好配置后运行 `启动服务.bat`。本机打开 [服务检查](http://127.0.0.1:8010/api/health)、[审批页面](http://127.0.0.1:8010/m) 或 [接口文档](http://127.0.0.1:8010/docs)。本机直连可能免登录，请保持回环监听。Windows 网页自动化和本地出图另需 Ego Browser、ComfyUI 及对应工作流。

## 运行配置

- Windows 使用本机 `.env`。Muse 从 [首次接管](MUSE_START_HERE.md) 开始，使用独立的 `.env.muse` 和数据目录。两端都要检查系统环境变量覆盖。
- `config/` 下的三个 `*.example.toml` 用于演示。首次配置时分别复制为同目录下的 `business.toml`、`selection.toml` 和 `models.toml`，已有文件请保留。应用启动时优先选择对应私有文件，缺失时读取示例。创建文件后重启服务。
- 上线前核对店铺、地址、定价公式、物流、采购限额、审核角色和浏览器登录。示例关闭自动采购、申请运单及推送货代。空白工作簿仅用于演示，实际导入前请核对平台模板。
- 试跑不接入真实账号。将密钥、真实配置、快照及报表放在私有存储。不要把业务数据添加到 Git、Issue 或公开日志。

## 项目导航

| 目录 | 主要功能 |
| --- | --- |
| `app/api`、`app/tasks`、`app/agents` | API、任务状态、执行与审核 |
| `app/selection`、`app/listing`、`app/pricing.py` | 选品、组装草稿、发布与定价 |
| `app/orders`、`app/fulfillment`、`app/finance` | 订单同步、履约与利润核算 |
| `app/muse`、`app/harness`、`app/llm` | 浏览器队列、外部智能体、模型调用 |
| `app/operations`、`app/notify` | 运营巡检、下架、企业微信通知 |
| `deploy`、`tests`、`skills` | 部署工具、回归测试和智能体指南 |

详见 [Muse 部署](deploy/README.md)、[长期运行和回退](docs/muse-runbook.md) 和 [开发约定](AGENTS.md)。
