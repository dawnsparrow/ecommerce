"""Muse 同机智能体入口。结果只从标准输入读取，不要求智能体查看 .env。"""
import argparse
import json
import os
import sqlite3
import sys

import httpx

from app.muse import bridge

IMAGE_COMMANDS = {"image-claim", "image-finish", "image-release", "render", "image-test"}


def _input():
    raw = sys.stdin.read(256 * 1024 + 1)
    if len(raw) > 256 * 1024:
        raise ValueError("输入超过 262144 个字符")
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ValueError("需要一个 JSON 对象")
    return body


def _harness(args):
    port = int(os.environ.get("ECM_PORT", "8010"))
    with httpx.Client(base_url=f"http://127.0.0.1:{port}/api/harness/", trust_env=False, timeout=180) as client:
        info = client.get("muse")
        if not info.is_success or info.json().get("queue_id") != bridge.queue_id():
            raise ValueError("当前服务与本机 Muse 队列不一致，请检查端口和数据目录")
        if args.cmd in IMAGE_COMMANDS:
            from app.muse import render

            return render.run(client, args, _input() if args.cmd in {"image-finish", "image-release"} else None)
        if args.cmd == "tasks":
            response = client.get("queue")
        else:
            path = f"tasks/{args.task_id}/{args.cmd}"
            if args.cmd == "wait":
                response = client.get(path, params={"timeout": 0})
            else:
                queue = client.get("queue")
                queue.raise_for_status()
                if not any(t["id"] == args.task_id for t in queue.json()):
                    raise ValueError("任务不在外部执行队列")
                response = client.post(path, json=_input() if args.cmd == "submit" else None)
        if response.is_error:
            raise ValueError(f"任务接口 HTTP {response.status_code}：{response.json().get('detail', '')}")
        return response.json()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Muse 浏览器与电商任务")
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("probe", help="检查妙手登录或 Shopee 商品").add_argument("--item-id")
    commands.add_parser("verify", help="写操作前从 stdin 接收 id 和 lease 并核验一次")
    commands.add_parser("claim", help="领取一个浏览器任务").add_argument("--wait", type=int, default=0, choices=range(61), metavar="0..60")
    commands.add_parser("finish", help="从 stdin 提交一次浏览器任务结果")
    commands.add_parser("tasks", help="列出外部执行队列")
    for name, help_text in (("image-claim", "领取一张待编辑的图片"), ("render", "用指定 CLI 逐张出图并交回"),
                            ("image-test", "用合成图片实测指定 CLI，会消耗出图额度")):
        cmd = commands.add_parser(name, help=help_text)
        if name != "image-test":
            cmd.add_argument("task_id", type=int)
        cmd.add_argument("--provider", required=True, choices=("codex", "agy"))
        if name == "render":
            cmd.add_argument("--limit", type=int, choices=range(1, 21), default=1, metavar="1..20")
    commands.add_parser("image-finish", help="从 stdin 读取领取记录并上传成品").add_argument("file")
    commands.add_parser("image-release", help="从 stdin 读取领取记录并放弃本次领取")
    for name in ("prepare", "submit", "wait"):
        commands.add_parser(name).add_argument("task_id", type=int)
    args = parser.parse_args(argv)
    try:
        if not bridge.enabled():
            raise ValueError("请使用 Muse 独立配置运行")
        if args.cmd == "image-test":
            from app.muse import render

            result = render.sample(args.provider)
        elif args.cmd == "probe":
            result = bridge.probe(args.item_id)
        elif args.cmd == "claim":
            result = bridge.claim(args.wait)
        elif args.cmd in {"finish", "verify"}:
            body = _input()
            job_id, lease = body.pop("id", None), body.pop("lease", None)
            if not isinstance(job_id, str) or not isinstance(lease, str):
                raise ValueError("缺少 id 或 lease")
            if args.cmd == "verify":
                if body:
                    raise ValueError("verify 仅接收 id 和 lease")
                result = bridge.verify(job_id, lease)
            else:
                bridge.finish(job_id, lease, body)
                result = {"accepted": True}
        else:
            result = _harness(args)
    except (ValueError, sqlite3.Error, OSError, httpx.HTTPError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
