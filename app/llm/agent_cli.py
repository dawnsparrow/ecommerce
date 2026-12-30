"""把本机的 agent 命令行（Claude Code、Codex、OpenCode）当成模型用：给一组消息，取回一段文本。

每次调用启动一个非交互进程，跑完即退出，不保留会话；上下文仍由任务系统拼好后整段传入。
进程在一个临时空目录里运行，只带这次要看的图片：任务内容里有从 1688 抓来的文字，
不能让它有机会读写项目文件或执行命令。
"""
from __future__ import annotations

import base64
import json
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

from app.llm.deepseek import LLMError

log = logging.getLogger(__name__)

PROVIDERS = ("claude", "codex", "opencode")
DEFAULT_COMMANDS = {"claude": "claude", "codex": "codex", "opencode": "opencode"}
_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}


def split_messages(messages: list[dict], workdir: Path) -> tuple[str, str, list[Path]]:
    """把对话消息拆成（系统提示词，正文，图片文件）。图片块里的 base64 落成 workdir 下的文件。"""
    system: list[str] = []
    body: list[str] = []
    images: list[Path] = []
    for msg in messages:
        content = msg.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": str(content or "")}]
        texts = []
        for block in blocks:
            if block.get("type") == "text":
                texts.append(block.get("text") or "")
            elif block.get("type") == "image_url":
                header, _, data = block["image_url"]["url"].partition(",")
                mime = header.removeprefix("data:").split(";")[0]
                path = workdir / f"image{len(images) + 1}{_EXT.get(mime, '.png')}"
                path.write_bytes(base64.b64decode(data))
                images.append(path)
        text = "\n".join(t for t in texts if t)
        if msg.get("role") == "system":
            system.append(text)
        elif msg.get("role") == "assistant":
            body.append(f"【你之前的回复】\n{text}")
        else:
            body.append(text)
    return "\n\n".join(s for s in system if s), "\n\n".join(b for b in body if b), images


class AgentCLI:
    def __init__(self, provider: str, model: str = "", effort: str = "", *, command: str = "", timeout: float = 600):
        if provider not in PROVIDERS:
            raise LLMError(f"不支持的 agent：{provider}（可用：{'、'.join(PROVIDERS)}）")
        if provider == "opencode" and "/" not in model:
            raise LLMError('opencode 的 model 必须写成 "提供方/模型"，例如 "opencode-go/kimi-k3"')
        self.provider, self.model, self.effort = provider, model, effort
        self.command = command or DEFAULT_COMMANDS[provider]
        self.timeout = timeout

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model or '默认模型'}" + (f"/{self.effort}" if self.effort else "")

    def chat(self, messages: list[dict], *, json_mode: bool = False) -> str:
        exe = shutil.which(self.command)
        if not exe:
            raise LLMError(f"找不到命令 {self.command}，检查是否已安装，或改 config/models.toml 的 [commands]")
        with tempfile.TemporaryDirectory(prefix="agent-") as tmp:
            workdir = Path(tmp)
            system, body, images = split_messages(messages, workdir)
            if json_mode:
                body += "\n\n只输出一个 json 对象，前后不要有任何别的文字，不要用代码块包起来。"
            args, prompt = getattr(self, f"_{self.provider}")(workdir, system, body, images)
            try:
                proc = subprocess.run(
                    [exe, *args], input=prompt.encode("utf-8"), capture_output=True, cwd=workdir, timeout=self.timeout
                )
            except subprocess.TimeoutExpired as exc:
                raise LLMError(f"{self.label} 超过 {self.timeout:.0f} 秒没有返回") from exc
            stdout = proc.stdout.decode("utf-8", "replace")
            stderr = proc.stderr.decode("utf-8", "replace")
            text = getattr(self, f"_{self.provider}_result")(workdir, stdout).strip()
            if not text:
                detail = (stderr.strip() or stdout.strip())[-400:]
                raise LLMError(f"{self.label} 调用失败（退出码 {proc.returncode}）：{detail}")
            return text

    # ---- Claude Code ----
    def _claude(self, workdir: Path, system: str, body: str, images: list[Path]):
        (workdir / "system.txt").write_text(system or "按用户的要求回答。", encoding="utf-8")
        if images:
            names = "、".join(p.name for p in images)
            body = f"当前目录下有 {len(images)} 张图片：{names}（按出现顺序编号）。先用 Read 工具逐张查看，再回答。\n\n{body}"
        args = [
            "-p", "--output-format", "json", "--system-prompt-file", "system.txt",
            "--tools", "Read" if images else "",
            "--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands",
        ]
        if self.model:
            args += ["--model", self.model]
        if self.effort:
            args += ["--effort", self.effort]
        return args, body

    def _claude_result(self, workdir: Path, stdout: str) -> str:
        try:
            data = json.loads(stdout)
        except ValueError:
            return ""
        if data.get("is_error"):
            raise LLMError(f"{self.label} 返回错误：{str(data.get('result') or data.get('subtype'))[:400]}")
        return str(data.get("result") or "")

    # ---- Codex ----
    def _codex(self, workdir: Path, system: str, body: str, images: list[Path]):
        args = ["exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "-o", "reply.txt"]
        if self.model:
            args += ["-m", self.model]
        if self.effort:
            args += ["-c", f"model_reasoning_effort={self.effort}"]
        for image in images:
            args += ["-i", image.name]
        return args + ["-"], _with_system(system, body)

    def _codex_result(self, workdir: Path, stdout: str) -> str:
        reply = workdir / "reply.txt"
        return reply.read_text(encoding="utf-8") if reply.exists() else ""

    # ---- OpenCode ----
    def _opencode(self, workdir: Path, system: str, body: str, images: list[Path]):
        # 它默认会不经确认执行命令和写文件（实测），用目录里的配置文件关掉，只留读文件
        (workdir / "opencode.json").write_text(json.dumps({"permission": {"*": "deny", "read": "allow"}}), encoding="utf-8")
        model = self.model + (f"#{self.effort}" if self.effort else "")
        args = ["run", "--model", model, "--format", "json", "--archived"]
        for image in images:
            args += ["-f", str(image)]  # 相对路径它找不到
        return args, _with_system(system, body)

    def _opencode_result(self, workdir: Path, stdout: str) -> str:
        texts = []
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "error":
                error = event.get("error") or {}
                raise LLMError(f"{self.label} 返回错误：{error.get('type')} {str(error.get('message'))[:300]}")
            if event.get("type") == "text":
                texts.append((event.get("part") or {}).get("text") or "")
        return "".join(texts)


def _with_system(system: str, body: str) -> str:
    """没有单独的系统提示词入口的命令行：把它放在正文前面。"""
    return f"【你的身份和必须遵守的规则】\n{system}\n\n【这一次的任务】\n{body}" if system else body
