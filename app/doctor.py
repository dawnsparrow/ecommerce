"""外部依赖连通性自检。

    uv run python -m app.doctor --offline  # 检查本地存储、字体和出图模式
    uv run python -m app.doctor          # 外部服务检查，含测试消息
    uv run python -m app.doctor --full   # ComfyUI 模式下额外跑一次本地出图
"""
from __future__ import annotations

from contextlib import closing
import sqlite3
import struct
import sys
import tempfile
import time
import zlib
from pathlib import Path

import httpx

from app.config import get_settings


def check_storage() -> str:
    """在同一挂载点测试写入与 WAL，不打开业务库。"""
    from app.config import DATA_DIR

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=DATA_DIR, prefix=".check-") as tmp:
        with closing(sqlite3.connect(Path(tmp) / "probe.db")) as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("当前数据目录不支持 SQLite WAL")
            db.execute("CREATE TABLE probe (n INTEGER)")
            db.execute("INSERT INTO probe VALUES (1)")
            db.commit()
    return f"{DATA_DIR} 可写，SQLite WAL 正常"


def check_font() -> str:
    from app.listing.overlay import load_font

    return " ".join(load_font(24).getname())


def tiny_png(rgb: tuple[int, int, int] = (255, 0, 0), size: int = 64) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    raw = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def check_miaoshou() -> str:
    from app.channels.miaoshou.client import MiaoshouClient

    shops = MiaoshouClient().get_shop_list("shopee", "TW")
    return f"Shopee 台湾店铺 {len(shops)} 个"


def check_oss() -> str:
    from app.storage import oss

    key = f"_ping/doctor-{int(time.time())}.png"
    oss.put_bytes(key, tiny_png(), "image/png")
    try:
        resp = httpx.get(oss.signed_url(key, 300), timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(f"签名链接读取失败：{resp.status_code}")
    finally:
        oss.delete(key)
    return "上传、签名链接读取、删除均正常"


def _uses_deepseek() -> bool:
    from app.agents.roles import ROLES
    from app.llm import router

    return any(
        router.spec_for(r.key).backend == "api" and router.spec_for(r.key).provider == "deepseek"
        for r in ROLES.values()
        if not r.human and r.enabled
    )


def check_deepseek_text() -> str:
    if not _uses_deepseek():
        return "未配置 DeepSeek 角色（已跳过）"
    from app.llm.deepseek import DeepSeek

    reply = DeepSeek().chat_json([{"role": "user", "content": '只输出 json：{"ok": true}'}])
    if reply.get("ok") is not True:
        raise RuntimeError(f"返回内容不符合预期：{reply}")
    return f"模型 {get_settings().deepseek_text_model}，JSON 输出正常"


def check_deepseek_vision() -> str:
    if not _uses_deepseek():
        return "未配置 DeepSeek 角色（已跳过）"
    from app.llm.deepseek import DeepSeek

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "red.png"
        path.write_bytes(tiny_png((255, 0, 0)))
        answer = DeepSeek().vision("这张图是什么颜色？只回答一个字。", [path])
    if "红" not in answer:
        raise RuntimeError(f"看图结果不对：{answer[:80]}")
    return f"模型 {get_settings().deepseek_vision_model}，识别纯色图正确"


def check_role_models() -> str:
    """config/models.toml 里用到的每一种 agent 配置各调用一次（消耗少量订阅额度）。"""
    from app.agents.roles import ROLES
    from app.llm import router
    from app.llm.deepseek import parse_json

    used: dict = {}
    for role in ROLES.values():
        if not role.human:
            used.setdefault(router.spec_for(role.key), []).append(role.name)
    results, failed = [], False
    for spec, names in used.items():
        if spec.backend != "agent":
            continue
        try:
            started = time.time()
            model = router.model_for(next(k for k, r in ROLES.items() if r.name == names[0]))
            reply = parse_json(model.chat([{"role": "user", "content": '只输出 json：{"ok": true}'}], json_mode=True))
            if reply.get("ok") is not True:
                raise RuntimeError(f"返回内容不符合预期：{reply}")
            results.append(f"{spec.label} 正常（{time.time() - started:.0f} 秒；{'、'.join(names)}）")
        except Exception as exc:
            failed = True
            results.append(f"{spec.label} 失败（{'、'.join(names)}）：{str(exc)[:200]}")
    if failed:
        raise RuntimeError("；".join(results))
    return "；".join(results) or "没有需要后台调用的 agent 角色"


def check_comfyui(full: bool) -> str:
    from app.llm.comfyui import EDIT_WORKFLOW, T2I_WORKFLOW, ComfyUI

    comfy = ComfyUI()
    if not comfy.is_up():
        raise RuntimeError("ComfyUI 未连接，请检查服务和 COMFYUI_BASE_URL")
    for name in (EDIT_WORKFLOW, T2I_WORKFLOW):
        comfy._load(name)
    if not full:
        return "服务在线，两个电商工作流文件存在（未实际出图，加 --full 测试）"
    started = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "src.png"
        src.write_bytes(tiny_png((40, 90, 200), 256))
        out = comfy.edit_image("Place this blue square on a white table. No text.", [src], resolution=512, out_dir=Path(tmp))
        size = out[0].stat().st_size
    return f"图像编辑工作流出图成功（{size // 1024} KB，用时 {time.time() - started:.0f} 秒）"


def check_image_backend() -> str:
    from shutil import which

    if get_settings().image_engine == "comfyui":
        return "本地 ComfyUI"
    tools = "、".join(name for name in ("codex", "agy") if which(name))
    return f"外部交图，检测到 CLI {tools or '无，可用智能体手动交图'}，未验证登录与出图权限"


def check_wecom() -> str:
    from app.notify import wecom

    s = get_settings()
    if not s.wecom_webhook_shopee and not s.wecom_webhook_tiktok:
        return "未配置 WECOM_WEBHOOK_SHOPEE / WECOM_WEBHOOK_TIKTOK，提醒只写日志"
    results = []
    for platform, url in (("shopee", s.wecom_webhook_shopee), ("tiktok", s.wecom_webhook_tiktok)):
        if not url:
            results.append(f"{platform} 未单独配置（暂用另一个群）")
        elif wecom.send_text(f"连通测试：{platform} 群的提醒已接通。", platform):
            results.append(f"{platform} 测试消息已发送")
        else:
            raise RuntimeError(f"{platform} 群发送失败，检查 Webhook 地址")
    return "；".join(results)


def main() -> int:
    full = "--full" in sys.argv
    checks = [("数据目录", check_storage), ("繁体中文字体", check_font),
              ("出图模式", check_image_backend)] if "--offline" in sys.argv else [
        ("妙手开放接口", check_miaoshou),
        ("阿里云 OSS", check_oss),
        ("DeepSeek 文本", check_deepseek_text),
        ("DeepSeek 看图", check_deepseek_vision),
        ("各角色的 agent 模型", check_role_models),
        ("本地 ComfyUI", lambda: check_comfyui(full)) if get_settings().image_engine == "comfyui"
        else ("出图模式", check_image_backend),
        ("企业微信提醒", check_wecom),
    ]
    failed = 0
    for name, fn in checks:
        try:
            print(f"[通过] {name}：{fn()}")
        except Exception as exc:
            failed += 1
            print(f"[失败] {name}：{type(exc).__name__}: {str(exc)[:300]}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
