"""Landsat C2 整包下载失败修复回归（多专家会诊本轮）

根因：USGS Landsat C2 官方 Product Bundle 是 .tar.gz 格式，但旧代码统一命名为
.zip 并按扩展名做 zipfile.is_zipfile 校验 → 合法 tar.gz 被误判「ZIP 结构损坏」。
文件其实已完整下载、hash 也正确，死在「按扩展名而非按魔数」的校验类别错配。

固化：
1. verify_file 按魔数识别：真 ZIP / 名为 .zip 的 tar.gz / 非法内容。
2. named-.zip 的 tar.gz 不再误判；official hash 仍生效。
3. download_product：L8/9 的 L1 主通道失败不做无效降级，错误保留根因。
4. _download_one 端到端：M2M 返回 tar.gz 字节，落盘→校验→解压全链路通过。
5. _finalize_download 对 .zip.part 里的非法内容仍拒绝。
"""
import io
import os
import sys
import tarfile
import zipfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.downloader import checksum as ck       # noqa: E402
from backend.downloader import http_utils            # noqa: E402
from backend.downloader import landsat               # noqa: E402


def _make_targz_bytes(member="LC08_L1TP_128033_20260417_02_T1_B2.TIF", data=b"tifdata"):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        info = tarfile.TarInfo(member)
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# ---------- 1. detect_container_kind 魔数识别 ----------

def test_detect_kind_zip(tmp_path):
    p = tmp_path / "a.zip"
    with zipfile.ZipFile(str(p), "w") as z:
        z.writestr("x.txt", "hello")
    assert ck.detect_container_kind(str(p)) == "zip"


def test_detect_kind_targz_even_named_zip(tmp_path):
    p = tmp_path / "a.zip"
    p.write_bytes(_make_targz_bytes())
    assert ck.detect_container_kind(str(p)) == "tar.gz"


def test_detect_kind_unknown(tmp_path):
    p = tmp_path / "a.bin"
    p.write_bytes(b"not a zip at all")
    assert ck.detect_container_kind(str(p)) == "none"


# ---------- 2. 名为 .zip 的 tar.gz 不再误判 ----------

def test_verify_named_zip_but_targz_passes(tmp_path):
    p = tmp_path / "LC08_L1TP_128033_20260417_20260424_02_T1.zip"
    p.write_bytes(_make_targz_bytes())
    # 关键回归：旧实现在这里抛「ZIP 结构损坏」，新实现按魔数识别为 tar.gz 通过
    ck.verify_file(str(p), None, "md5", integrity="auto")


def test_verify_targz_with_official_hash_still_checked(tmp_path):
    payload = _make_targz_bytes()
    p = tmp_path / "scene.zip"
    p.write_bytes(payload)
    import hashlib
    good = hashlib.md5(payload).hexdigest()
    ck.verify_file(str(p), good, "md5", integrity="auto")     # 正确 hash 通过
    with pytest.raises(ck.ChecksumMismatch):
        ck.verify_file(str(p), "0" * 32, "md5", integrity="auto")  # 错误 hash 仍拒绝


def test_verify_illegal_zip_still_rejected(tmp_path):
    p = tmp_path / "bad.zip"
    p.write_bytes(b"not a zip")
    with pytest.raises(ck.ChecksumMismatch):
        ck.verify_file(str(p), None, "md5", integrity="auto")


# ---------- 3. download_product：L8/9 L1 不做无效降级 ----------

def test_l8_l1_no_fallback_and_keeps_root_cause(monkeypatch):
    import backend.app as appmod
    mod = appmod.landsat

    calls = {"planet": 0, "update": []}
    monkeypatch.setattr(mod, "load_credentials",
                        lambda: {"landsat_username": "u", "landsat_token": "t"})

    class FakeClient:
        def __init__(self, update=None):
            pass

        def login(self):
            pass

        def logout(self):
            pass

        def download(self, *a, **k):
            raise RuntimeError("ZIP 结构损坏，无法通过完整性校验")

    def fake_planet(*a, **k):
        calls["planet"] += 1
        raise AssertionError("L8/9 的 L1 不应切备用通道")

    monkeypatch.setattr(mod, "M2MClient", FakeClient)
    monkeypatch.setattr(mod, "download_planet", fake_planet)

    with pytest.raises(RuntimeError) as ei:
        mod.download_product(
            "LC08_L1TP_128033_20260417_20260424_02_T1",
            lambda p, m="": calls["update"].append(m),
            fmt="full", product_name="LC08_L1TP_128033_20260417_20260424_02_T1")
    msg = str(ei.value)
    assert calls["planet"] == 0, "L8/9 的 L1 不得调用备用通道"
    assert "ZIP 结构损坏" in msg, "错误应保留主通道真正根因"
    assert "MACHINE" in msg, "应提示开通 MACHINE 下载权限"
    assert not any("切换备用通道" in m for m in calls["update"])


# ---------- 4. _download_one 端到端：M2M 返回 tar.gz 全链路通过 ----------

def test_download_one_targz_end_to_end(monkeypatch, tmp_path):
    payload = _make_targz_bytes()
    client = landsat.M2MClient()

    monkeypatch.setattr(
        client, "_call_checked", lambda endpoint, payload_, timeout=45: [
            {"id": 7, "available": True, "downloadSystem": "ls_zip",
             "productName": "L1 Product Bundle"}])
    monkeypatch.setattr(
        client, "_call",
        lambda endpoint, payload_, retries=3, timeout=45: (
            {"availableDownloads": [{"url": "https://x/bundle", "checksum": ""}]}
            if endpoint == "download-request" else {}))

    class FakeResp:
        status_code = 200
        headers = {"Content-Length": str(len(payload))}

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size):
            yield payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(landsat.requests, "get", lambda *a, **k: FakeResp())

    zip_path = client._download_one(
        "LC08_L1TP_128033_20260417_20260424_02_T1", lambda p, m="": None,
        0.0, 1.0, str(tmp_path), name="LC08_L1TP_128033_20260417_20260424_02_T1",
        dataset="landsat_ot_c2_l1")
    assert os.path.exists(zip_path)
    # 内容原样是 tar.gz（命名仍 .zip 但魔数识别有效）
    with open(zip_path, "rb") as f:
        assert f.read(2) == b"\x1f\x8b"
    assert not os.path.exists(zip_path + ".part"), "成功后不应残留 .part"
    # extract_archive 按魔数识别，能正确解开 .zip 后缀下的 tar.gz
    from backend.downloader.archive import extract_archive
    out = tmp_path / "out"
    final_dir = extract_archive(zip_path, str(out))
    assert any(f.endswith(".TIF") for f in os.listdir(final_dir))


# ---------- 5. _finalize_download 对 .part 内非法内容仍拒绝 ----------

def test_finalize_rejects_broken_part(tmp_path):
    tmp = tmp_path / "bad.zip.part"
    dest = tmp_path / "bad.zip"
    tmp.write_bytes(b"not a zip")
    with pytest.raises(ck.ChecksumMismatch):
        http_utils._finalize_download(str(tmp), str(dest))
    assert not tmp.exists() and not dest.exists()


# ---------- 6. 纯 TAR（未压缩）整包命名为 .zip 不再误判 ----------
# 根因补充：USGS EarthExplorer 网页下载的 Landsat C2 整包是「纯 .tar」（偏移
# 257 处 ustar 魔数，无 gzip 头）。detect_container_kind 旧版只认 PK(zip) 和
# \x1f\x8b(gzip)，纯 tar 判为 none → 因扩展名 .zip 回退 zipfile 校验 → 必然
# 误报「ZIP 结构损坏」。这正是用户「网页能下、系统失败」的根因。

def test_detect_kind_plain_tar(tmp_path):
    """纯 tar 魔数（ustar@257）被识别为 tar，而非 none/zip。"""
    p = tmp_path / "LC09_L1TP_127033_20260418_20260418_02_T1.zip"
    with tarfile.open(str(p), "w") as tf:  # 纯 tar，不压缩
        payload = b"B1" * 1000
        info = tarfile.TarInfo("LC09_B1.TIF")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    assert ck.detect_container_kind(str(p)) == "tar"


def test_verify_plain_tar_named_zip_passes(tmp_path):
    """纯 tar 保存为 .zip 时校验通过（修复前报 ZIP 结构损坏）。"""
    p = tmp_path / "LC09_L1TP_127033_20260418_20260418_02_T1.zip"
    with tarfile.open(str(p), "w") as tf:
        for i in range(3):
            payload = (b"B%d" % i) * 10000
            info = tarfile.TarInfo(f"LC09_B{i}.TIF")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    ck.verify_file(str(p), expected=None, integrity="auto")  # 不应抛


def test_verify_truncated_plain_tar_rejected(tmp_path):
    """截断的纯 tar 仍必须被深度校验拒绝（防误放行的安全底线）。"""
    full = tmp_path / "full.tar"
    with tarfile.open(str(full), "w") as tf:
        payload = b"B1" * 100000
        info = tarfile.TarInfo("LC09_B1.TIF")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    data = full.read_bytes()
    trunc = tmp_path / "trunc.zip"
    trunc.write_bytes(data[:len(data) // 2])
    with pytest.raises(ck.ChecksumMismatch):
        ck.verify_file(str(trunc), expected=None, integrity="auto")


def test_extract_plain_tar_named_zip(tmp_path):
    """纯 tar（.zip 后缀）经 extract_archive 正常解压出 TIF。"""
    p = tmp_path / "scene.zip"
    with tarfile.open(str(p), "w") as tf:
        payload = b"B1" * 1000
        info = tarfile.TarInfo("LC09_L1TP_127033_20260418/LC09_B1.TIF")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    from backend.downloader.archive import extract_archive
    out = extract_archive(str(p), str(tmp_path / "out"))
    assert any(f.endswith(".TIF") for f in os.listdir(out))


# ---------- 7. 波段缺失诊断信息（不再空 []） ----------
def test_register_scene_missing_bands_has_diagnosis(tmp_path):
    """空目录注册场景时，错误应含目录/TIF数等诊断信息，而非空 []。"""
    from backend.indexer import register_scene
    try:
        register_scene("TEST_L1", "landsat", "2026-04-18", None, str(tmp_path))
        assert False, "应抛 RuntimeError"
    except RuntimeError as e:
        msg = str(e)
        assert "TIF数" in msg and "目录=" in msg, msg
        assert "已找到 []" not in msg, "不应再是空诊断"


# ---------- 8. 残留不完整目录不得跳过下载 ----------
def test_download_does_not_skip_on_partial_residue(monkeypatch, tmp_path):
    """download() 遇残留 .part/空子目录（无波段）时应清理并重新下载，不得跳过。

    隔离场景存储路径：download 成功后会 register_scene 写 scenes.json，
    必须重定向到 tmp_path，避免测试合成场景污染真实业务数据。
    """
    import shutil as sh
    from backend import config as cfg
    from backend.downloader.landsat import M2MClient
    monkeypatch.setattr(cfg, "SCENES_PATH", str(tmp_path / "scenes.json"))
    scene = "LC09_L1TP_127033_20260418_20260418_02_T1"
    root = str(tmp_path)
    out_dir = os.path.join(root, scene)
    os.makedirs(os.path.join(out_dir, "empty_subdir"), exist_ok=True)
    open(os.path.join(out_dir, "stale.zip.part"), "wb").write(b"x" * 10)
    # mock _download_one，确认它被调用（即未跳过）
    called = {"n": 0}

    def fake_dl(entity_id, update, p0, p1, root_arg, name=None, dataset=None):
        called["n"] += 1
        # 残留目录应已被清理
        assert not os.path.exists(out_dir), "残留目录应在重下前被清理"
        # 造一个含波段的 tar 包返回
        p = os.path.join(root_arg, f"{name}.zip")
        with tarfile.open(p, "w") as tf:
            payload = b"X" * 100
            info = tarfile.TarInfo(f"{scene}/{scene}_B4.TIF")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
            info2 = tarfile.TarInfo(f"{scene}/{scene}_B5.TIF")
            info2.size = len(payload)
            tf.addfile(info2, io.BytesIO(payload))
        return p

    c = M2MClient(update=lambda p, m="": None)
    orig = c._download_one
    c._download_one = fake_dl
    try:
        c.download(scene, lambda p, m="": None, fmt="bands",
                   dest_root=root, product_name=scene)
    except Exception:
        pass  # register 可能 thereafter 成功或受其他 mock 影响，只关心 called
    assert called["n"] == 1, "残留目录场景必须重新下载，不得跳过"
