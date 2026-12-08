"""下载传输层地基加固测试（多专家会诊本轮新增）

覆盖本轮修复的可靠性 / 安全硬伤：
1. 跨主机重定向剥离 Authorization（_strip_auth_on_cross_host / _safe_get / _safe_head）。
2. SSRF validate 逐跳复核（未通过校验的跳转抛 UnsafeRedirect）。
3. .part 陈旧断点指纹绑定：不同源 URL 的 .part 不会被拼接。
4. 4xx 确定性失败快失败，不做无意义重试。
5. 0 字节文件一律校验失败。
6. tar.gz 截断成员深度校验（无官方 checksum 时）。
7. 用户取消（TaskCancelled）在 Landsat 主备通道降级链中透传，不被吞掉。
8. parallel_download Content-Length 超 max_bytes 时拒绝。
"""
import os
import sys
import hashlib

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.downloader import http_utils as hu  # noqa: E402
from backend.downloader.checksum import verify_file, ChecksumMismatch  # noqa: E402
from backend.tasks import TaskCancelled  # noqa: E402


# ---------- 1. 跨主机认证头剥离 ----------
def test_strip_auth_cross_host():
    headers = {"Authorization": "Bearer SECRET", "Accept": "*/*"}
    out = hu._strip_auth_on_cross_host(
        "https://catalogue.dataspace.copernicus.eu/a",
        "https://cdn.example.org/bigfile", headers)
    assert "Authorization" not in out
    assert out["Accept"] == "*/*"
    # 不修改调用方原对象
    assert "Authorization" in headers


def test_strip_auth_same_host_keeps_header():
    headers = {"Authorization": "Bearer SECRET"}
    out = hu._strip_auth_on_cross_host(
        "https://x.example.com/a", "https://x.example.com/b", headers)
    assert out == headers


def test_safe_get_strips_auth_on_cross_host_redirect(monkeypatch):
    """_safe_get 逐跳处理重定向，跨主机时第二次请求不带 Authorization."""
    seen = []

    class FakeResp:
        status_code = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def close(self):
            pass

    calls = {"n": 0}

    def fake_get(url, headers=None, **kw):
        calls["n"] += 1
        seen.append(dict(headers or {}))
        r = FakeResp()
        if calls["n"] == 1:
            r.status_code = 302
            r.headers = {"Location": "https://cdn.example.org/file"}
        return r

    monkeypatch.setattr(hu.requests, "get", fake_get)
    hu._safe_get("https://secure.example.com/file",
                 {"Authorization": "Bearer SECRET"})
    assert calls["n"] == 2
    assert "Authorization" in seen[0]
    assert "Authorization" not in seen[1]


def test_safe_head_strips_auth_on_cross_host_redirect(monkeypatch):
    seen = []

    class FakeResp:
        def __init__(self, code, headers):
            self.status_code = code
            self.headers = headers

        def close(self):
            pass

    calls = {"n": 0}

    def fake_head(url, headers=None, **kw):
        calls["n"] += 1
        seen.append(dict(headers or {}))
        if calls["n"] == 1:
            return FakeResp(302, {"Location": "https://cdn.example.org/file"})
        return FakeResp(200, {"Content-Length": "100"})

    monkeypatch.setattr(hu.requests, "head", fake_head)
    hu._safe_head("https://secure.example.com/file",
                  {"Authorization": "Bearer SECRET"})
    assert calls["n"] == 2
    assert "Authorization" in seen[0]
    assert "Authorization" not in seen[1]


# ---------- 2. SSRF validate 逐跳复核 ----------
def test_safe_get_rejects_unvalidated_redirect(monkeypatch):
    """validate 拒绝跳转目标时抛 UnsafeRedirect，不继续请求内网地址."""
    class FakeResp:
        def __init__(self, code, headers):
            self.status_code = code
            self.headers = headers

        def close(self):
            pass

    called = {"n": 0}

    def fake_get(url, headers=None, **kw):
        called["n"] += 1
        return FakeResp(302, {"Location": "http://169.254.169.254/latest/meta-data"})

    def validate(u):
        if "169.254.169.254" in u:
            raise hu.UnsafeRedirect("内网地址被拒绝")
        return u

    monkeypatch.setattr(hu.requests, "get", fake_get)
    with pytest.raises(hu.UnsafeRedirect):
        hu._safe_get("https://public.example.com/file", {}, validate=validate)
    # 第一跳后校验失败即停止，不会真的请求内网
    assert called["n"] == 1


# ---------- 3. .part 指纹绑定 ----------
def test_part_fingerprint_ignores_query_signature():
    """预签名 URL 的 query 每次不同，但 host+path 稳定 → 指纹一致."""
    u1 = "https://s3.example.com/scene.tif?X-Amz-Signature=aaa&Expires=1"
    u2 = "https://s3.example.com/scene.tif?X-Amz-Signature=bbb&Expires=2"
    assert hu._part_fingerprint(u1) == hu._part_fingerprint(u2)


def test_part_fingerprint_differs_by_path():
    assert hu._part_fingerprint("https://s3.example.com/a.tif") != \
        hu._part_fingerprint("https://s3.example.com/b.tif")


def test_part_meta_roundtrip(tmp_path):
    tmp = str(tmp_path / "scene.tif.part")
    fp = "abcdef0123456789"
    assert hu._read_part_meta(tmp) is None
    hu._write_part_meta(tmp, fp)
    assert hu._read_part_meta(tmp) == fp
    hu._clear_part_meta(tmp)
    assert hu._read_part_meta(tmp) is None


def test_stream_download_discards_stale_part(tmp_path, monkeypatch):
    """陈旧 .part（指纹不匹配）应被删除重下，绝不拼接旧数据."""
    dest = str(tmp_path / "scene.bin")
    tmp = dest + ".part"
    # 写入一段来源不明的旧断点 + 错误指纹
    with open(tmp, "wb") as f:
        f.write(b"STALE" * 100)
    hu._write_part_meta(tmp, "WRONGFINGERPRINT")

    class FakeResp:
        status_code = 200
        headers = {"Content-Length": "10"}

        def __init__(self, body):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_content(self, chunk_size):
            yield self._body

        def raise_for_status(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(hu, "_safe_get",
                        lambda *a, **kw: FakeResp(b"FRESH_DATA"))
    # expected checksum 关掉，仅靠字节数判定；integrity=none 跳过结构校验
    hu.stream_download("https://s3.example.com/scene.bin?sig=x", {}, dest,
                       integrity="none")
    with open(dest, "rb") as f:
        assert f.read() == b"FRESH_DATA"


# ---------- 4. 4xx 快失败 ----------
def test_stream_download_once_4xx_no_retry(tmp_path, monkeypatch):
    """404 确定性失败应立即抛出，不做无意义重试."""
    calls = {"n": 0}

    class FakeResp:
        status_code = 404
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def close(self):
            pass

    def fake_get(*a, **kw):
        calls["n"] += 1
        return FakeResp()

    monkeypatch.setattr(hu, "_safe_get", fake_get)
    with pytest.raises(RuntimeError, match="不重试"):
        hu.stream_download_once("https://x.example.com/missing", {},
                                str(tmp_path / "x.bin"), max_retry=5)
    assert calls["n"] == 1  # 没有重试 5 次


# ---------- 5. 0 字节校验失败 ----------
def test_verify_file_rejects_empty(tmp_path):
    p = str(tmp_path / "empty.tif")
    with open(p, "wb"):
        pass
    with pytest.raises(ChecksumMismatch, match="0 字节"):
        verify_file(p, integrity="none")


# ---------- 6. tar.gz 截断深度校验 ----------
def test_verify_file_rejects_truncated_targz(tmp_path):
    """无官方 checksum 时，截断的 tar.gz 必须被深度成员读取发现."""
    import io
    import tarfile

    full = str(tmp_path / "full.tar.gz")
    with tarfile.open(full, "w:gz") as tf:
        payload = b"X" * (2 * 1024 * 1024)
        info = tarfile.TarInfo("band1.tif")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))

    # 截掉尾部
    truncated = str(tmp_path / "truncated.tar.gz")
    with open(full, "rb") as f:
        data = f.read()
    with open(truncated, "wb") as f:
        f.write(data[:len(data) // 2])

    with pytest.raises(ChecksumMismatch):
        verify_file(truncated, integrity="auto")


# ---------- 7. TaskCancelled 透传 ----------
def test_landsat_taskcancelled_propagates_in_download_product():
    """下载主入口的 main / fallback 两个 except 必须显式透传 TaskCancelled."""
    src = open(os.path.join(ROOT, "backend", "downloader", "landsat.py"),
               encoding="utf-8").read()
    fn_start = src.index("def download_product(")
    body = src[fn_start:]
    next_fn = body.find("\ndef ", 5)
    if next_fn > 0:
        body = body[:next_fn]
    # 至少两处 TaskCancelled: raise（主通道 + 备用通道）
    assert body.count("except TaskCancelled:") >= 2, \
        "download_product 未在所有降级分支透传 TaskCancelled"


def test_planet_taskcancelled_propagates():
    src = open(os.path.join(ROOT, "backend", "downloader", "landsat.py"),
               encoding="utf-8").read()
    start = src.index("def download_planet(")
    end = src.index("def download_product(")
    body = src[start:end]
    assert "except TaskCancelled:" in body and "raise" in body


# ---------- 8. max_bytes 上限 ----------
def test_parallel_download_rejects_oversize(tmp_path, monkeypatch):
    class FakeResp:
        status_code = 200
        headers = {"Content-Length": str(3 * 1024 * 1024 * 1024)}

        def close(self):
            pass

    monkeypatch.setattr(hu, "_safe_head", lambda *a, **kw: FakeResp())
    with pytest.raises(hu.DownloadTooLarge):
        hu.parallel_download("https://x.example.com/big", {},
                             str(tmp_path / "big"), max_bytes=1024)


def test_sentinel_auth_headers_cdse_vs_cdn():
    from backend.downloader.sentinel import _auth_headers
    cdse = _auth_headers("https://zipper.dataspace.copernicus.eu/odata/x",
                         "TOKEN")
    assert cdse.get("Authorization") == "Bearer TOKEN"
    cdn = _auth_headers("https://s3.amazonaws.com/bucket/file?sig=xx", "TOKEN")
    assert "Authorization" not in cdn
