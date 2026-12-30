# Muse 第三阶段试跑

在 Ubuntu 24.04 的持久化目录中克隆项目，用普通服务账号从项目根目录运行。需要 Python 3.12、uv 和繁体字体。安装系统包需要管理员权限。云端试跑使用独立空库，Windows 端继续用原来的启动脚本、配置、Ego Browser 和 ComfyUI。已有前两阶段的试跑目录时保留独立配置和数据，更新代码并重新同步依赖。

```bash
sudo apt-get update
sudo apt-get install -y python3 fonts-noto-cjk tzdata
uv sync --locked --no-dev --python 3.12
test -e .env.muse || install -m 600 deploy/muse.env.example .env.muse
sh deploy/start-muse.sh --check
sh deploy/start-muse.sh
```

离线检查只在指定数据目录创建临时 SQLite 库并清理，预期显示 WAL 正常和 Noto Sans CJK TC Bold。服务前台运行，供 Muse 常驻进程托管。另开终端执行以下命令，预期返回 `{"ok":true}`。

```bash
curl -fsS http://127.0.0.1:8010/api/health
```

审批页为 `http://127.0.0.1:8010/m`。默认只监听回环地址，机器内直连通常免登录。试跑时不对外转发端口，不接入生产 API 凭据或旧数据库。只起一个实例。按 Ctrl+C 或停止托管进程即可退出。

## 只读联调

需要一个能同时执行同机 shell 和操作 Muse 浏览器的智能体。让它以相同服务账号、工作目录、环境变量运行。可以直接交给它下面这段话。

> 请阅读项目里的 `skills/muse-ecommerce/SKILL.md`，只做初次联调的妙手登录检查。执行 tasks，再执行 probe、claim，用 Muse 浏览器查看并通过 finish 交回真实结果，最后再次 probe。遇到需我验证的登录步骤就暂停。不要执行任何平台写操作。

也可以手动运行前两条命令，再由智能体接手。不要在另一个终端提前领取智能体的任务。

```sh
sh deploy/muse.sh tasks
sh deploy/muse.sh probe
```

- `tasks` 显示外部执行队列，空库应返回 `[]`。服务和命令会核对浏览器队列标识。出现不匹配时检查 `ECM_PORT`、`ECM_ENV_FILE` 与 `ECM_DATA_DIR`。
- 首次 `probe` 返回 `waiting_browser`。智能体完成网页操作后再次调用可看到 `ok` 和账号数量，或 `waiting_login` 等状态。另可指定 `probe --item-id 商品数字ID` 只读核对配置中的 Shopee 台湾店商品。
- 选品先只测试一个关键词、一页。领取海鹰页面时登记项目内的查询额度，相同任务和条件在等待或缓存期间重复 prepare 不重复扣页。未完成的页面 15 分钟后过期，成功页面缓存一天，完成整次查询后结果保存到选品任务。失败或过期重查会使用新额度。
- 服务不会自行操控 Muse 浏览器。自动履约或下架需要独立的智能体持续执行 `sh deploy/muse.sh claim --wait 30`、按指南操作并交回结果。单次执行命令不会启动常驻智能体。无智能体时，同步调用达到 `MUSE_TIMEOUT_SECONDS` 后结束，默认每步 120 秒。探测和选品可以由同一智能体分步完成。

## 商品图处理

`IMAGE_BACKEND=auto` 或省略该项时，Muse 使用 `external`，本机使用 `comfyui`。第三阶段模板显式指定 `external`。云端无需本地 GPU、ComfyUI 或模型文件。修改运行环境后重启服务。保留旧配置时检查系统环境变量是否覆盖了这个选项。

### 验证出图工具

先执行 `sh deploy/start-muse.sh --check`。离线检查会显示当前出图模式和可找到的 CLI，不消耗模型额度。若要自动出图，需要在运行命令的服务账号下安装并登录支持图片编辑的相应 CLI。智能体能在会话中出图时，也可以直接走下方的手动交图流程。

以下两条命令各自会真实调用一次所选工具，可能消耗额度。只运行准备使用的一条即可。命令使用相同的蓝色色块测试图，无需启用 Worker、提供业务凭据或启动业务服务。

```sh
sh deploy/muse.sh image-test --provider codex
sh deploy/muse.sh image-test --provider agy
```

查看返回的 `source` 和 `output`。预期成品为白色桌面上的蓝色方块，无文字。文件保存在数据目录的 `image-tests/`。测试只验证文件交接，商品保真度还需用有权编辑的商品图检查。若当前 CLI 只返回文字、不能读取参考图或不能按指定位置保存文件，请使用手动交图。

### 处理已有图片任务

1. 让智能体读 [Muse 执行指南](../skills/muse-ecommerce/SKILL.md) 和 [Harness 筛图说明](../skills/ecommerce-harness/SKILL.md)。用 `sh deploy/muse.sh tasks` 找到 `listing.images` 子任务，执行 `sh deploy/muse.sh prepare ID`。以下命令里的 ID 均为图片子任务编号。
2. 检查去重后的 `leaders`。按指南提交筛图和繁体标注，执行 `sh deploy/muse.sh submit ID < decisions.json`。干净原图由服务端缩放，舍弃图不出图。需要编辑时返回 `waiting_images` 和 `remaining_ids`，可在重启后继续。
3. 在下列两种方式中选一种，逐张交回结果。启动服务本身不会发起模型调用。每次明确执行 `render` 才会把图片和编辑要求交给指定 CLI。默认只处理一张，确认效果后可用 `--limit 3` 等参数串行处理，最多 20 张。

```sh
sh deploy/muse.sh render ID --provider codex
# 或使用 agy
sh deploy/muse.sh render ID --provider agy
```

手动交图时由智能体执行以下流程。将工具名设成实际用的 `codex` 或 `agy`，每次使用独立目录保存凭证和成品。领取返回 `null` 表示没有可领图片，不要继续生成。

```sh
umask 077
jobdir=$(mktemp -d)
sh deploy/muse.sh image-claim ID --provider codex > "$jobdir/claim.json"
# 查看领取信息，用指定工具编辑参考图，保存到 "$jobdir/result.png" 后再交回
sh deploy/muse.sh image-finish "$jobdir/result.png" < "$jobdir/claim.json"
# 仅放弃本次领取时使用下面的命令
# sh deploy/muse.sh image-release < "$jobdir/claim.json"
```

4. 再次执行 `prepare ID` 查看待处理项或用 `sh deploy/muse.sh wait ID` 查看审核状态。收到 `fallback=remove` 表示叠字不合适，下一次领取将改为去字，需重新生成。最后一张交付后自动进入 `in_review`。试跑 Worker 关闭，审核会暂停。正式审核仍使用 `config/models.toml` 中的 `image_qc`，默认依赖已登录的 Codex CLI，选择 agy 出图不会更换质检员。

### 失败和恢复

- 同一任务每次只允许领取一张，领取有效期 20 分钟，自动 CLI 单张上限 15 分钟。CLI 失败会尝试释放图片，程序中断后等待领取过期。不会自动改用另一家工具或回调旧电脑。
- 仅接受单帧 PNG、JPEG、WebP，最大 16 MiB，正方形边长不小于站点要求且不超过 4096。服务器保留原图，台湾站输出 800×800 JPEG。自动生成后上传未确认时，命令会提示 `image-recovery-*` 目录。先用 `wait` 和 `prepare` 检查状态。仍在等待且凭证有效时，用目录内的 `claim.json` 和 `result.png` 重交，不要盲目重新出图。
- 手动上传格式不合格可以在领取期内修正重交。凭证过期、计划变更或审核打回后要重新领取。完成核对后清理含领取凭证的临时目录，避免转发凭证和原始商品资料。
- 待出图状态保存在 `app.db` 的任务记录中。迁移和回退要同时保留对应的 `products/`。先处理完在途任务，再切回本地出图。只让一端操作生产库。

## 配置与数据

- 启动脚本只读取指定的配置文件，默认 `.env.muse`，文件缺失时停止。可在进程环境中设置 `ECM_ENV_FILE`、`ECM_PORT` 和 `TZ`，默认端口 8010，时区 Asia/Shanghai。环境变量优先于文件。文件每行使用 `KEY=value`，不加引号或 `export`。
- 模板的 `ECM_DATA_DIR=data/muse` 相对于项目根目录。若代码目录会被重新部署覆盖，在首次启动前改为持久卷内的绝对路径。目录内包含 `app.db`、`products/`、`haiying_usage.json` 和 `service.log`。检查并清除不需要的系统级 `DATABASE_URL` 覆盖。
- 新商品图片路径在库内相对数据目录保存。旧路径由 `ECM_LEGACY_DATA_DIR` 映射，默认模板对应原电脑的 `F:/ecommerce_management/data`。以后迁移时需保持 `products/` 子目录结构，映射不会复制文件或改写旧记录。旧版本代码无法解析新写入的相对路径，回退前保留同一时点的数据备份。
- 如需自定义字体，设置 `OVERLAY_FONT_PATH` 和 `OVERLAY_FONT_INDEX`。默认自动选择正黑體或 Noto Sans CJK TC。指定字体缺失时离线检查报错。

## 运行边界

普通启动强制关闭 Worker、企微机器人和浏览器写操作。手动 API 仍可写入，包括创建任务和提交决策。试跑期间不要调用生产发布或上架接口。选品提交后会停在待审核。无参数运行 `app.doctor` 会访问外部服务，试跑请用脚本的 `--check`。

只有 `sh deploy/start-muse.sh --live` 才会按配置决定是否启用后台。模板仍为关闭。浏览器写入还需服务和领取端同时启用 `MUSE_ALLOW_WRITES=true`。正式启用前先停旧端写入，核对未完成审批和发布记录，并分别验收查询、采购预览、实际网页登录与人工接管。不要同时启用两套生产调度。采购建单不支付，推货代和下架需回查。已提交但结果不明时先核对平台，再决定是否手动重试。

浏览器队列存放在数据目录下的 `muse-browser.db`，只允许服务账号访问。切换机器不要复制在途浏览器队列。探测与选品可以在有效期内续办，同步浏览器任务在调用进程退出后失效。生产数据切换需单独实施。

如需运行测试，在独立试跑目录中安装 Node.js 后执行 `uv sync --locked --python 3.12` 和 `uv run --locked pytest -q`。
