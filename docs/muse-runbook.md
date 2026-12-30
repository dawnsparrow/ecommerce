# Muse 长期运行、开发与回退

## 目录和职责

在 Muse 持久化磁盘上分别存放版本目录、配置、业务数据和私有备份。以下以 Linux 普通服务账号的主目录为例。数据库、密钥、日志不要放进待发布的源码目录。

| 位置 | 内容 |
|---|---|
| `~/ecm/releases/<版本>/` | 本次解压的项目、独立虚拟环境、可回退旧版本 |
| `~/ecm/work/` | 开发副本和私有 Git 仓库。试跑通过后再发布为新版本 |
| `~/ecm/private/` | 权限 600 的配置文件和切换清单 |
| `~/ecm/state/rehearsal/`、`~/ecm/state/live-<日期>/` | 隔离的试跑数据与已恢复的正式数据 |
| `~/ecm/backups/` | 私有快照，另保留一份独立于这台机器的受控备份 |

服务进程使用指定的 `ECM_ENV_FILE`，相对路径以项目根目录为基准。建议应用、网页执行端和出图命令统一使用同一账号、环境文件、端口、时区和版本。检查进程环境里的 `DATABASE_URL`、`ECM_DATA_DIR` 等覆盖值。不要直接把整个 Windows `.env` 复制到 Linux。

## 迁移前联调

先按 [首次接管](../MUSE_START_HERE.md) 用空库验收。Web 服务保持单实例，交给 Muse 的后台进程托管，记录工作目录、启动命令、环境和日志位置。先测试停止、重启及只读访问。只在本机回环地址访问，审批页 `/m`，接口说明 `/docs`。不能直接把免登录的本机入口转发到公网。

| 组件 | 运行方式与验收 |
|---|---|
| Web 服务 | 前台进程 `sh deploy/start-muse.sh`。检查 `/api/health`、`/api/harness/muse` 和 `sh deploy/muse.sh tasks`。试跑强制关闭 Worker、企微机器人及浏览器写操作，部分手动 API 仍会写入 |
| 浏览器智能体 | 读 [Muse 技能](../skills/muse-ecommerce/SKILL.md)，先探测登录。生产时由一个智能体持续领取、执行并交回任务。只有轮询脚本无法实际操作网页 |
| 外部执行角色 | 按 [任务执行指南](../skills/ecommerce-harness/SKILL.md) 查 tasks、prepare 和 submit。注意上架准备可能采集、认领，组装会写妙手草稿。试跑不得用真实上架任务做探测 |
| 出图与质检 | 参见 [出图说明](../deploy/README.md#商品图处理)。明确指定出图工具，先验证图片权限和保真度。图像质检、文案和选品复核由 `config/models.toml` 的审核角色负责，仍需实际验证 Codex CLI 的登录和模型权限 |
| 日常运营 | 按 [运营指南](../skills/shopee-tw-ops/SKILL.md) 做只读诊断并记录。长期日巡和周报需要 Muse 另行安排运行，避免重复调度 |
| 内部 Worker 和企微 | Worker 推进审核、完成回调和到期作业。企微机器人、Webhook 独立配置。只在正式验收及切换后逐项启用 |

## 业务数据切换

**保持 Windows 正常运营直到切换窗口。** 若需要提前演练，使用独立测试数据；不要在两端同时放行生产写入。

1. 盘点并停用旧端 Worker、企微连接、网页智能体、出图和外部计划任务。等待在途写操作结束。对状态不明的发布、采购、推送和下架，到平台核实并记录结果。确认应用已停写后再做最终快照。
2. 在 Windows 项目根目录运行下列 PowerShell 示例。先确认实际数据目录确为 `data`，以及 Python 3.12 或更高版本可用。目标位置需有足够空间。名称重复时工具会拒绝覆盖。

```powershell
$python = '.\.venv\Scripts\python.exe'
New-Item -ItemType Directory -Force -Path .\backups | Out-Null
& $python deploy/snapshot.py audit data
& $python deploy/snapshot.py create data .\backups\business-cutover.zip
Get-FileHash -Algorithm SHA256 .\backups\business-cutover.zip
```

3. 单独通过私有渠道传输业务快照，核对两端 SHA-256。快照是未加密的 ZIP，含历史订单、记录和图片，不要放入 Git 或交接包。工具用 SQLite 备份接口生成一致的数据库副本，包含 `app.db`、`products/` 的 JPG、JPEG、PNG、WebP、`haiying_usage.json` 和 `ops-changes/`、`operations/` 的 JSON、Markdown、CSV。浏览器会话、在途浏览器队列、密钥、日志、图片临时回执和其他未列出文件不在快照内。若发现独立产出物路径或缺图，先排查再导出。数据库和文件仍需在同一停写窗口导出。
4. 在 Muse 项目根目录执行。替换示例日期和实际路径。恢复目标必须是全新目录，工具逐文件核验摘要、检查 SQLite 和图片引用并比对任务统计。

```sh
umask 077
mkdir -p "$HOME/ecm/private" "$HOME/ecm/state" "$HOME/ecm/backups"
archive="$HOME/ecm/backups/business-cutover.zip"
dest="$HOME/ecm/state/live-$(date +%Y%m%d)"
sha256sum "$archive"
.venv/bin/python deploy/snapshot.py restore "$archive" "$dest"
.venv/bin/python deploy/snapshot.py audit "$dest"
export ECM_ENV_FILE="$HOME/ecm/private/live.env"
test -e "$ECM_ENV_FILE" || install -m 600 deploy/muse-live.env.example "$ECM_ENV_FILE"
```

5. 在私有设置中把 `ECM_DATA_DIR` 填为上面 `dest` 的实际绝对路径，文件中不展开 shell 变量。历史绝对路径默认来自 `F:/ecommerce_management/data`。如旧根目录不同，导出和检查时传入 `--legacy 旧根目录`，并相应设置 `ECM_LEGACY_DATA_DIR`。按需单独配置妙手、OSS、模型、访问口令和企微。先不配置通知和自动化。先以 `sh deploy/start-muse.sh --check`、`sh deploy/start-muse.sh` 核对手动试跑。比较两端表计数、任务 ID、图片抽样、审批、采购单、货代、海鹰当日用量及外部平台实况。
6. 核对 `unprocessed_listings`、`publish_errors`、`delist_states`、`pending_images` 及 `fulfillment_states`。不要清掉旧审批、在途任务或发布回调标记。确认未被执行的任务确实需要继续。先确认网页智能体、审核账号和通知渠道可用，再按批准范围切换到 `sh deploy/start-muse.sh --live`。保持一个服务进程，停止无参数试跑实例后再切换，避免并发。
7. `--live` 只按配置启动。默认模板的定时任务和 Worker 都关闭。启用 Worker 前确认已批准发布记录，因为它会补跑到期任务，并推进完成后的回调。即使定时分钟数全为零也可能发布商品。开启 `MUSE_ALLOW_WRITES` 会放行网页写操作并允许履约推进，示例配置默认关闭自动采购、申请运单和推货代。需核对实际订单及货代后再放行。逐项确认首轮结果，监控 `/api/jobs`、审批队列、`service.log`、磁盘及内存。不要在生产环境直接运行无参数的 `app.doctor` 做日常探活。

## 日常备份与回退

- 建议每次发布前和每日业务低峰做快照，定期恢复到独立目录演练。使用 `deploy/snapshot.py create 数据目录 新文件.zip`，按实际情况安排停写。备份需单独保存版本号、依赖锁文件及配置版本，密钥只留在私有存储。备份任务不会自动安装。
- 出现异常先暂停相关智能体、后台和生产写入，保存现场快照并核对平台记录。只回退应用时确认旧版本兼容当前表结构及相对图片路径。未发生新业务写入时可恢复同一时点的版本和快照。
- 云端已有新订单、审批或发布时，不要用旧 Windows 库直接接管。先从已停写的云端导出最新状态，核对平台动作和差异，恢复至 Windows 新目录，重新确认 `ECM_DATA_DIR`、历史路径映射和本地凭据，再只启用一端。恢复数据不会撤销已发生的外部操作。

## 后续开发

- 公开代码库只提交源码、空模板与合成样例。业务快照、运营记录、密钥、真实配置及供应商资料另行私有保存。
- 阅读 [源码索引](../README.md)。历史设计文档可能早于当前代码，涉及状态流转优先核对 `app/tasks/state.py`、`app/agents/engine.py` 及对应测试。接口文档、价格和站点政策需核对当前版本。
- 在独立开发副本执行 `uv sync --locked --python 3.12` 和 `.venv/bin/python deploy/handover.py test`。测试命令单独设置临时配置和数据目录。Windows 可使用项目虚拟环境的 Python 运行同一脚本。本地入口 `启动服务.bat` 默认使用项目内虚拟环境，换机器时可直接用 `uv run --locked uvicorn app.main:app --port 8010` 并核对 Worker 配置。
- 留存改动原因、文件、验证结果、数据迁移和回退步骤。用 `python3 deploy/handover.py pack dist/ecm-新版本.zip` 生成新交接包。检查文件清单和敏感信息后再分发。新增目录或扩展名时同时维护打包范围。原 `SHA256SUMS` 仅用于核对初始交接版本，开发后应基于新包重新验证。
