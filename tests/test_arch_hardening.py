"""架构加固期回归：任务持久化 / 下载校验 / 凭据加密与环境变量覆盖"""
import json
import time

import pytest

from backend import config, task_store, tasks
from backend.downloader import checksum as cksum
from backend.downloader import http_utils


def test_task_store_recover_marks_interrupted(tmp_path, monkeypatch):
    monkeypatch.setattr(task_store, "DB_PATH", str(tmp_path / "tasks.sqlite3"))
    task_store.init_db()
    task = {"task_id": "abc123", "kind": "download", "payload": {"source": "sentinel"},
            "status": "running", "progress": 0.4, "message": "下载中", "result": None,
            "error": None, "created": time.time()}
    task_store.upsert(task)
    assert task_store.get("abc123")["progress"] == 0.4

    tasks._tasks.clear()
    tasks.recover_tasks()
    restored = tasks.get_task("abc123")
    assert restored["status"] == "interrupted"
    assert "重启" in restored["error"]
    assert task_store.get("abc123")["status"] == "interrupted"


def test_retry_uses_registered_factory_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(task_store, "DB_PATH", str(tmp_path / "tasks.sqlite3"))
    task_store.init_db()
    tasks._tasks.clear()
    tasks._job_specs.clear()
    task_store.upsert({"task_id": "deadbeef", "kind": "unit_test", "payload": {"n": 3},
                       "status": "failed", "progress": 0, "message": "", "result": None,
                       "error": "boom", "created": time.time()})
    tasks.recover_tasks()
    # 模拟历史终态任务仍可通过 /api/tasks/{id} 查询到
    tasks._tasks["deadbeef"] = task_store.get("deadbeef")

    def _factory(payload):
        return (lambda n, update: n * 2), (payload["n"],)

    tasks.register_task_factory("unit_test", _factory)
    new_id = tasks.retry_task("deadbeef")
    assert new_id and new_id != "deadbeef"
    for _ in range(50):
        t = tasks.get_task(new_id)
        if t["status"] in ("done", "failed"):
            break
        time.sleep(0.02)
    assert tasks.get_task(new_id)["status"] == "done"
    assert tasks.get_task(new_id)["result"] == 6
    tasks.shutdown(wait=True)


def test_credentials_encrypted_and_env_override(tmp_path, monkeypatch):
    # 缺 cryptography 时 config 会合法地退回明文存储（_fernet 返回 None），
    # 此时断言加密必然失败——跳过而不是把"可选依赖未装"误报成回归。
    pytest.importorskip("cryptography", reason="凭据加密依赖 cryptography 未安装")
    monkeypatch.setattr(config, "CRED_PATH", str(tmp_path / "credentials.json"))
    monkeypatch.setattr(config, "CRED_KEY_PATH", str(tmp_path / ".cred_key"))
    for k in config.CRED_ENV.values():
        monkeypatch.delenv(k, raising=False)
    config.save_credentials({"sentinel_password": "s3cr3t!", "landsat_token": "tok"})
    raw = open(config.CRED_PATH, encoding="utf-8").read()
    assert raw.startswith("ENC:")
    assert "s3cr3t!" not in raw
    assert config.load_credentials()["sentinel_password"] == "s3cr3t!"

    monkeypatch.setenv("RS_SENTINEL_PASSWORD", "from-env")
    assert config.load_credentials()["sentinel_password"] == "from-env"
    states = config.credential_states()
    assert states["sentinel_password_set"] and states["sentinel_password_env"]
    assert not states["landsat_token_env"]


def test_legacy_plaintext_credentials_migrate(tmp_path, monkeypatch):
    pytest.importorskip("cryptography", reason="凭据加密依赖 cryptography 未安装")
    monkeypatch.setattr(config, "CRED_PATH", str(tmp_path / "credentials.json"))
    monkeypatch.setattr(config, "CRED_KEY_PATH", str(tmp_path / ".cred_key"))
    for k in config.CRED_ENV.values():
        monkeypatch.delenv(k, raising=False)
    with open(config.CRED_PATH, "w", encoding="utf-8") as f:
        json.dump({"sentinel_password": "legacy"}, f)
    assert config.load_credentials()["sentinel_password"] == "legacy"
    assert open(config.CRED_PATH, encoding="utf-8").read().startswith("ENC:")


def test_checksum_hash_and_mismatch(tmp_path):
    p = tmp_path / "scene.tif"
    p.write_bytes(b"abcdefgh" * 1024)
    expect = cksum.hash_file(str(p), "sha256")
    assert cksum.detect_algo(expect) == "sha256"
    cksum.verify_file(str(p), expect, "sha256", integrity="none")
    with pytest.raises(cksum.ChecksumMismatch):
        cksum.verify_file(str(p), "0" * 64, "sha256", integrity="none")


def test_finalize_download_rejects_broken_zip(tmp_path):
    tmp = tmp_path / "bad.zip.part"
    dest = tmp_path / "bad.zip"
    tmp.write_bytes(b"not a zip")
    with pytest.raises(cksum.ChecksumMismatch):
        http_utils._finalize_download(str(tmp), str(dest))
    assert not tmp.exists() and not dest.exists()
