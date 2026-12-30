"""按角色选模型。配置在 config/models.toml，文件改动后下一次调用自动生效。"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from app.config import ROOT
from app.llm.agent_cli import DEFAULT_COMMANDS, PROVIDERS, AgentCLI
from app.llm.deepseek import ChatModel, DeepSeek, LLMError

CONFIG_PATH = ROOT / "config" / "models.toml"
if not CONFIG_PATH.exists():
    CONFIG_PATH = ROOT / "config" / "models.example.toml"


@dataclass(frozen=True)
class ModelSpec:
    backend: str = "api"
    provider: str = "deepseek"
    model: str = ""
    effort: str = ""
    timeout: float = 0

    @property
    def label(self) -> str:
        if self.backend == "external":
            return "外部 harness（原生执行）"
        name = f"{self.provider}:{self.model or '默认模型'}" + (f"/{self.effort}" if self.effort else "")
        return f"{'接口' if self.backend == 'api' else 'agent'} {name}"


def _spec(raw: dict, where: str) -> ModelSpec:
    unknown = set(raw) - set(ModelSpec.__dataclass_fields__)
    if unknown:
        raise LLMError(f"config/models.toml 的 {where} 里有不认识的项：{'、'.join(sorted(unknown))}")
    data = dict(raw)
    if data.get("backend") == "external" and "provider" not in data:
        data["provider"] = ""
    spec = ModelSpec(**data)
    if spec.backend == "api" and spec.provider != "deepseek":
        raise LLMError(f"config/models.toml 的 {where}：backend 为 api 时 provider 只能是 deepseek")
    if spec.backend == "agent" and spec.provider not in PROVIDERS:
        raise LLMError(f"config/models.toml 的 {where}：backend 为 agent 时 provider 只能是 {'、'.join(PROVIDERS)}")
    if spec.backend == "external" and (spec.provider or spec.model or spec.effort):
        raise LLMError(f"config/models.toml 的 {where}：backend 为 external 时不需要配置 provider/model/effort")
    if spec.backend not in ("api", "agent", "external"):
        raise LLMError(f"config/models.toml 的 {where}：backend 只能是 api、agent 或 external")
    return spec


class Router:
    def __init__(self, path: Path = CONFIG_PATH):
        self.path = path
        self._mtime: float | None = None
        self._default = ModelSpec()
        self._roles: dict[str, ModelSpec] = {}
        self._commands: dict[str, str] = dict(DEFAULT_COMMANDS)
        self._models: dict[ModelSpec, ChatModel] = {}

    def _load(self) -> None:
        mtime = self.path.stat().st_mtime if self.path.exists() else 0.0
        if mtime == self._mtime:
            return
        raw = tomllib.loads(self.path.read_text(encoding="utf-8")) if mtime else {}
        default = _spec(raw.get("default") or {}, "[default]")
        roles = {}
        for key, value in (raw.get("roles") or {}).items():
            merged = {**value} if "backend" in value or "provider" in value else {**default.__dict__, **value}
            roles[key] = _spec(merged, f"[roles.{key}]")
        self._default, self._roles = default, roles
        self._commands = {**DEFAULT_COMMANDS, **(raw.get("commands") or {})}
        self._models.clear()
        self._mtime = mtime

    def spec_for(self, role_key: str | None) -> ModelSpec:
        self._load()
        return self._roles.get(role_key or "", self._default)

    def is_external(self, role_key: str | None) -> bool:
        return self.spec_for(role_key).backend == "external"

    def model_for(self, role_key: str | None) -> ChatModel:
        spec = self.spec_for(role_key)
        if spec not in self._models:
            self._models[spec] = self._build(spec)
        return self._models[spec]

    def _build(self, spec: ModelSpec) -> ChatModel:
        if spec.backend == "external":
            raise LLMError("该角色配置为外部 harness 原生执行（backend = 'external'），不由后台直接调用模型")
        if spec.backend == "api":
            return DeepSeek(spec.model or None, timeout=spec.timeout or 180)
        return AgentCLI(
            spec.provider, spec.model, spec.effort, command=self._commands[spec.provider], timeout=spec.timeout or 600
        )


_router = Router()


def spec_for(role_key: str | None) -> ModelSpec:
    return _router.spec_for(role_key)


def is_external(role_key: str | None) -> bool:
    return _router.is_external(role_key)


def model_for(role_key: str | None) -> ChatModel:
    return _router.model_for(role_key)
