"""从项目根目录生成或检查交接包。无需加载生产环境或项目依赖。"""
import argparse
from hashlib import sha256
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
INDEX = "SHA256SUMS"
TOP = ("README.md", "MUSE_START_HERE.md", "AGENTS.md", ".env.example", ".gitignore", ".gitattributes",
       "启动服务.bat", "pyproject.toml", "uv.lock")
EXTENSIONS = {
    "app": {".py", ".html", ".mjs", ".css", ".js"},
    "tests": {".py"},
    "config": {".toml"},
    "skills": {".md"},
    "docs": {".md", ".docx", ".xlsx", ".json", ".txt"},
    "deploy": {".py", ".md", ".sh", ".example"},
}
SENSITIVE = re.compile(r"PASSWORD|SECRET|TOKEN|KEY|WEBHOOK|BOT_ID|CHAT_ID|APPROVER|USERNAME")
PATTERN = re.compile(rb"sk-[a-zA-Z0-9_-]{18,}|LTAI[a-zA-Z0-9]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY|"
                     rb"qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[a-zA-Z0-9-]{15,}")


def project_files():
    paths = [ROOT / n for n in TOP]
    for folder, allowed in EXTENSIONS.items():
        for p in (ROOT / folder).rglob("*"):
            if not p.is_file() or any(part.startswith((".", "__pycache__", "~$")) for part in p.relative_to(ROOT).parts):
                continue
            if folder == "config" and p.name not in {"business.example.toml", "selection.example.toml", "models.example.toml"}:
                continue
            if folder == "docs" and p.name not in {"muse-runbook.md", "货代导入模板-example.xlsx"}:
                continue
            if p.suffix.lower() not in allowed:
                raise ValueError(f"新文件类型待核对，未打包 {p.relative_to(ROOT)}")
            paths.append(p)
    for p in sorted(paths):
        if p.is_symlink() or p.resolve() != p:
            raise ValueError(f"不打包链接 {p.name}")
        yield p.relative_to(ROOT).as_posix(), p


def secrets():
    found = set()
    for f in ROOT.glob(".env*"):
        if f.is_file() and not f.is_symlink() and not f.name.endswith(".example"):
            for line in f.read_text(encoding="utf-8-sig").splitlines():
                key, _, v = line.partition("=")
                if SENSITIVE.search(key) and not key.startswith("#") and len(v.strip()) >= 6:
                    found.add(v.strip().encode())
    return found


def scan(name, data, values):
    if PATTERN.search(data) or any(value in data for value in values):
        raise ValueError(f"需检查疑似凭据，已停止打包 {name}")


def pack(output):
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    values = secrets()
    lines = []
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / "handover.zip"
        with ZipFile(staged, "w", compression=ZIP_DEFLATED) as z:
            for name, p in project_files():
                data = p.read_bytes()
                if p.suffix in {".xlsx", ".docx"}:
                    with ZipFile(io.BytesIO(data)) as office:
                        for member in office.namelist():
                            if member.endswith((".xml", ".rels")):
                                scan(name, office.read(member), values)
                else:
                    scan(name, data, values)
                if p.suffix == ".sh" and b"\r" in data:
                    raise ValueError(f"Shell 脚本需要 LF 换行 {name}")
                z.writestr(name, data)
                lines.append(f"{sha256(data).hexdigest()}  {name}\n")
            z.writestr(INDEX, "".join(lines))
        with ZipFile(staged) as z:
            if z.testzip():
                raise ValueError("压缩包校验失败")
        if output.exists():
            raise FileExistsError(output)
        staged.rename(output)
    print(f"{output}，{len(lines)} 个文件及校验清单")
    print(f"SHA256 {sha256(output.read_bytes()).hexdigest()}")


def verify():
    expected = {}
    for line in (ROOT / INDEX).read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        expected[name] = digest
    actual = {name: sha256(path.read_bytes()).hexdigest() for name, path in project_files()}
    changed = [k for k in sorted(set(actual) | set(expected)) if actual.get(k) != expected.get(k)]
    if changed:
        raise ValueError("与交接基线不一致 " + ", ".join(changed[:12]))
    print(f"交接文件校验通过，共 {len(expected)} 项")


def test():
    keys = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TEMP", "TMP", "TMPDIR", "SYSTEMROOT", "USERPROFILE",
            "APPDATA", "LOCALAPPDATA", "COMSPEC", "PATHEXT", "WINDIR", "PROGRAMFILES", "PROGRAMFILES(X86)")
    env = {k: os.environ[k] for k in keys if k in os.environ}
    with tempfile.TemporaryDirectory(prefix="ecm-tests-") as folder:
        empty = Path(folder) / "empty.env"
        empty.touch()
        env.update(ECM_ENV_FILE=str(empty), ECM_DATA_DIR=str(Path(folder) / "data"), PYTHONUTF8="1",
                   PYTHONDONTWRITEBYTECODE="1", WORKER_ENABLED="false", TZ="Asia/Shanghai")
        return subprocess.call([sys.executable, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider",
                                "--basetemp", str(Path(folder) / "pytest")], cwd=ROOT, env=env)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("pack").add_argument("output", type=Path)
    commands.add_parser("verify")
    commands.add_parser("test")
    args = parser.parse_args()
    try:
        if args.cmd == "pack":
            pack(args.output)
        elif args.cmd == "verify":
            verify()
        else:
            sys.exit(test())
    except (ValueError, OSError) as exc:
        parser.exit(1, f"未完成，{exc}\n")
