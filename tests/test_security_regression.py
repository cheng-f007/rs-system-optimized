"""安全与契约回归测试（对应全系统审查 P0/P1 修复）。

覆盖：
- /api/fs/mkdir 父目录黑名单校验（原可在 /etc 建目录）
- SSRF：_safe_get 逐跳校验重定向
- /api/preprocess 多景拒绝、/api/diff 同景拒绝、/api/timeseries 单景拒绝
"""
import pytest
from fastapi.testclient import TestClient

from backend.app import app
from backend.downloader.http_utils import _safe_get, UnsafeRedirect

client = TestClient(app)


# ---------- P0-1: fs/mkdir 路径校验 ----------
@pytest.mark.parametrize("parent", ["/etc", "/root/.ssh", "/root/.aws"])
def test_mkdir_blacklist(parent):
    r = client.post("/api/fs/mkdir", json={"parent": parent, "name": "rssys_probe"})
    assert r.status_code == 403, (parent, r.status_code, r.json())


def test_mkdir_rejects_traversal_name():
    r = client.post("/api/fs/mkdir", json={"parent": "/tmp", "name": "../evil"})
    assert r.status_code == 400


# ---------- P0-3: SSRF 逐跳校验 ----------
def test_safe_get_rejects_unsafe_redirect(monkeypatch):
    import requests
    from unittest.mock import Mock

    r302 = Mock(status_code=302,
                headers={"Location": "http://169.254.169.254/latest/meta-data"})
    r302.close = Mock()

    def fake_validate(url):
        if "169.254" in url:
            raise RuntimeError("拒绝内网地址")
        return url

    monkeypatch.setattr(requests, "get", lambda *a, **k: r302)
    with pytest.raises(RuntimeError, match="拒绝内网"):
        _safe_get("http://example.com/f.zip", {}, validate=fake_validate)


def test_safe_get_no_validate_still_disables_auto_redirect(monkeypatch):
    """无 validate 时也必须逐跳处理重定向（禁用自动跟随），以跨主机剥离 Bearer。

    本轮安全加固后，_safe_get 不再依赖 requests 自动重定向：无论是否提供
    validate，都用 allow_redirects=False 逐跳复核。这样 CDSE/PC 302 到第三方
    CDN 时能剥离 Authorization，杜绝令牌外泄。旧断言「未启用保护时行为不变」
    与被修复的漏洞冲突，故更新为验证保护始终生效。
    """
    import requests
    from unittest.mock import Mock
    sentinel = Mock(status_code=200, headers={})
    captured = {}

    def fake_get(url, **kw):
        captured.update(kw)
        return sentinel

    monkeypatch.setattr(requests, "get", fake_get)
    out = _safe_get("http://example.com/f.zip", {"Authorization": "Bearer T"})
    assert out is sentinel
    assert captured.get("allow_redirects") is False  # 保护始终启用


# ---------- P1: API 参数校验 ----------
def test_preprocess_reject_multiple_scenes():
    r = client.post("/api/preprocess", json={"scene_ids": ["A", "B"]})
    assert r.status_code == 400
    assert "只支持一景" in r.json()["detail"]


def test_diff_reject_same_scene():
    r = client.post("/api/diff", json={"scene_a": "X", "scene_b": "X",
                                       "index": "NDVI"})
    assert r.status_code == 400
    assert "不同" in r.json()["detail"]


def test_timeseries_reject_single_scene():
    r = client.post("/api/timeseries", json={"scene_ids": ["X"], "index": "NDVI"})
    assert r.status_code == 400
    assert "至少" in r.json()["detail"]
