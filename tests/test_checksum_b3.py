"""checksum 加固回归：BLAKE3 可选依赖 / 官方算法优先 / 不可验证安全降级 / 审计日志"""
import hashlib
import logging
import zipfile

import pytest

from backend.downloader import checksum as ck


class _FakeBlake3:
    """blake3.blake3() 的测试替身：用 sha256 产出确定性摘要，只验证调用路径正确。"""

    def __init__(self):
        self._h = hashlib.sha256()

    def update(self, data):
        self._h.update(data)

    def hexdigest(self):
        return self._h.hexdigest()


@pytest.fixture(autouse=True)
def isolate_audit(monkeypatch, tmp_path):
    """把审计文件重定向到临时目录，避免测试污染真实 data 目录"""
    monkeypatch.setattr(ck, "_AUDIT_FILE", str(tmp_path / "audit.jsonl"))


@pytest.fixture
def with_blake3(monkeypatch):
    fake_module = type("_M", (), {"blake3": _FakeBlake3})
    monkeypatch.setattr(ck, "_blake3", fake_module, raising=False)
    monkeypatch.setattr(ck, "_BLAKE3_OK", True, raising=False)
    monkeypatch.setattr(ck, "_ALGOS", set(ck._ALGOS) | {"blake3"}, raising=False)
    yield


@pytest.fixture
def without_blake3(monkeypatch):
    monkeypatch.setattr(ck, "_blake3", None, raising=False)
    monkeypatch.setattr(ck, "_BLAKE3_OK", False, raising=False)
    monkeypatch.setattr(ck, "_ALGOS",
                        {"md5", "sha1", "sha256", "sha512"}, raising=False)
    yield


def test_1_blake3_hash_and_verify_when_available(with_blake3, tmp_path):
    assert ck.blake3_available() is True
    p = tmp_path / "a.bin"
    p.write_bytes(b"x" * 100)
    expect = ck.hash_file(str(p), "blake3")
    assert expect == hashlib.sha256(b"x" * 100).hexdigest()  # 确走 _blake3.blake3()
    ck.verify_file(str(p), expect, "blake3", integrity="none")
    with pytest.raises(ck.ChecksumMismatch):
        ck.verify_file(str(p), "0" * 64, "blake3", integrity="none")


def test_2_blake3_missing_degrades_safely(without_blake3, tmp_path):
    assert ck.blake3_available() is False
    assert ck.normalize_algo("BLAKE3") is None
    # 官方只有 BLAKE3 且缺包 → 放弃官方校验，退化为完整性校验，不阻断下载
    val, algo = ck.pick_official_checksum(
        [{"Value": "ab" * 32, "Algorithm": "BLAKE3"}])
    assert val is None and algo == "md5"
    p = tmp_path / "a.bin"
    p.write_bytes(b"x" * 100)
    with pytest.raises(ValueError):
        ck.hash_file(str(p), "blake3")
    # MD5/SHA 路径不受影响
    assert ck.detect_algo("a" * 128) == "sha512"
    assert ck.hash_file(str(p), "sha256") == hashlib.sha256(b"x" * 100).hexdigest()


def test_3_official_algorithm_beats_length(with_blake3):
    # 64 位值：无声明按长度推断 sha256；有声明则信任官方（BLAKE3）
    val, algo = ck.pick_official_checksum("a" * 64)
    assert algo == "sha256"
    val, algo = ck.pick_official_checksum({"Value": "b" * 64, "Algorithm": "BLAKE3"})
    assert val == "b" * 64 and algo == "blake3"
    val, algo = ck.pick_official_checksum({"Value": "c" * 64, "Algorithm": "SHA-256"})
    assert algo == "sha256"


def test_4_cdse_array_priority(with_blake3):
    entries = [
        {"Value": "b" * 64, "Algorithm": "BLAKE3"},
        {"Value": "a" * 64, "Algorithm": "SHA-256"},
        {"Value": "c" * 32, "Algorithm": "MD5"},
    ]
    val, algo = ck.pick_official_checksum(entries)
    assert val == "b" * 64 and algo == "blake3"  # 首个可验证算法优先


def test_5_no_official_still_integrity_and_audited(with_blake3, tmp_path, caplog):
    import json
    ok = tmp_path / "ok.zip"
    with zipfile.ZipFile(str(ok), "w") as z:
        z.writestr("a.txt", "hello")
    with caplog.at_level(logging.INFO, logger="rs-system.checksum"):
        ck.verify_file(str(ok), None, "md5", integrity="auto")
    assert any("official=0" in r.getMessage() for r in caplog.records)
    # append-only 审计文件：无官方值记为 official=0, ok=true
    records = [json.loads(x) for x in open(ck._AUDIT_FILE, encoding="utf-8") if x.strip()]
    assert records and records[-1]["official"] == 0 and records[-1]["ok"] is True
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    with pytest.raises(ck.ChecksumMismatch):
        ck.verify_file(str(bad), None, "md5", integrity="auto")
    records = [json.loads(x) for x in open(ck._AUDIT_FILE, encoding="utf-8") if x.strip()]
    assert records[-1]["ok"] is False and "error" in records[-1]
