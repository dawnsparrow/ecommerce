"""使用假的 CLI，只验证文件交接、调用边界和恢复。"""
import json
from pathlib import Path
import subprocess

import pytest
from PIL import Image

from app import config, doctor


def test_image_engine_defaults_and_override():
    assert config.Settings().image_engine == "comfyui"
    assert config.Settings(browser_backend="muse").image_engine == "external"
    assert config.Settings(browser_backend="muse", image_backend="comfyui").image_engine == "comfyui"
    assert config.Settings(image_backend="external").image_engine == "external"
    with pytest.raises(ValueError):
        config.Settings(image_backend="unknown")


@pytest.mark.parametrize("provider", ["codex", "agy"])
def test_cli_file_contract_without_business_secrets(provider, monkeypatch, tmp_path):
    from app.muse import render

    src = tmp_path / "source.jpg"
    src.write_bytes(doctor.tiny_png(size=800))
    monkeypatch.setenv("MIAOSHOU_APP_SECRET", "test-secret")
    monkeypatch.setenv("APP_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(render.shutil, "which", lambda value: value)

    def fake_run(args, **kwargs):
        root = Path(kwargs["cwd"])
        assert root != tmp_path and Image.open(root / "reference.png").size == (800, 800)
        assert "test-secret" not in str(kwargs["env"]) and "APP_ACCESS_TOKEN" not in kwargs["env"]
        assert "中文" in (root / "edit.json").read_text(encoding="utf-8")
        assert "中文" not in str(args)
        assert args[0] == provider and "--sandbox" in args
        assert ("--image" if provider == "codex" else "--print") in args
        (root / "result.png").write_bytes(doctor.tiny_png((0, 20, 40), size=1024))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(render.subprocess, "run", fake_run)
    data = render.generate(provider, src, "中文", [], 800)
    assert data == doctor.tiny_png((0, 20, 40), size=1024)
    assert src.read_bytes() == doctor.tiny_png(size=800)


@pytest.mark.parametrize("reason", ["timeout", "no_file", "bad_file", "nonzero", "missing_cli"])
def test_cli_failure_does_not_accept_text_or_use_local_gpu(reason, monkeypatch, tmp_path):
    from app.muse import render

    src = tmp_path / "source.png"
    src.write_bytes(doctor.tiny_png(size=800))
    monkeypatch.setattr(render.shutil, "which", lambda value: None if reason == "missing_cli" else value)

    def fake_run(args, **kwargs):
        if reason == "timeout":
            raise subprocess.TimeoutExpired(args, 900)
        if reason == "bad_file":
            (Path(kwargs["cwd"]) / "result.png").write_text("oops")
        return subprocess.CompletedProcess(args, int(reason == "nonzero"), stdout=b"success")

    monkeypatch.setattr(render.subprocess, "run", fake_run)
    with pytest.raises(ValueError):
        render.generate("codex", src, "remove", [], 800)


def test_sample_command_is_separate_from_task_queue(tmp_path, capsys, monkeypatch):
    from app.muse import __main__ as cli, render

    monkeypatch.setattr(cli.bridge, "enabled", lambda: True)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(render, "generate", lambda *args: doctor.tiny_png((0, 128, 0), 1024))
    assert cli.main(["image-test", "--provider", "agy"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert Path(result["output"]).is_relative_to(tmp_path) and Path(result["output"]).is_file()
    assert not (tmp_path / "app.db").exists()


def test_lost_upload_ack_preserves_result_for_recovery(monkeypatch, tmp_path):
    from argparse import Namespace
    import httpx
    from app.muse import render

    job = {"task_id": 3, "image_id": 4, "version": "current", "lease": "test",
           "src_path": str(tmp_path / "source.jpg"), "prompt": "remove", "problems": [], "size": 800}
    data = doctor.tiny_png(size=800)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(render, "generate", lambda *args: data)

    def handler(request):
        if request.url.path.endswith("/claim"):
            return httpx.Response(200, json=job)
        assert request.url.path.endswith("/result") and request.content == data
        raise httpx.ReadTimeout("lost reply")

    args = Namespace(cmd="render", provider="codex", task_id=3, limit=2)
    with httpx.Client(transport=httpx.MockTransport(handler), base_url="http://localhost") as client:
        with pytest.raises(ValueError, match="未确认"):
            render.run(client, args)
    folder, = tmp_path.glob("image-recovery-*")
    assert (folder / "result.png").read_bytes() == data
    assert json.loads((folder / "claim.json").read_text()) == job
