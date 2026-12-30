"""私有业务快照。仅使用标准库，不加载应用、环境配置或通知模块。"""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import sqlite3
import tempfile
from zipfile import BadZipFile, ZipFile

LEGACY = "F:/ecommerce_management/data"
META = "snapshot.json"


def _db(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def _allowed(name):
    parts = PurePosixPath(name).parts
    if (not parts or "/".join(parts) != name or "\\" in name or ":" in name
            or any(p.startswith(".") or p.endswith((".", " ")) or p == "/" for p in parts)):
        return False
    return (name in {"app.db", "haiying_usage.json"}
            or parts[0] == "products" and name.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
            or parts[0] in {"ops-changes", "operations"} and name.lower().endswith((".json", ".md", ".csv")))


def _files(root):
    for folder in ("products", "ops-changes", "operations"):
        base = root / folder
        if base.is_symlink() or base.is_junction():
            raise ValueError(f"不接受链接目录 {folder}")
        for p in base.rglob("*"):
            if p.is_symlink() or p.is_junction() or not p.resolve().is_relative_to(root):
                raise ValueError("数据目录存在链接，需单独核对")
            if p.is_file() and _allowed(p.relative_to(root).as_posix()):
                yield p
    usage = root / "haiying_usage.json"
    if usage.is_symlink():
        raise ValueError("配额文件不能为链接")
    if usage.is_file():
        yield usage


def _relative(raw, legacy):
    value = raw.replace("\\", "/")
    if PureWindowsPath(value).drive:
        value = PureWindowsPath(value).relative_to(PureWindowsPath(legacy)).as_posix()
    if not _allowed(value) or not value.startswith("products/"):
        raise ValueError("发现无法迁移的图片路径，请核对 --legacy 和产品目录")
    return value


def audit(root, legacy=LEGACY, *, database=None):
    root = root.resolve()
    with _db(database or root / "app.db") as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite 完整性检查失败")
        tables = {}
        for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            quoted = name.replace('"', '""')
            tables[name] = db.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0]
        if db.execute("SELECT COUNT(*) FROM artifacts WHERE length(file_path)>0").fetchone()[0]:
            raise ValueError("存在独立产出物文件，需核对并补齐迁移范围")
        refs = [_relative(p, legacy) for row in db.execute("SELECT src_path,out_path FROM product_images")
                for p in row if p]
        paths = {p.relative_to(root).as_posix() for p in _files(root)}
        missing = set(refs) - paths
        if missing:
            raise ValueError(f"缺失 {len(missing)} 个被引用的商品文件")
        report = {"tables": tables, "image_references": len(refs), "distinct_images": len(set(refs)),
                  "open_tasks": [], "unprocessed_listings": [], "publish_errors": [], "pending_images": [],
                  "delist_states": Counter(), "product_states": {}, "fulfillment_states": {}}
        for tid, kind, state, raw in db.execute("SELECT id,type,status,payload FROM tasks ORDER BY id"):
            payload = json.loads(raw or "{}")
            if state not in {"cancelled", "done"}:
                report["open_tasks"].append([tid, kind, state])
            if kind == "listing" and state == "done":
                if not payload.get("after_done"):
                    report["unprocessed_listings"].append(tid)
                elif str(payload["after_done"]).startswith("error"):
                    report["publish_errors"].append(tid)
            if kind == "ops.delist" and state == "done":
                report["delist_states"][payload.get("execution", {}).get("state", "unknown")] += 1
            if payload.get("image_jobs"):
                report["pending_images"].append(tid)
        for key, table, col in (("product_states", "products", "status"),
                                ("fulfillment_states", "orders", "fulfillment_state")):
            report[key] = dict(db.execute(f"SELECT coalesce({col},'unknown'),count(*) FROM {table} GROUP BY 1"))
        return report


def _copy(stream, target):
    digest = hashlib.sha256()
    while block := stream.read(1024 * 1024):
        digest.update(block)
        target.write(block)
    return digest.hexdigest()


def create(source, output, legacy=LEGACY):
    source = source.resolve()
    if output.exists():
        raise FileExistsError(output)
    if output.resolve().is_relative_to(source):
        raise ValueError("快照请保存在原数据目录之外")
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        database = Path(tmp) / "app.db"
        with _db(source / "app.db") as live, closing(sqlite3.connect(database)) as backup:
            live.backup(backup)
            backup.execute("PRAGMA journal_mode=DELETE")
        report = audit(source, legacy, database=database)
        files = {p.relative_to(source).as_posix(): p for p in _files(source)}
        files["app.db"] = database
        hashes = {}
        with output.open("xb") as handle, ZipFile(handle, "w") as z:
            for name, path in files.items():
                with path.open("rb") as stream, z.open(name, "w") as target:
                    hashes[name] = _copy(stream, target)
            z.writestr(META, json.dumps({"version": 1, "utc": datetime.now(timezone.utc).isoformat(),
                                        "legacy": legacy, "report": report, "files": hashes}, ensure_ascii=False))
    return report


def restore(archive, dest):
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(dest)
    with ZipFile(archive) as z, tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        root = Path(tmp) / "staging"
        root.mkdir()
        manifest = json.loads(z.read(META))
        hashes = manifest["files"]
        if (manifest.get("version") != 1 or "app.db" not in hashes
                or set(z.namelist()) != set(hashes) | {META} or len(z.namelist()) != len(hashes) + 1):
            raise ValueError("快照文件清单不匹配")
        for name, expected in hashes.items():
            path = root / name
            if not _allowed(name) or not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("快照包含不允许的路径")
            path.parent.mkdir(parents=True, exist_ok=True)
            with z.open(name) as stream, path.open("xb") as out:
                if _copy(stream, out) != expected:
                    raise ValueError(f"文件校验失败 {name}")
        report = audit(root, manifest["legacy"])
        if report != manifest["report"]:
            raise ValueError("恢复后数据库统计不匹配")
        if dest.exists():
            raise FileExistsError(dest)
        root.rename(dest)
    return report


if __name__ == "__main__":
    if os.name != "nt":
        os.umask(0o077)
    parser = argparse.ArgumentParser(description="业务库检查和迁移。正式导出前请停写，快照含私有业务数据。")
    commands = parser.add_subparsers(dest="cmd", required=True)
    for command in ("audit", "create", "restore"):
        sub = commands.add_parser(command)
        sub.add_argument("source", type=Path)
        if command != "audit":
            sub.add_argument("output", type=Path)
        if command != "restore":
            sub.add_argument("--legacy", default=LEGACY)
    args = parser.parse_args()
    try:
        if args.cmd == "create":
            result = create(args.source, args.output, args.legacy)
        elif args.cmd == "restore":
            result = restore(args.source, args.output)
        else:
            result = audit(args.source, args.legacy)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError, sqlite3.Error, BadZipFile, KeyError) as exc:
        parser.exit(1, f"未完成，{exc}\n")
