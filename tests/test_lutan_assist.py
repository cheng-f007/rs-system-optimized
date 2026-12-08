"""陆探一号检索助手回归测试：下线下载通道 + 生成官网检索引导

固化本轮改造：剔除「订单链接自动下载」，改为 CRESDA 官网检索引导助手
（CRESDA 无公开检索 API，不能在线检索全量目录）。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402
from backend.app import app  # noqa: E402

client = TestClient(app)


def test_lutan_assist_ok():
    r = client.post("/api/lutan/assist", json={
        "bbox": [109.0, 38.0, 110.0, 39.0],
        "start": "2024-01-01", "end": "2024-12-31",
        "max_cloud": 20, "min_coverage": 90})
    assert r.status_code == 200
    d = r.json()
    assert d["cresda_url"] == "https://data.cresda.cn/#/mapSearch"
    assert "credsda_url" not in d  # 旧拼写键不应再出现
    assert len(d["checklist"]) >= 4
    labels = [c["label"] for c in d["checklist"]]
    assert "空间范围" in labels and "云量" in labels and "最低重叠度" in labels
    # SAR 云量不适用，不得标为 0（会被误读为实测无云）
    cloud = next(c for c in d["checklist"] if c["label"] == "云量")
    assert "不适用" in cloud["value"]


def test_lutan_assist_bad_bbox():
    r = client.post("/api/lutan/assist", json={
        "bbox": [110, 39, 109, 38], "start": "2024-01-01", "end": "2024-12-31"})
    assert r.status_code == 400


def test_lutan_assist_date_order():
    r = client.post("/api/lutan/assist", json={
        "bbox": [109, 38, 110, 39], "start": "2024-12-31", "end": "2024-01-01"})
    assert r.status_code == 400


def test_insar_download_route_removed():
    """订单链接自动下载路由已下线（405/404，非 200）"""
    r = client.post("/api/insar/download", json={"url": "http://example.com/a.zip"})
    assert r.status_code in (404, 405)


def test_import_and_scenes_routes_alive():
    """导入能力与场景列表保留（InSAR 链路依赖）"""
    assert client.get("/api/insar/scenes").status_code == 200
    assert client.get("/api/insar/info").status_code == 200


def test_ramps_route_removed():
    """色带切换功能已下线：对外色带清单/重着色接口不再提供"""
    assert client.get("/api/ramps").status_code == 404
    assert client.get("/api/recolor/FAKE/NDVI?ramp=veg").status_code == 404
