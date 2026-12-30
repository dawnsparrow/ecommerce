"""只用合成库演练迁移。"""
import sqlite3
from zipfile import ZipFile

import pytest

from deploy import snapshot


@pytest.fixture
def source(tmp_path):
    src = tmp_path / "source"
    (src / "products/1/src").mkdir(parents=True)
    (src / "products/1/src/1.jpg").write_bytes(b"source")
    (src / "ops-changes").mkdir()
    (src / "ops-changes/record.json").write_text("{}")
    (src / "haiying_usage.json").write_text("{}")
    (src / "muse-browser.db").write_text("do-not-copy")
    (src / ".env").write_text("private")
    db = sqlite3.connect(src / "app.db")
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE tasks(id INTEGER, type TEXT, status TEXT, payload TEXT);
        CREATE TABLE product_images(src_path TEXT,out_path TEXT);
        CREATE TABLE orders(fulfillment_state TEXT);
        CREATE TABLE artifacts(file_path TEXT);
        CREATE TABLE products(status TEXT);
        INSERT INTO tasks VALUES(7,'listing','done','{}');
        INSERT INTO tasks VALUES(8,'ops.delist','done','{"execution":{"state":"retry"}}');
        INSERT INTO product_images VALUES('F:/ecommerce_management/data/products/1/src/1.jpg',NULL);
    """)
    try:
        yield src
    finally:
        db.close()


def test_snapshot_roundtrip_and_no_overwrite(source, tmp_path):
    out = tmp_path / "transfer.zip"
    dest = tmp_path / "restored"
    report = snapshot.create(source, out)
    assert report["unprocessed_listings"] == [7]
    assert report["delist_states"] == {"retry": 1}
    assert snapshot.restore(out, dest) == report
    assert snapshot.audit(dest)["tables"]["tasks"] == 2
    assert (dest / "products/1/src/1.jpg").read_bytes() == b"source"
    assert (dest / "haiying_usage.json").exists() and (dest / "ops-changes/record.json").exists()
    assert not (dest / ".env").exists() and not (dest / "muse-browser.db").exists()
    with pytest.raises(FileExistsError):
        snapshot.restore(out, dest)
    with pytest.raises(FileExistsError):
        snapshot.create(source, out)


def test_missing_image_prevents_snapshot(source, tmp_path):
    (source / "products/1/src/1.jpg").unlink()
    with pytest.raises(ValueError, match="缺失"):
        snapshot.create(source, tmp_path / "transfer.zip")
    assert not (tmp_path / "transfer.zip").exists()


def test_corrupt_snapshot_rejected(source, tmp_path):
    out = tmp_path / "transfer.zip"
    snapshot.create(source, out)
    broken = tmp_path / "broken.zip"
    with ZipFile(out) as old, ZipFile(broken, "w") as new:
        for name in old.namelist():
            new.writestr(name, b"wrong" if name.endswith(".jpg") else old.read(name))
    with pytest.raises(ValueError, match="校验"):
        snapshot.restore(broken, tmp_path / "restored")
    assert not (tmp_path / "restored").exists()


def test_injected_filename_rejected(source, tmp_path):
    out = tmp_path / "transfer.zip"
    snapshot.create(source, out)
    with ZipFile(out, "a") as z:
        z.writestr("products/../../outside.jpg", b"unexpected")
    with pytest.raises(ValueError):
        snapshot.restore(out, tmp_path / "restored")
    assert not (tmp_path / "outside.jpg").exists()
