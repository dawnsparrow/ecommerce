"""按角色选模型、agent 命令行适配（不真正启动命令行）。"""
import base64
import json
import subprocess

import pytest

from app.llm import agent_cli
from app.llm.agent_cli import AgentCLI, split_messages
from app.llm.deepseek import DeepSeek, LLMError, parse_json
from app.llm.router import Router

PNG = base64.b64encode(b"fake-png").decode()
MESSAGES = [
    {"role": "system", "content": "你是质检员"},
    {"role": "user", "content": [
        {"type": "text", "text": "看图"},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG}"}},
    ]},
]


def write(tmp_path, text):
    path = tmp_path / "models.toml"
    path.write_text(text, encoding="utf-8")
    return Router(path)


def test_router_default_and_role_override(tmp_path):
    router = write(tmp_path, """
[default]
backend = "api"
provider = "deepseek"
[roles.listing_reviewer]
backend = "agent"
provider = "claude"
model = "sonnet"
effort = "high"
[roles.copywriter]
model = "deepseek-v4-pro"
[commands]
opencode = "opencode2"
""")
    assert router.spec_for("designer").backend == "api"
    spec = router.spec_for("listing_reviewer")
    assert (spec.backend, spec.provider, spec.model, spec.effort) == ("agent", "claude", "sonnet", "high")
    assert router.spec_for("copywriter").provider == "deepseek" and router.spec_for("copywriter").model == "deepseek-v4-pro"
    model = router.model_for("listing_reviewer")
    assert isinstance(model, AgentCLI) and model.label == "claude:sonnet/high"
    assert isinstance(router.model_for("designer"), DeepSeek)
    assert router.model_for("listing_reviewer") is model  # 同一配置复用同一个实例


def test_router_missing_file_uses_deepseek(tmp_path):
    assert Router(tmp_path / "none.toml").spec_for("designer").provider == "deepseek"


def test_router_external_backend_and_role_overrides(tmp_path):
    router = write(tmp_path, """
[default]
backend = "external"

[roles.listing_reviewer]
backend = "agent"
provider = "codex"
model = "gpt-6.1-sol"
effort = "medium"
""")
    spec = router.spec_for("copywriter")
    assert spec.backend == "external" and spec.provider == ""
    assert spec.label == "外部 harness（原生执行）"
    assert router.is_external("copywriter") is True
    assert router.is_external("listing_reviewer") is False
    with pytest.raises(LLMError, match="external"):
        router.model_for("copywriter")
    reviewer = router.model_for("listing_reviewer")
    assert isinstance(reviewer, AgentCLI) and reviewer.label == "codex:gpt-6.1-sol/medium"


@pytest.mark.parametrize("body", [
    '[default]\nbackend = "agent"\nprovider = "deepseek"',
    '[default]\nbackend = "api"\nprovider = "claude"',
    '[default]\nbackend = "external"\nprovider = "codex"',
    '[default]\nbackend = "external"\nmodel = "foo"',
    '[roles.x]\nbackend = "agent"\nprovider = "claude"\nmodle = "sonnet"',
])
def test_router_rejects_bad_config(tmp_path, body):
    with pytest.raises(LLMError):
        write(tmp_path, body).spec_for("x")


def test_engine_skips_external_execution_but_runs_codex_review_and_deterministic_purchase(
    tmp_path, session, monkeypatch, fake_llm
):
    from app import doctor
    from app.agents import engine
    from app.fulfillment import pipeline as fulfillment_pipeline, purchasing  # noqa: F401
    from app.models import Order
    from app.tasks import service
    from app.tasks.state import Action, Status

    ext_router = write(tmp_path, """
[default]
backend = "external"

[roles.listing_reviewer]
backend = "agent"
provider = "codex"
model = "gpt-6.1-sol"
effort = "medium"
""")
    monkeypatch.setattr(engine, "router", ext_router)

    # 1. 执行角色为 external 时，后台 Worker 直接跳过，不触发 START 也不报错
    task = service.create_task(
        session, title="测试文案", type="general", assignee_role="copywriter", reviewer_role="listing_reviewer"
    )
    session.commit()
    assert engine.step(session, task) is False
    assert task.status == Status.PENDING.value and task.error is None

    # 2. 进入 in_review 后，codex 审核角色照常执行
    service.apply_action(session, task, Action.START, "copywriter")
    service.save_artifact(session, task, created_by="copywriter", content="交付内容")
    service.apply_action(session, task, Action.SUBMIT, "copywriter")
    session.commit()
    monkeypatch.setattr(
        ext_router, "model_for", lambda role_key: fake_llm([{"verdict": "pass", "comments": "审核通过"}])
    )
    assert engine.step(session, task) is True
    assert task.status == Status.DONE.value

    # 3. purchase 标记为 needs_llm=False，即使 purchaser 为 external 也照常由后台执行
    order = Order(
        package_id="pkg-1", order_sn="SN-1", platform="shopee", site="TW",
        platform_status="READY_TO_SHIP", package_status="to_process",
    )
    session.add(order)
    session.flush()
    purchase_task = service.create_task(
        session, title="采购 SN-1", type="purchase", assignee_role="purchaser", payload={"order_id": order.id}
    )
    session.commit()
    monkeypatch.setattr(
        fulfillment_pipeline,
        "run_fulfillment_cycle",
        lambda s, sync=False, order_sn=None: {"details": [{"state": "ordered", "action": "ok"}]},
    )
    assert engine.step(session, purchase_task) is True
    assert purchase_task.status == Status.IN_PROGRESS.value and purchase_task.error is None

    # 4. doctor 在无角色使用 DeepSeek 时自动跳过检查
    monkeypatch.setattr(doctor, "_uses_deepseek", lambda: False)
    assert "跳过" in doctor.check_deepseek_text()
    assert "跳过" in doctor.check_deepseek_vision()


def test_doctor_skips_deepseek_when_no_role_uses_it(tmp_path, monkeypatch):
    from app import doctor
    from app.llm import router as global_router

    ext_router = write(tmp_path, '[default]\nbackend = "external"\n')
    monkeypatch.setattr(global_router, "_router", ext_router)
    assert doctor._uses_deepseek() is False
    assert "跳过" in doctor.check_deepseek_text()
    assert "跳过" in doctor.check_deepseek_vision()


def test_split_messages_writes_images(tmp_path):
    system, body, images = split_messages(MESSAGES, tmp_path)
    assert system == "你是质检员" and body == "看图"
    assert [p.name for p in images] == ["image1.png"] and images[0].read_bytes() == b"fake-png"


def fake_run(captured, stdout=b"", files=None):
    def run(cmd, input, capture_output, cwd, timeout):
        captured.update(cmd=cmd, prompt=input.decode("utf-8"), listing=sorted(p.name for p in cwd.iterdir()))
        for name, text in (files or {}).items():
            (cwd / name).write_text(text, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout, b"")
    return run


@pytest.fixture
def which(monkeypatch):
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: f"C:/bin/{name}.cmd")


def test_claude_command(monkeypatch, which):
    seen = {}
    out = json.dumps({"is_error": False, "result": '{"ok": true}'}).encode()
    monkeypatch.setattr(agent_cli.subprocess, "run", fake_run(seen, out))
    assert AgentCLI("claude", "sonnet", "low").chat(MESSAGES, json_mode=True) == '{"ok": true}'
    cmd = seen["cmd"]
    assert cmd[0] == "C:/bin/claude.cmd" and cmd[cmd.index("--tools") + 1] == "Read"
    assert cmd[cmd.index("--model") + 1] == "sonnet" and cmd[cmd.index("--effort") + 1] == "low"
    assert "image1.png" in seen["prompt"] and "system.txt" in seen["listing"]


def test_claude_without_images_has_no_tools(monkeypatch, which):
    seen = {}
    out = json.dumps({"is_error": False, "result": "好"}).encode()
    monkeypatch.setattr(agent_cli.subprocess, "run", fake_run(seen, out))
    AgentCLI("claude").chat([{"role": "user", "content": "你好"}])
    assert seen["cmd"][seen["cmd"].index("--tools") + 1] == "" and "--model" not in seen["cmd"]


def test_codex_command(monkeypatch, which):
    seen = {}
    monkeypatch.setattr(agent_cli.subprocess, "run", fake_run(seen, files={"reply.txt": '{"ok": true}'}))
    assert AgentCLI("codex", effort="medium").chat(MESSAGES) == '{"ok": true}'
    cmd = seen["cmd"]
    assert cmd[1] == "exec" and cmd[cmd.index("-s") + 1] == "read-only" and cmd[-1] == "-"
    assert cmd[cmd.index("-i") + 1] == "image1.png" and "model_reasoning_effort=medium" in cmd
    assert "你是质检员" in seen["prompt"] and "看图" in seen["prompt"]


def test_opencode_command_and_error(monkeypatch, which):
    seen = {}
    ok = "\n".join(json.dumps(e) for e in [{"type": "step_start"}, {"type": "text", "part": {"text": "好的"}}]).encode()
    monkeypatch.setattr(agent_cli.subprocess, "run", fake_run(seen, ok))
    assert AgentCLI("opencode", "opencode-go/kimi-k3", "high", command="opencode2").chat(MESSAGES) == "好的"
    assert seen["cmd"][0] == "C:/bin/opencode2.cmd" and "opencode-go/kimi-k3#high" in seen["cmd"]
    assert "opencode.json" in seen["listing"]  # 关掉命令和写文件权限的配置
    bad = json.dumps({"type": "error", "error": {"type": "provider.auth", "message": "Invalid credential"}}).encode()
    monkeypatch.setattr(agent_cli.subprocess, "run", fake_run(seen, bad))
    with pytest.raises(LLMError, match="Invalid credential"):
        AgentCLI("opencode", "opencode-go/kimi-k3").chat(MESSAGES)
    with pytest.raises(LLMError):
        AgentCLI("opencode", "kimi-k3")


def test_empty_output_and_missing_command(monkeypatch):
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: None)
    with pytest.raises(LLMError, match="找不到命令"):
        AgentCLI("codex").chat(MESSAGES)
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: name)
    monkeypatch.setattr(agent_cli.subprocess, "run", fake_run({}))
    with pytest.raises(LLMError, match="调用失败"):
        AgentCLI("codex").chat(MESSAGES)


def test_parse_json_tolerates_surrounding_text():
    assert parse_json('好的，结果如下：\n{"verdict": "pass"}\n以上。') == {"verdict": "pass"}
    with pytest.raises(LLMError):
        parse_json("没有 json")
