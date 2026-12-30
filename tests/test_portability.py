"""双平台部署约定。全程使用临时目录和测试库。"""
import os
from pathlib import Path
import subprocess
import sys

import pytest
from sqlalchemy import text

from app import config
from app.listing import overlay
from app.models import Product, ProductImage


def test_selected_env_isolated_and_data_dir_used_across_modules(tmp_path):
    settings_file = tmp_path / "muse.env"
    data = tmp_path / "volume" / "跨境 数据"
    settings_file.write_text(f"ECM_DATA_DIR={data}\nWORKER_ENABLED=false\nORDER_SYNC_MINUTES=30\n", encoding="utf-8")
    env = {**os.environ, "ECM_ENV_FILE": str(settings_file), "ORDER_SYNC_MINUTES": "0",
           "DATABASE_URL": "", "PYTHONPATH": str(config.ROOT), "PYTHONUTF8": "1"}
    for key in ("ECM_DATA_DIR", "WORKER_ENABLED"):
        env.pop(key, None)
    # 检查路径后才建表，不能触碰运行中的服务数据库。
    script = """
from pathlib import Path
import sys
from app.config import DATA_DIR, get_settings
assert DATA_DIR == Path(sys.argv[1])
assert not get_settings().worker_enabled and get_settings().order_sync_minutes == 0
assert not get_settings().wecom_bot_id
from app import db
from app.selection.haiying import USAGE_FILE
from app.listing.images import product_dir
from app.models import Product
assert USAGE_FILE == DATA_DIR / 'haiying_usage.json'
assert product_dir(Product(id=42)) == DATA_DIR / 'products' / '42'
assert Path(db.engine.url.database) == DATA_DIR / 'app.db'
db.init_db()
"""
    env.pop("WECOM_BOT_ID", None)
    result = subprocess.run([sys.executable, "-c", script, str(data)], env=env, cwd=tmp_path, capture_output=True)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert (data / "app.db").is_file()


def test_missing_explicit_env_does_not_load_local_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("ECM_ENV_FILE", str(tmp_path / "missing.env"))
    with pytest.raises(FileNotFoundError):
        config.get_settings.__wrapped__()


@pytest.mark.skipif(os.name == "nt", reason="检查 Linux 不会误建 Windows 盘符目录")
def test_windows_data_dir_is_not_used_as_a_relative_path_on_linux():
    with pytest.raises(ValueError):
        config.project_path(r"F:\ecommerce_management\data")


def test_image_columns_move_without_rewriting_legacy_rows(session, monkeypatch, tmp_path):
    before = tmp_path / "original"
    after = tmp_path / "moved"
    monkeypatch.setattr(config, "DATA_DIR", before)
    monkeypatch.setattr(config, "LEGACY_DATA_DIR", "F:/ecommerce_management/data")
    product = Product(source_item_id="42", source_url="url")
    product.images.append(ProductImage(src_url="url", src_path=str(before / "products/42/src/1.jpg"),
                                       out_path=str(before / "products/42/out/1.jpg")))
    session.add(product)
    session.commit()
    sql = text("SELECT src_path, out_path FROM product_images")
    assert session.execute(sql).one() == ("products/42/src/1.jpg", "products/42/out/1.jpg")
    old = r"F:\ecommerce_management\data\products\42\out\1.jpg"
    session.execute(text("UPDATE product_images SET out_path=:path"), {"path": old})
    session.commit()
    monkeypatch.setattr(config, "DATA_DIR", after)
    session.expire_all()
    image = session.query(ProductImage).one()
    assert image.src_path == str(after / "products/42/src/1.jpg")
    assert image.out_path == str(after / "products/42/out/1.jpg")
    assert session.execute(sql).one()[1] == old


@pytest.mark.parametrize("bad", ["../secret", r"products\..\..\secret", r"F:\ecommerce_management\data\..\secret"])
def test_image_path_cannot_escape_when_rebased(session, tmp_path, monkeypatch, bad):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "LEGACY_DATA_DIR", "F:/ecommerce_management/data")
    session.add(ProductImage(product_id=1, src_url="url"))
    session.flush()
    session.execute(text("UPDATE product_images SET src_path=:path"), {"path": bad})
    session.expire_all()
    assert session.query(ProductImage).one().src_path is None


def test_default_font_uses_taiwan_face_if_noto_installed():
    if not Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc").is_file():
        pytest.skip("需要 Ubuntu fonts-noto-cjk")
    assert overlay.load_font(24).getname()[0] == "Noto Sans CJK TC"


def test_invalid_explicit_font_reports_overlay_error(tmp_path, monkeypatch):
    monkeypatch.setattr(overlay, "get_settings",
                        lambda: config.Settings(overlay_font_path=str(tmp_path / "missing.otf")))
    with pytest.raises(overlay.OverlayError):
        overlay.font_path()


def test_offline_check_uses_disposable_database(tmp_path, monkeypatch):
    from app import doctor

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "storage")
    assert "wal" in doctor.check_storage().lower()
    assert list(config.DATA_DIR.iterdir()) == []


def test_offline_mode_never_runs_connected_checks(tmp_path, monkeypatch, capsys):
    from app import doctor

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["doctor", "--offline"])
    for name in ("check_miaoshou", "check_oss", "check_deepseek_text", "check_deepseek_vision",
                 "check_role_models", "check_comfyui", "check_wecom"):
        monkeypatch.setattr(doctor, name, lambda *args: pytest.fail("离线检查触发了外部服务"))
    doctor.main()  # 无字体的机器允许返回检查失败
    assert "WAL" in capsys.readouterr().out


def test_native_paths_work_without_legacy_setting(session, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "LEGACY_DATA_DIR", "")
    local = tmp_path / "products/42/out/a.jpg"
    session.add(ProductImage(product_id=1, src_url="url"))
    session.flush()
    session.execute(text("UPDATE product_images SET out_path=:path"), {"path": str(local)})
    session.expire_all()
    assert session.query(ProductImage).one().out_path == str(local)


@pytest.mark.skipif(sys.platform != "linux", reason="Muse 的 Linux 启动脚本")
def test_muse_check_requires_its_own_config(tmp_path):
    env = {**os.environ, "ECM_ENV_FILE": str(tmp_path / "missing.env"),
           "UV_PROJECT_ENVIRONMENT": sys.prefix}
    cmd = ["sh", str(config.ROOT / "deploy/start-muse.sh"), "--check"]
    result = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True)
    assert result.returncode != 0 and b"ECM_ENV_FILE" in result.stderr
    env["ECM_ENV_FILE"] = str(config.ROOT / "deploy/muse.env.example")
    env["ECM_DATA_DIR"] = str(tmp_path / "storage")
    result = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True)
    assert b"WAL" in result.stdout and not (tmp_path / "storage/app.db").exists()
