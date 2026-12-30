"""妙手 ERP 网页执行层。本机用 Ego Browser，Muse 通过同机智能体操作网页。

开放平台未提供的订单维度操作（1688 代发采购预览与建单、采购状态/国内快递单号同步、
提交代打包推送货代）统一经本模块调度。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from app.muse import actions, bridge

SCRIPT_PATH = Path(__file__).with_name("miaoshou_order.mjs")
MARK_RE = re.compile(r"<<<FULFILL>>>([^\r\n]+)<<<END>>>")
BROWSER_TIMEOUT = 120


@dataclass(frozen=True)
class WebResult:
    state: str
    message: str = ""
    data: dict = field(default_factory=dict)


class MiaoshouWebClient:
    """根据运行环境选择网页执行方式。"""

    def __init__(self, timeout: int = BROWSER_TIMEOUT):
        self.timeout = timeout

    def run(self, payload: dict, *, mutating: bool = False) -> WebResult:
        if bridge.enabled():
            return WebResult(**actions.miaoshou(payload))
        exe = shutil.which("ego-browser")
        if not exe:
            return WebResult("blocked", "找不到 ego-browser 命令")

        script = SCRIPT_PATH.read_text(encoding="utf-8")
        config_json = json.dumps(payload, ensure_ascii=True)
        fallback_state = "needs_check" if mutating else "retry"

        try:
            proc = subprocess.run(
                [exe, "nodejs"],
                input=script.replace("__FULFILL_CONFIG__", config_json).encode("utf-8"),
                capture_output=True,
                timeout=self.timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            msg = "妙手建单调用超时或中断，请先回查妙手与 1688 是否已成单" if mutating else "妙手网页查询超时，稍后重试"
            return WebResult(fallback_state, msg)

        output = (proc.stdout + b"\n" + proc.stderr).decode("utf-8", "replace")
        matches = MARK_RE.findall(output)
        if not matches:
            if "ego_cli bootstrap" in output.lower():
                if mutating:
                    return WebResult(
                        "blocked",
                        "无法连接 Ego Browser（ego_cli bootstrap 连接失败，脚本未启动、未执行下单；请确认 Ego Lite 已启动且当前服务进程未被降级为低完整性/沙箱运行）",
                    )
                return WebResult(
                    "retry",
                    "无法连接 Ego Browser（ego_cli bootstrap 连接失败；请确认 Ego Lite 已启动且当前服务进程未被降级为低完整性/沙箱运行）",
                )
            tail = output.strip()[-240:]
            return WebResult(fallback_state, f"妙手网页脚本未返回结构化结果：{tail}")

        try:
            reply = json.loads(matches[-1])
        except json.JSONDecodeError:
            return WebResult(fallback_state, "妙手网页返回了无法解析的 JSON")

        if not isinstance(reply, dict) or not isinstance(reply.get("state"), str):
            return WebResult(fallback_state, "妙手网页返回格式异常")

        data = reply.get("data")
        return WebResult(
            state=reply["state"],
            message=str(reply.get("message") or ""),
            data=data if isinstance(data, dict) else {},
        )

    def check_session(self, address_keyword: str, forwarder_name: str, *, keep_login_open: bool = True) -> WebResult:
        return self.run(
            {
                "action": "check_session",
                "addressKeyword": address_keyword,
                "forwarderName": forwarder_name,
                "keepLoginOpen": bool(keep_login_open),
            },
            mutating=False,
        )

    def keep_alive(self, *, keep_login_open: bool = True) -> WebResult:
        return self.run(
            {
                "action": "keep_alive",
                "keepLoginOpen": bool(keep_login_open),
            },
            mutating=False,
        )

    def preview_or_create_1688(
        self,
        *,
        order_sn: str,
        package_id: str,
        op_order_id: str,
        shop_id: int,
        items: list[dict],
        address_keyword: str,
        forwarder_name: str,
        max_cost_cny: float,
        dry_run: bool = False,
        escrow_cny: float | None = None,
        forwarder_fee_cny: float = 0.0,
        min_profit_cny: float | None = None,
    ) -> WebResult:
        return self.run(
            {
                "action": "preview_or_create_1688",
                "orderSn": order_sn,
                "packageId": str(package_id),
                "opOrderId": str(op_order_id),
                "shopId": int(shop_id),
                "items": items,
                "addressKeyword": address_keyword,
                "forwarderName": forwarder_name,
                "maxCostCny": float(max_cost_cny),
                "dryRun": bool(dry_run),
                "escrowCny": escrow_cny,
                "forwarderFeeCny": float(forwarder_fee_cny),
                "minProfitCny": min_profit_cny,
            },
            mutating=not dry_run,
        )

    def sync_purchase_status(self, order_sn: str) -> WebResult:
        return self.run({"action": "sync_purchase_status", "orderSn": order_sn}, mutating=False)

    def push_forwarder(
        self,
        *,
        order_sn: str,
        package_id: str,
        op_order_id: str,
        forwarder_name: str,
        dry_run: bool = False,
    ) -> WebResult:
        return self.run(
            {
                "action": "push_forwarder",
                "orderSn": order_sn,
                "packageId": str(package_id),
                "opOrderId": str(op_order_id),
                "forwarderName": forwarder_name,
                "dryRun": bool(dry_run),
            },
            mutating=not dry_run,
        )
