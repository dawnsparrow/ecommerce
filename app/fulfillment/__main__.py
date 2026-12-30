"""自动下单与履约命令行入口（供外部定时 bot 或人工排查调用）。

用法：
  python -m app.fulfillment run [--dry-run] [--order-sn <SN>] [--no-sync]
  python -m app.fulfillment status [--check-web] [--limit 50]
  python -m app.fulfillment keepalive [--no-notify]
"""
from __future__ import annotations

import argparse
import json
import sys
from contextlib import contextmanager
from datetime import datetime

from app.channels.miaoshou.client import MiaoshouClient
from app.db import init_db, session_scope
from app.fulfillment import matcher
from app.fulfillment.miaoshou_web import MiaoshouWebClient
from app.fulfillment.pipeline import keepalive_miaoshou_session, list_fulfillment_orders, run_fulfillment_cycle


def _json_default(obj):
    if isinstance(obj, datetime):
        return obj.isoformat()
    if hasattr(obj, "__table__"):
        return {col.name: getattr(obj, col.name) for col in obj.__table__.columns if col.name != "raw"}
    return str(obj)


@contextmanager
def _open_session(session_factory):
    if session_factory is None:
        init_db()
        with session_scope() as session:
            yield session
        return
    with session_factory() as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.fulfillment", description="Shopee TW 自动采购与履约 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="同步订单并推进一轮自动履约")
    run_p.add_argument("--dry-run", action="store_true", help="仅做只读匹配和预览，不写库也不下单")
    run_p.add_argument("--order-sn", default=None, help="只处理指定平台订单号")
    run_p.add_argument("--no-sync", action="store_true", help="跳过妙手拉单，直接处理本地库内订单")

    status_p = sub.add_parser("status", help="查看当前订单履约状态")
    status_p.add_argument("--check-web", action="store_true", help="同时检查妙手网页会话、1688 账号和货代绑定")
    status_p.add_argument("--limit", type=int, default=50, help="返回最近订单数上限")

    ka_p = sub.add_parser("keepalive", help="对妙手 ERP 网页会话做一次只读保活")
    ka_p.add_argument("--no-notify", action="store_true", help="不发送企微提醒")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    session_factory=None,
    client: MiaoshouClient | None = None,
    web: MiaoshouWebClient | None = None,
) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            with _open_session(session_factory) as session:
                result = run_fulfillment_cycle(
                    session,
                    sync=not args.no_sync,
                    dry_run=bool(args.dry_run),
                    order_sn=args.order_sn,
                    client=client,
                    web=web,
                )
        elif args.command == "status":
            with _open_session(session_factory) as session:
                orders = list_fulfillment_orders(session, limit=args.limit)
            result = {"orders": orders}
            if args.check_web:
                cfg = matcher.load_fulfillment_config("shopee_tw")
                web_client = web or MiaoshouWebClient()
                res = web_client.check_session(
                    str(cfg.get("forwarder_address_keyword") or ""),
                    str(cfg.get("forwarder_name") or ""),
                )
                result["web_session"] = {"state": res.state, "message": res.message, "data": res.data}
        elif args.command == "keepalive":
            with _open_session(session_factory) as session:
                result = keepalive_miaoshou_session(session, notify=not args.no_notify, web=web)
        else:
            raise ValueError(f"未知子命令：{args.command}")

        print(json.dumps(result, ensure_ascii=False, indent=2, default=_json_default))
        return 0
    except Exception as exc:
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
