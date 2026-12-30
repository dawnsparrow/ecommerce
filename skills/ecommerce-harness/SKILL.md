---
name: ecommerce-harness
description: 使用当前项目中的智能体执行上架、选品与通用任务。AI 决策与看图由当前会话完成，通过本机项目服务提交结果和查询审核状态。
---

# 电商自动化 Harness 原生执行流程

Muse 上先读同级 `muse-ecommerce/SKILL.md`。试跑期间只处理授权的测试任务，Worker 和企微默认关闭，提交后不会自动审核。仅当 `image_backend=comfyui` 时使用下文的 ComfyUI 分批处理说明。

本项目服务默认监听 `http://127.0.0.1:8010`（本机直连免口令）。当角色在 `config/models.toml` 配为 `backend = "external"` 时，后台 `Worker` 不会反调任何外部 CLI 执行任务，而是等待当前运行中的 bot harness 主动领取并提交决策；提交后，后台 `codex` 审核员（`listing_reviewer`、`image_qc`、`selection_reviewer`）仍会自动复核，老板在企微批准后自动发布。

## 端点一览

| 用途 | 请求 |
|---|---|
| 查看待执行队列（含失败任务加 `?include_failed=true`） | `GET /api/harness/queue` |
| 幂等启动任务并准备材料（采集/认领/下载图/拉海鹰） | `POST /api/harness/tasks/{id}/prepare` |
| 按一级类目取末级类目路径 | `GET /api/harness/listings/{id}/categories?top_cids=1,2` |
| 按末级类目取必填和选填属性 | `GET /api/harness/listings/{id}/attributes?cid=111` |
| 提交当前步骤的结构化决策并进入审核 | `POST /api/harness/tasks/{id}/submit` |
| 异步等待后台 `codex` 审核完成 | `GET /api/harness/tasks/{id}/wait?timeout=120&poll_interval=2` |
| 重试失败任务 / 退回已完成任务 | `POST /api/tasks/{id}/actions`（body: `{"action":"retry","actor":"owner"}`） |

## 1. 上架一个 1688 链接（推荐并发节奏）

1. **建任务**（如果队列里已有待办上架任务则跳过）：
   `POST /api/listings`
   ```json
   {"source_url": "https://detail.1688.com/offer/1234567890.html", "platform": "shopee", "site": "TW", "goods_type": "general"}
   ```
2. **入库货源并派生子任务**：
   `POST /api/harness/tasks/{parent_id}/prepare`
   会完成妙手采集、认领草稿，并返回 `children`（含 `listing.copy` 和 `listing.images` 的任务 ID）。
3. **先做并提交文案（让后台 `codex` 并行审文案）**：
   - `POST /api/harness/tasks/{copy_id}/prepare` → 读取 `source_brief`、`title_max`、`option_name_max`、`rejection_hints`。
   - 全部用台湾繁体和当地买家说法撰写标题、描述、颜色/尺寸规格名。
   - `POST /api/harness/tasks/{copy_id}/submit`：
     ```json
     {
       "title": "範例抱枕套 純色沙發靠墊套",
       "description": "材質為亞麻混紡，觸感自然透氣。僅含枕套不含枕芯，螢幕顯示可能略有色差。",
       "color_names": {"1#米白色": "亞麻原色"},
       "size_names": {"40*40cm(示例枕套130g)": "40x40cm（不含枕芯）"},
       "note": ""
     }
     ```
   - 若返回 `422`，直接按 `detail.problems` 逐条修正后再提交，不要浪费 `codex` 审核轮次。
4. **同时处理图片（原生看图）**：
   - `POST /api/harness/tasks/{images_id}/prepare` → 下载并去重原图，返回 `leaders`（每张含本地 `preview_path`，尺寸已统一为 `image_size × image_size`）。
   - 用当前 harness 的原生看图工具逐张查看 `preview_path`（仅看 `leaders`，重复图会自动同步）。
   - 按图片实际情况提交筛图、繁体文案改写，以及 `overlay` 模式下每行文字的归一化坐标 `[左, 上, 右, 下]`（0~1）与 `#RRGGBB` 颜色：
     ```json
     {
       "images": [
         {
           "id": 101,
           "screen": {
             "is_product": true,
             "kind": "卖点图",
             "has_watermark": true,
             "watermarks": ["某某有限公司"],
             "captions": ["高品质隐形拉链"],
             "on_product_texts": [],
             "summary": "灰色抱枕细节特写"
           },
           "captions": {"高品质隐形拉链": "質感隱形拉鍊"},
           "lines": [{"text": "高品质隐形拉链", "box": [0.1, 0.78, 0.9, 0.88], "color": "#FFFFFF"}],
           "mode": "overlay"
         },
         {
           "id": 102,
           "screen": {"is_product": false, "kind": "工厂图", "has_watermark": false, "watermarks": [], "captions": [], "on_product_texts": [], "summary": "车间照片"},
           "action": "drop"
         }
       ],
       "batch_limit": 2,
       "note": ""
     }
     ```
   - 当 `image_backend=external` 时，首次提交全部筛图决定，看到 `waiting_images` 后按 Muse 指南交图。外部出图数量由 `render --limit` 控制，空提交不会启动出图。
   - 当 `image_backend=comfyui` 时，若传了 `batch_limit` 且返回 `submitted: false`、`remaining_ids` 非空，可继续发 `{"images": [], "batch_limit": 2}` 分批跑完 ComfyUI。
   - 若某张图没有把握精准贴字或上次 `overlay` 失败，可直接设 `"mode": "remove"`（纯去字去水印）。
   - 至少保留一张主图（`role == "main"` 且 `action != "drop"`），否则会在调用 ComfyUI 前返回 `422`。
5. **等待两个子任务审核结果并处理打回**：
   - 分别调用 `GET /api/harness/tasks/{copy_id}/wait` 和 `GET /api/harness/tasks/{images_id}/wait`。
   - 若 `done_waiting: false`（仍在 `in_review`），继续调用 `wait`。
   - 若返回 `in_progress`（被打回）：
     - 文案：查看 `latest_review.content`，重调 `prepare` / `submit`。
     - 图片：查看 `rejected_images`（含 `qc` 与 `preview_path` / `out_path`），**只需在 `images` 里传被打回的那几张**修正（如 `"mode": "remove"` 或调整 `lines` / `"action": "drop"`），其他已通过的图片不会重跑。
   - 若 `escalated`（达到打回上限），停止自动重试，回报老板处理。
6. **组装父任务并提交草稿审核**：
   - 两个子任务都 `done` 后，调用 `POST /api/harness/tasks/{parent_id}/prepare`，得到 `stage: "ready_to_assemble"`、`source_brief`、`copy_data` 和 `top_categories`。
   - 选 1~2 个一级类目，调用 `GET /api/harness/listings/{parent_id}/categories?top_cids=1,2`，从返回的末级路径里选最贴切的一个 `cid`（尽量不选“其他”）。
   - 调用 `GET /api/harness/listings/{parent_id}/attributes?cid={cid}` 获取必填、全球必填和有选项的选填属性。
   - **重点检查 `必填: true` 和 `全球必填: true` 两类属性**：对 `全球必填: true` 且 `可自填: true` 的属性（如 `100942 Dimension (L x W x H)`），若 `source_brief` 没写尺寸，应查看 `prepare` 返回的 `passed_images`（尤其是尺寸图）读取长×宽×高后通过 `text` 填入；仅对明显不适用的异国认证字段（如巴西 `Registration ID`）留空。
   - 调用 `POST /api/harness/tasks/{parent_id}/submit`：
     ```json
     {
       "cid": 101148,
       "attributes": {
         "100134": {"valueIds": [1823], "text": ""}
       },
       "note": ""
     }
     ```
   - 后端会自动定价、上传通过质检的图片到 OSS、写入台湾站和全球站妙手草稿并回读出货设置，然后转入 `in_review`。
7. **等待上架审核通过**：
   - 调用 `GET /api/harness/tasks/{parent_id}/wait`。
   - 若通过，状态变为 `awaiting_approval`，后台企微机器人会自动推送审批卡片。若被打回，按 `latest_review.content` 重选类目/属性再提交。

## 2. 选品任务（`selection`）

在 Muse 遇到 `stage=waiting_browser` 时，按浏览器指南完成当前页后重新 prepare，直至 `ready`。不要提前提交或重复查页。

1. `POST /api/harness/tasks/{id}/prepare`：自动拉取并缓存海鹰市场数据（重调不重复耗页数额度），返回 `rules`、`max_candidates`、`fresh`。
2. 依据 `rules` 从 `fresh` 列表中筛出候选（只用 `fresh` 里存在的 `id`）。
3. `POST /api/harness/tasks/{id}/submit`：
   ```json
   {
     "picks": [
       {
         "id": "商品ID",
         "reason": "引用月销、价格等数据说明理由",
         "risks": "侵权/重量/季节性风险",
         "keywords_1688": "简体中文搜同款关键词",
         "est_weight_g": 220,
         "bundle": ""
       }
     ],
     "summary": "两三句话的整体市场判断",
     "note": ""
   }
   ```
4. 调用 `GET /api/harness/tasks/{id}/wait` 等待 `selection_reviewer` 审核。

## 3. 通用任务（`general` 及其他）

1. `POST /api/harness/tasks/{id}/prepare`：读取 `dossier`、`role_prompt`、`memories` 与 `recent_feedback`。
2. `POST /api/harness/tasks/{id}/submit`：`{"deliverable": "完整交付物正文", "note": ""}`。
3. 如有审核人，调用 `GET /api/harness/tasks/{id}/wait`。

## 约束与边界

- 永远不要绕过老板审批直接调用发布或下架接口。
- 提交前认真核对 `422` 返回的校验信息，修正后重交；遇到 `502`（妙手/海鹰/网络异常）或 `failed` 状态应如实汇报。
- 收到老板打回（任务回到 `in_progress`）时，优先按 `rejection_hints` 和 `recent_feedback` 逐条修改。
