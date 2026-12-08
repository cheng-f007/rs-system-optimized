"""Landsat 快视图代理 + L1 备用通道提示 回归测试

固化两处修复：
1. M2M 主通道的 landsatlook 快视图强制跳 ERS 登录页导致浏览器裂图。
   后端新增 /api/browse/landsat/{name}，改用 Planetary Computer 匿名 preview。
2. L1 + 备用通道时公共镜像只有 Landsat 1-5（1972-2013），无 L8/9 的 L1，
   检索响应头返回 X-Search-Hint=landsat-l1-fallback 供前端给出明确提示。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402
from backend.app import app  # noqa: E402
from backend.downloader import landsat  # noqa: E402

client = TestClient(app)


# ---------- 产品名 -> PC item id ----------

def test_pc_item_id_strips_processing_date():
    assert landsat.pc_item_id("LC09_L2SP_127034_20261128_20261130_02_T1") == \
        "LC09_L2SP_127034_20261128_02_T1"


def test_pc_item_id_idempotent_on_short_id():
    assert landsat.pc_item_id("LC09_L2SP_127034_20261128_02_T1") == \
        "LC09_L2SP_127034_20261128_02_T1"


def test_pc_item_id_empty():
    assert landsat.pc_item_id(None) == ""


# ---------- 快视图候选（L1 -> L2SP 转换） ----------

def test_candidates_l2_first_is_pc_l2():
    c = landsat._quicklook_candidates("LC09_L2SP_127034_20261128_20261130_02_T1")
    assert c[0] == ("landsat-c2-l2", "LC09_L2SP_127034_20261128_02_T1")


def test_candidates_l1_includes_l2sp_conversion():
    c = landsat._quicklook_candidates("LC08_L1TP_127033_20261120_20261124_02_T1")
    pairs = set(c)
    assert ("landsat-c2-l2", "LC08_L2SP_127033_20261120_02_T1") in pairs


# ---------- 路由：快视图代理 ----------

def test_browse_route_uses_proxy(monkeypatch):
    calls = {}

    def fake_fetch(name, timeout=90, size="full"):
        calls["name"] = name
        calls["size"] = size
        return b"\x89PNG\r\n\x1a\n" + b"x" * 200

    monkeypatch.setattr(landsat, "fetch_quicklook", fake_fetch)
    r = client.get("/api/browse/landsat/LC09_L2SP_127034_20261128_02_T1")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/png")
    assert calls["name"] == "LC09_L2SP_127034_20261128_02_T1"
    assert calls["size"] == "full"


def test_browse_route_thumb_size(monkeypatch):
    """size=thumb 应透传到 fetch_quicklook"""
    calls = {}

    def fake_fetch(name, timeout=90, size="full"):
        calls["size"] = size
        return b"\xff\xd8\xff" + b"x" * 200

    monkeypatch.setattr(landsat, "fetch_quicklook", fake_fetch)
    r = client.get("/api/browse/landsat/LC09_L2SP_127034_20261128_02_T1?size=thumb")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/jpeg")
    assert calls["size"] == "thumb"


def test_browse_route_invalid_size_falls_back_to_full(monkeypatch):
    calls = {}

    def fake_fetch(name, timeout=90, size="full"):
        calls["size"] = size
        return b"\xff\xd8\xff" + b"x" * 200

    monkeypatch.setattr(landsat, "fetch_quicklook", fake_fetch)
    r = client.get("/api/browse/landsat/LC09_L2SP_127034_20261128_02_T1?size=bogus")
    assert r.status_code == 200
    assert calls["size"] == "full"


def test_browse_route_404_on_failure(monkeypatch):
    def fake_fetch(name, timeout=90, size="full"):
        raise RuntimeError("PC 无该景快视图")

    monkeypatch.setattr(landsat, "fetch_quicklook", fake_fetch)
    r = client.get("/api/browse/landsat/NO_SUCH_SCENE")
    assert r.status_code == 404


# ---------- 检索：L1 + 备用通道提示头 ----------

def test_l1_fallback_hint_header(monkeypatch):
    """L1 走备用通道时返回提示头"""
    import backend.app as appmod

    class FakeClient:
        def login(self):
            raise RuntimeError("未配置 M2M 账号")

        def logout(self):
            pass

    def fake_pc(*a, **k):
        return []   # 公共镜像查不到 L8/9 的 L1

    monkeypatch.setattr(appmod.landsat, "M2MClient", FakeClient)
    monkeypatch.setattr(appmod.landsat, "search_planet", fake_pc)
    r = client.post("/api/search", json={
        "source": "landsat", "level": "L1",
        "bbox": [109.3, 38.3, 109.8, 38.8],
        "start": "2026-01-01", "end": "2026-12-31",
        "max_cloud": 20, "min_coverage": 0, "limit": 50,
    })
    assert r.status_code == 200
    assert r.headers.get("X-Search-Hint") == "landsat-l1-fallback"


def test_l2_fallback_no_hint_header(monkeypatch):
    """L2 走备用通道不应带 L1 提示头"""
    import backend.app as appmod

    class FakeClient:
        def login(self):
            raise RuntimeError("未配置 M2M 账号")

        def logout(self):
            pass

    def fake_pc(*a, **k):
        return []

    monkeypatch.setattr(appmod.landsat, "M2MClient", FakeClient)
    monkeypatch.setattr(appmod.landsat, "search_planet", fake_pc)
    r = client.post("/api/search", json={
        "source": "landsat", "level": "L2",
        "bbox": [109.3, 38.3, 109.8, 38.8],
        "start": "2026-01-01", "end": "2026-12-31",
        "max_cloud": 20, "min_coverage": 0, "limit": 50,
    })
    assert r.status_code == 200
    assert r.headers.get("X-Search-Hint") is None


# ---------- 前端：确认使用代理而非 landsatlook ----------

def test_frontend_uses_browse_proxy():
    with open(os.path.join(ROOT, "frontend", "app.js"), encoding="utf-8") as f:
        js = f.read()
    assert "/api/browse/landsat/" in js
    assert "landsat-l1-fallback" in js
    # 不应再直接把 landsatlook 直链塞进图册
    assert "landsatlook.usgs.gov" not in js


def test_frontend_thumb_uses_size_param():
    """图册缩略图应用 size=thumb，避免每张下载 3.6MB 原图"""
    with open(os.path.join(ROOT, "frontend", "app.js"), encoding="utf-8") as f:
        js = f.read()
    assert "?size=thumb" in js
    assert "thumbSrc" in js and "fullSrc" in js


# ---------- 快视图尺寸缓存分离 ----------

def test_fetch_quicklook_cache_keyed_by_size(monkeypatch):
    """thumb 与 full 缓存应分开，且 PC 请求参数带 width"""
    landsat._qk_cache.clear()
    seen_params = {}

    class FakeResp:
        status_code = 200
        content = b"\x89PNG\r\n\x1a\n" + b"x" * 500

    class FakeSession:
        def get(self, url, params=None, timeout=None):
            seen_params.update(params or {})
            return FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(landsat, "_pc_session", lambda: FakeSession())
    monkeypatch.setattr(landsat, "_compress_quicklook",
                        lambda data, max_side=1024: data + b"J" * 10)

    name = "LC09_L2SP_127034_20261128_20261130_02_T1"
    landsat.fetch_quicklook(name, size="thumb")
    assert seen_params.get("width") == landsat._QK_THUMB_WIDTH
    assert any(k[1] == "thumb" for k in landsat._qk_cache)
    landsat.fetch_quicklook(name, size="full")
    assert any(k[1] == "full" for k in landsat._qk_cache)
    assert len(landsat._qk_cache) == 2
    landsat._qk_cache.clear()


def test_fetch_quicklook_full_no_width_param(monkeypatch):
    """full 模式不应传 width 参数（下载原图保证清晰度）"""
    landsat._qk_cache.clear()
    seen_params = {}

    class FakeResp:
        status_code = 200
        content = b"\x89PNG\r\n\x1a\n" + b"x" * 500

    class FakeSession:
        def get(self, url, params=None, timeout=None):
            seen_params.update(params or {})
            return FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(landsat, "_pc_session", lambda: FakeSession())
    monkeypatch.setattr(landsat, "_compress_quicklook", lambda data, max_side=1024: data)

    landsat.fetch_quicklook("LC09_L2SP_127034_20261128_20261130_02_T1", size="full")
    assert "width" not in seen_params
    landsat._qk_cache.clear()
