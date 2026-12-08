"""检索下载全链路复检加固测试（多专家会诊本轮新增）

覆盖专家发现的「假通过」缺口与本轮优化：
1. M2M 主通道成功时不注入 note、不调用备用通道（原测试全伪造登录失败）。
2. 主备通道均失败时返回 500 且错误体含两路原因。
3. M2M 全局限速 + api_key 复用（一次检索只登录一次）。
4. 快视图缓存 LRU 单条淘汰（不再满则全清）、singleflight 并发去重。
5. PC 备用检索 L1 名称还原（_B2.TIF）与 L2 均正确。
6. search_planet 的 STAC 请求体契约（结束日包含 / cloud_cover / limit 钳制）。
"""
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402
from backend.app import app  # noqa: E402
from backend.downloader import landsat  # noqa: E402

client = TestClient(app)


def _search_payload(level="L2"):
    return {
        "source": "landsat", "level": level,
        "bbox": [109.3, 38.3, 109.8, 38.8],
        "start": "2026-01-01", "end": "2026-12-31",
        "max_cloud": 20, "min_coverage": 0, "limit": 50,
    }


# ---------- 1. 主通道成功：不注入 note、不调备用 ----------

def test_m2m_primary_success_uses_no_fallback(monkeypatch):
    import backend.app as appmod

    login_calls = {"n": 0}
    logout_calls = {"n": 0}

    class FakeClient:
        def login(self):
            login_calls["n"] += 1

        def logout(self):
            logout_calls["n"] += 1

        def search(self, *a, **k):
            return [{"id": "LC09_L2SP_127034_20261128_02_T1",
                     "name": "LC09_L2SP_127034_20261128_20261130_02_T1",
                     "source": "landsat", "date": "2026-11-28"}]

    def should_not_call(*a, **k):
        raise AssertionError("主通道成功时不应调用备用通道")

    monkeypatch.setattr(appmod.landsat, "M2MClient", FakeClient)
    monkeypatch.setattr(appmod.landsat, "search_planet", should_not_call)
    r = client.post("/api/search", json=_search_payload("L2"))
    assert r.status_code == 200
    data = r.json()
    assert len(data) == 1
    assert "note" not in data[0]
    assert r.headers.get("X-Search-Hint") is None
    assert login_calls["n"] == 1 and logout_calls["n"] == 1


# ---------- 2. 主备均失败：500 且错误体含两路原因 ----------

def test_both_channels_fail_returns_500_with_detail(monkeypatch):
    import backend.app as appmod

    class FakeClient:
        def login(self):
            raise RuntimeError("主通道宕机")

        def logout(self):
            pass

    def fake_pc(*a, **k):
        raise RuntimeError("备用通道宕机")

    monkeypatch.setattr(appmod.landsat, "M2MClient", FakeClient)
    monkeypatch.setattr(appmod.landsat, "search_planet", fake_pc)
    r = client.post("/api/search", json=_search_payload("L2"))
    assert r.status_code == 500
    body = r.json().get("detail", "")
    assert "主通道宕机" in body and "备用通道宕机" in body


# ---------- 3. 全局 api_key 复用：一次检索只登录一次 ----------

def test_m2m_login_reuses_cached_key(monkeypatch):
    landsat._M2M_KEY.update(key=None, exp=0.0, token=None)
    landsat._M2M_RATE.update(last=0.0)

    login_calls = {"n": 0}

    def fake_call(self, endpoint, payload, retries=3, timeout=45):
        if endpoint == "login-token":
            login_calls["n"] += 1
            return "FAKE_KEY"
        raise AssertionError(f"意外端点 {endpoint}")

    monkeypatch.setattr(landsat.M2MClient, "_call", fake_call)
    monkeypatch.setattr(landsat, "load_credentials",
                        lambda: {"landsat_username": "u", "landsat_token": "tok"})

    c1 = landsat.M2MClient()
    c1.login()
    c2 = landsat.M2MClient()
    c2.login()
    assert login_calls["n"] == 1, "同一 token 在 TTL 内应复用 api_key"
    assert c2.api_key == "FAKE_KEY"

    # 凭据变更应触发重新登录
    monkeypatch.setattr(landsat, "load_credentials",
                        lambda: {"landsat_username": "u", "landsat_token": "tok2"})
    c3 = landsat.M2MClient()
    c3.login()
    assert login_calls["n"] == 2


# ---------- 4. 缓存 LRU 单条淘汰（不全清） ----------

def test_qk_cache_evicts_one_not_clear_all(monkeypatch):
    landsat._qk_cache.clear()
    landsat._qk_inflight.clear()
    monkeypatch.setattr(landsat, "_QK_MAX", 2)   # 上限 2 景 -> 缓存上限 4 条（按 size）
    landed = {"n": 0}

    class FakeResp:
        status_code = 200
        content = b"\x89PNG\r\n\x1a\n" + b"x" * 500

    class FakeSession:
        def get(self, url, params=None, timeout=None):
            return FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(landsat, "_pc_session", lambda: FakeSession())
    monkeypatch.setattr(landsat, "_compress_quicklook", lambda data, max_side=1024: data)

    names = ["LC09_L2SP_127034_20261128_02_T1",
             "LC09_L2SP_127035_20261128_02_T1",
             "LC09_L2SP_127036_20261128_02_T1"]
    for n in names:
        landsat.fetch_quicklook(n, size="full")
        landed["n"] += 1
    # 3 次 full 请求，上限 4 条，不应触发淘汰
    assert len(landsat._qk_cache) == 3
    # 再塞满到 4 条后第 5 次，只应淘汰 1 条（总数维持 4），不是清零
    landsat.fetch_quicklook(names[0], size="thumb")
    landsat.fetch_quicklook(names[1], size="thumb")
    before = len(landsat._qk_cache)
    landsat.fetch_quicklook(names[2], size="thumb")
    assert len(landsat._qk_cache) == 4, "LRU 淘汰后缓存应保持在上限，而非被全清"
    assert before == 4
    landsat._qk_cache.clear()
    landsat._qk_inflight.clear()


# ---------- 5. singleflight 并发去重 ----------

def test_qk_singleflight_dedups_concurrent(monkeypatch):
    landsat._qk_cache.clear()
    landsat._qk_inflight.clear()
    barrier = threading.Barrier(6)
    calls = {"n": 0}

    class FakeResp:
        status_code = 200
        content = b"\x89PNG\r\n\x1a\n" + b"x" * 500

    class FakeSession:
        def get(self, url, params=None, timeout=None):
            calls["n"] += 1
            return FakeResp()

        def close(self):
            pass

    def slow_session():
        return FakeSession()

    monkeypatch.setattr(landsat, "_pc_session", slow_session)
    monkeypatch.setattr(landsat, "_compress_quicklook", lambda data, max_side=1024: data)

    results = []

    def worker():
        barrier.wait()
        results.append(landsat.fetch_quicklook(
            "LC09_L2SP_127034_20261128_02_T1", size="thumb"))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls["n"] == 1, "同一景 6 个并发请求应只回源 1 次"
    assert len(results) == 6 and all(r == results[0] for r in results)
    landsat._qk_cache.clear()
    landsat._qk_inflight.clear()


# ---------- 6. L1/L2 名称还原 + STAC 请求体契约 ----------

def test_pc_name_restore_l1_and_l2():
    # L1(TOA)：_B2.TIF；L2(SR)：_SR_B2.TIF
    l1 = landsat._pc_product_name({"assets": {
        "blue": {"href": "http://x/LC08_L1TP_127033_20261120_20261124_02_T1_B2.TIF"}}})
    l2 = landsat._pc_product_name({"assets": {
        "blue": {"href": "http://x/LC09_L2SP_127034_20261128_20261130_02_T1_SR_B2.TIF"}}})
    assert l1 == "LC08_L1TP_127033_20261120_20261124_02_T1"
    assert l2 == "LC09_L2SP_127034_20261128_20261130_02_T1"


def test_search_planet_stac_contract(monkeypatch):
    captured = {}

    class FakeResp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"features": []}

    class FakeSession:
        def post(self, url, json=None, timeout=None):
            captured["url"] = url
            captured["body"] = json
            return FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(landsat, "_pc_session", lambda: FakeSession())
    landsat.search_planet([109.3, 38.3, 109.8, 38.8], "2026-01-01", "2026-01-05",
                          max_cloud=15, limit=999, level="L2")
    body = captured["body"]
    # 结束日必须包含当天（右端次日 00:00）
    assert body["datetime"] == "2026-01-01T00:00:00Z/2026-01-06T00:00:00Z"
    assert body["query"]["eo:cloud_cover"]["lte"] == 15.0
    assert body["limit"] == 100, "limit 应钳制到 STAC 上限 100"
    assert body["collections"] == ["landsat-c2-l2"]
