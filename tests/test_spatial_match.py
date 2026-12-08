"""SHP × 边界 空间匹配回归测试

覆盖：覆盖度双基准、内联 geojson / aoi_id 两种边界、阈值筛选、无交集、
点/线要素、导出 CSV/GeoJSON、非 WGS84 坐标拒绝、要素上限。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402
from backend.app import app  # noqa: E402
from backend import spatial_match as sm  # noqa: E402

client = TestClient(app)

BOUNDARY = {
    "type": "Polygon",
    "coordinates": [[[109, 38], [110, 38], [110, 39], [109, 39], [109, 38]]],
}


def _poly(x1, y1, x2, y2, name):
    return {
        "type": "Feature", "properties": {"name": name, "code": 100 + len(name)},
        "geometry": {"type": "Polygon", "coordinates": [
            [[x1, y1], [x2, y1], [x2, y2], [x1, y2], [x1, y1]]]},
    }


def _features():
    return {"type": "FeatureCollection", "features": [
        _poly(109.2, 38.2, 109.4, 38.4, "完全在内"),       # 100% 要素覆盖
        _poly(109.8, 38.8, 110.2, 39.2, "跨边界"),          # 约 25% 要素覆盖
        _poly(112, 40, 112.2, 40.2, "完全在外"),            # 0%
    ]}


def test_match_feature_basis_inline():
    r = client.post("/api/spatial-match", json={
        "features": _features(), "clip": {"geojson": BOUNDARY},
        "basis": "feature", "min_coverage": 50})
    assert r.status_code == 200
    d = r.json()
    assert d["total"] == 3
    assert d["matched"] == 1
    assert d["basis"] == "feature"
    assert d["match_id"]
    by_name = {it["name"]: it for it in d["items"]}
    assert by_name["完全在内"]["coverage"] == 100.0
    assert by_name["完全在内"]["matched"] is True
    assert by_name["跨边界"]["matched"] is False
    assert 0 < by_name["跨边界"]["coverage"] < 50
    assert by_name["完全在外"]["coverage"] == 0.0
    assert by_name["完全在内"]["area_km2"] > 0
    assert by_name["完全在内"]["props"]["code"] == 104  # 属性透传


def test_match_boundary_basis():
    r = client.post("/api/spatial-match", json={
        "features": _features(), "clip": {"geojson": BOUNDARY},
        "basis": "boundary", "min_coverage": 1})
    assert r.status_code == 200
    d = r.json()
    assert d["basis"] == "boundary"
    by_name = {it["name"]: it for it in d["items"]}
    # 完全在内要素覆盖边界约 4%，跨边界约 4%（同级），均 > 1%
    assert by_name["完全在内"]["aoi_coverage"] > 1
    assert by_name["跨边界"]["aoi_coverage"] > 1
    assert by_name["完全在外"]["aoi_coverage"] == 0


def test_match_aoi_id_clip():
    up = client.post("/api/aoi", files={
        "file": ("b.geojson", __import__("json").dumps(BOUNDARY), "application/geo+json")})
    assert up.status_code == 200
    aid = up.json()["id"]
    r = client.post("/api/spatial-match", json={
        "features": _features(), "clip": {"aoi_id": aid},
        "basis": "feature", "min_coverage": 50})
    assert r.status_code == 200
    assert r.json()["matched"] == 1
    client.delete(f"/api/aoi/{aid}")


def test_match_no_intersection_returns_200():
    features = {"type": "FeatureCollection", "features": [_poly(120, 50, 121, 51, "远")]}
    r = client.post("/api/spatial-match", json={
        "features": features, "clip": {"geojson": BOUNDARY}, "min_coverage": 1})
    assert r.status_code == 200
    assert r.json()["matched"] == 0
    assert r.json()["items"][0]["coverage"] == 0


def test_match_point_and_line():
    features = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"name": "点"}, "geometry": {"type": "Point", "coordinates": [109.5, 38.5]}},
        {"type": "Feature", "properties": {"name": "线"}, "geometry": {"type": "LineString", "coordinates": [[109.1, 38.5], [109.9, 38.5]]}},
    ]}
    r = client.post("/api/spatial-match", json={
        "features": features, "clip": {"geojson": BOUNDARY}, "basis": "feature", "min_coverage": 50})
    assert r.status_code == 200
    by_name = {it["name"]: it for it in r.json()["items"]}
    assert by_name["点"]["coverage"] == 100.0          # 点在内 → 100
    assert by_name["点"]["aoi_coverage"] is None        # 点无面积比
    assert by_name["线"]["coverage"] == 100.0          # 线完全在内


def test_match_rejects_projected_coords():
    # CGCS2000 / UTM 投影坐标（非经纬度）应被拒绝并提示
    features = {"type": "FeatureCollection", "features": [
        _poly(400000, 4200000, 401000, 4201000, "投影坐标")]}
    r = client.post("/api/spatial-match", json={
        "features": features, "clip": {"geojson": BOUNDARY}, "min_coverage": 50})
    assert r.status_code == 400
    assert "WGS84" in r.json()["detail"]


def test_match_bad_params():
    base = {"features": _features(), "clip": {"geojson": BOUNDARY}}
    assert client.post("/api/spatial-match", json={**base, "min_coverage": 150}).status_code == 422
    assert client.post("/api/spatial-match", json={**base, "basis": "bad"}).status_code == 422
    assert client.post("/api/spatial-match", json={"features": _features(), "clip": {}}).status_code == 400


def test_export_csv_and_geojson():
    r = client.post("/api/spatial-match", json={
        "features": _features(), "clip": {"geojson": BOUNDARY}, "min_coverage": 0})
    mid = r.json()["match_id"]
    csv = client.get(f"/api/spatial-match/export?match_id={mid}&format=csv")
    assert csv.status_code == 200
    assert csv.text.startswith("\ufeff")              # BOM 兼容 Excel
    assert "完全在内" in csv.text and "属性:name" in csv.text
    assert "attachment" in csv.headers["content-disposition"]
    gj = client.get(f"/api/spatial-match/export?match_id={mid}&format=geojson")
    assert gj.status_code == 200
    d = gj.json()
    assert d["type"] == "FeatureCollection"
    assert d["features"][0]["properties"]["coverage_feature_pct"] is not None
    assert "matched" in d["features"][0]["properties"]


def test_export_bad_id():
    r = client.get("/api/spatial-match/export?match_id=notexist&format=csv")
    assert r.status_code == 400


def test_match_feas_upper_limit():
    feats = [_poly(109.2, 38.2, 109.3, 38.3, f"F{i}") for i in range(sm.MAX_FEATURES + 1)]
    r = client.post("/api/spatial-match", json={
        "features": {"type": "FeatureCollection", "features": feats},
        "clip": {"geojson": BOUNDARY}, "min_coverage": 50})
    assert r.status_code == 400
    assert "上限" in r.json()["detail"]
