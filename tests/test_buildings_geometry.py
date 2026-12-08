# -*- coding: utf-8 -*-
"""建筑提取的几何/参数/矢量写出测试（不依赖 SAM 权重，CI 可跑）

SAM 只负责出掩膜，真正决定成果是否可用的部分——像元尺寸换算、面积口径、
矩形吸附、跨块去重、SHP 字段与 .prj/.cpg——都在这里覆盖。
"""
import os

import numpy as np
import pytest
from rasterio.transform import from_origin
from shapely.geometry import box

from backend import buildings as B


# ---------------- 像元尺寸 ----------------
def test_px_size_projected_meters():
    """投影坐标系：Affine 的 a/e 直接就是米"""
    prof = {"transform": from_origin(500000, 4200000, 0.8, 0.8),
            "crs": "EPSG:32649", "width": 100, "height": 100}
    assert abs(B._px_size_m(prof) - 0.8) < 1e-9


def test_px_size_geographic_is_meters_not_degrees():
    """地理坐标系必须按中心纬度换算度数→米。

    若直接返回 0.0001（度），GSD 判定会把 10m 影像当成 1cm，
    进而放行本该拒绝的低分辨率数据——这是最需要防住的一处静默错误。
    """
    prof = {"transform": from_origin(109.0, 38.0, 0.0001, 0.0001),
            "crs": "EPSG:4326", "width": 100, "height": 100}
    m = B._px_size_m(prof)
    assert 8.0 < m < 12.0, f"赤道附近 0.0001° 应约 11m，实际 {m}"


def test_px_size_geographic_shrinks_with_latitude():
    """高纬同样 0.0001°，经向米数应按 cos(lat) 变小"""
    lo = {"transform": from_origin(0.0, 0.0, 0.0001, 0.0001),
          "crs": "EPSG:4326", "width": 10, "height": 10}
    hi = {"transform": from_origin(0.0, 60.0, 0.0001, 0.0001),
          "crs": "EPSG:4326", "width": 10, "height": 10}
    assert B._px_size_m(hi) < B._px_size_m(lo)


# ---------------- 面积口径 ----------------
def test_geom_metrics_projected_area():
    g = box(0, 0, 10, 20)          # 10 x 20 m
    m = B._geom_metrics(g, geographic=False, unit_factor=1.0)
    assert abs(m["area_m2"] - 200.0) < 1e-6
    assert abs(m["perim_m"] - 60.0) < 1e-6
    assert 0.0 < m["rect"] <= 1.0


def test_geom_metrics_geographic_uses_geodesic_area():
    """地理坐标系下 shapely 的 .area 是平方度，必须走测地面积"""
    g = box(109.0, 38.0, 109.001, 38.001)
    m = B._geom_metrics(g, geographic=True, unit_factor=1.0)
    # 该尺度下约 88m x 111m ≈ 9.8e3 m²，平方度只有 1e-6 量级
    assert m["area_m2"] > 5e3, f"测地面积异常：{m['area_m2']}"
    assert m["perim_m"] > 300


def test_geom_metrics_compactness_bounded():
    m = B._geom_metrics(box(0, 0, 10, 10), False, 1.0)
    assert 0.0 <= m["compact"] <= 1.0
    assert 0.0 <= m["solid"] <= 1.0


# ---------------- 矩形吸附 ----------------
def test_regularize_snaps_near_rectangle():
    """矩形度高的目标吸附到最小外接矩形，得到直角边"""
    g = box(0, 0, 40, 20)
    out, done = B._regularize(g, 0.82)
    assert done and abs(out.area - 800.0) < 1e-6


def test_regularize_keeps_irregular_shape():
    """细长 L 形不吸附：乱吸附会把厂房掰成错误轮廓"""
    from shapely.geometry import Polygon
    l_shape = Polygon([(0, 0), (60, 0), (60, 10), (10, 10), (10, 50), (0, 50)])
    out, done = B._regularize(l_shape, 0.82)
    assert not done
    assert out.equals(l_shape)


def test_regularize_disabled_returns_original():
    g = box(0, 0, 40, 20)
    out, done = B._regularize(g, 0.0)
    assert not done and out.equals(g)


# ---------------- 跨块去重 ----------------
def test_dedupe_removes_duplicate_across_tiles():
    """相邻切片重叠区会把同一栋楼各出一份，去重要按 IoU 合并"""
    a = {"geometry": box(0, 0, 10, 10), "area_m2": 100.0}
    b = {"geometry": box(0.2, 0.2, 10.2, 10.2), "area_m2": 100.0}   # IoU≈0.9
    c = {"geometry": box(50, 50, 60, 60), "area_m2": 100.0}
    out = B._dedupe([a, b, c], 0.5)
    assert len(out) == 2


def test_dedupe_drops_nested_mask():
    """SAM 多尺度会给出「整片地块」+「其中单栋楼」的嵌套掩膜"""
    outer = {"geometry": box(0, 0, 50, 50), "area_m2": 2500.0}
    inner = {"geometry": box(5, 5, 15, 15), "area_m2": 100.0}
    out = B._dedupe([outer, inner], 0.5)
    assert len(out) == 1
    assert out[0]["area_m2"] == 2500.0     # 保留大者


def test_dedupe_keeps_adjacent_distinct():
    """紧邻但不重叠的两栋楼不能被误合并"""
    a = {"geometry": box(0, 0, 10, 10), "area_m2": 100.0}
    b = {"geometry": box(10, 0, 20, 10), "area_m2": 100.0}
    assert len(B._dedupe([a, b], 0.5)) == 2


# ---------------- 切片 ----------------
def test_tiles_cover_and_overlap():
    t = B._tiles(1000, 1000, 512, 64)
    assert len(t) >= 4
    for r0, c0, r1, c1 in t:
        assert 0 <= r0 < r1 <= 1000 and 0 <= c0 < c1 <= 1000
    # 覆盖到右下角
    assert any(r1 == 1000 and c1 == 1000 for _, _, r1, c1 in t)


def test_tiles_single_when_small():
    assert B._tiles(100, 120, 1024, 64) == [(0, 0, 100, 120)]


# ---------------- 参数兜底 ----------------
def test_clean_params_clamps_illegal_values():
    p = B.clean_params({"tile_size": 8, "overlap": 99999, "points_per_side": 999,
                        "max_tiles": 99999, "model_type": "vit_z"})
    assert p["tile_size"] >= 256
    assert p["overlap"] <= p["tile_size"] // 2
    assert p["points_per_side"] <= 64
    assert p["max_tiles"] <= 400
    assert p["model_type"] == "vit_b"


def test_clean_params_ignores_unknown_keys():
    p = B.clean_params({"nonsense": 1, "area_min": 50})
    assert "nonsense" not in p
    assert p["area_min"] == 50.0


def test_clean_params_allow_coarse_truthy():
    assert B.clean_params({"allow_coarse": "true"})["allow_coarse"] is True
    assert B.clean_params({"allow_coarse": "0"})["allow_coarse"] is False


def test_params_payload_exposes_thresholds():
    d = B.params_payload()
    assert d["coarse_gsd_m"] == B.COARSE_GSD_M
    assert "AREA_M2" in d["fields"]
    assert len("QUALITY") <= 10 and len("NDVI_MEAN") <= 10   # DBF 字段名限制


# ---------------- 语义过滤 ----------------
def test_keep_labels_rejects_vegetation_and_water():
    """阈值判定：高 NDVI（植被）与过低亮度（水/阴影）都要被排除"""
    p = B._default_params()
    cnt = np.array([0, 1000, 1000, 1000], float)
    nd_mean = np.array([0.0, 0.03, 0.75, 0.05])      # 0/建筑/植被/建筑
    br_mean = np.array([0.0, 0.30, 0.10, 0.005])     # 0/亮/中/极暗
    ok = B._keep_labels(cnt, nd_mean, br_mean, 0.64, p)
    assert not ok[0]
    assert ok[1]
    assert not ok[2], "NDVI 0.75 的植被应被排除"
    assert not ok[3], "亮度 0.005 的水面/阴影应被排除"


def test_keep_labels_area_bounds():
    p = B._default_params()
    p["area_min"], p["area_max"] = 20.0, 1000.0
    cnt = np.array([0, 10, 1000, 100000], float)     # 6.4 / 640 / 64000 m²
    ok = B._keep_labels(cnt, np.zeros(4), np.full(4, 0.3), 0.64, p)
    assert not ok[1] and ok[2] and not ok[3]


# ---------------- 矢量写出 ----------------
def _items():
    return [{
        "geometry": box(500000, 4200000, 500050, 4200020),
        "area_m2": 1000.0, "perim_m": 140.0, "compact": 0.64, "solid": 1.0,
        "rect": 1.0, "ndvi": 0.05, "bright": 0.3, "score": 1.0,
        "regularized": True, "quality": "ok",
    }]


def test_write_vector_creates_all_sidecars(tmp_path):
    """SHP 必须带 .prj（坐标系）与 .cpg（UTF-8），否则 ArcGIS 打开会乱码/丢投影"""
    paths = B._write_vector(_items(), "EPSG:32649", str(tmp_path))
    for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg", ".geojson"):
        assert os.path.exists(paths["shp"].replace(".shp", ext)), f"缺 {ext}"
    assert len(paths["geojson_features"]) == 1


def test_write_vector_reprojects_geojson_to_wgs84(tmp_path):
    """SHP 用源坐标系，GeoJSON 预览必须转 4326 才能叠到 Leaflet 上"""
    paths = B._write_vector(_items(), "EPSG:32649", str(tmp_path))
    coords = paths["geojson_features"][0]["geometry"]["coordinates"][0][0]
    assert 100 < coords[0] < 120 and 30 < coords[1] < 45, f"未转经纬度：{coords}"


def test_write_vector_empty_ok(tmp_path):
    paths = B._write_vector([], "EPSG:32649", str(tmp_path))
    assert paths["geojson_features"] == []


def test_zip_shp_contains_all_parts(tmp_path):
    B._write_vector(_items(), "EPSG:32649", str(tmp_path))
    zp = B._zip_shp(str(tmp_path))
    import zipfile
    with zipfile.ZipFile(zp) as z:
        names = " ".join(z.namelist())
    for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
        assert ext in names


# ---------------- 场景分辨率预检 ----------------
def test_scene_resolution_reports_coarse(monkeypatch, tmp_path):
    """30m 影像必须被判为 coarse，前端据此拦住提交"""
    import rasterio
    p = str(tmp_path / "red.tif")
    with rasterio.open(p, "w", driver="GTiff", width=8, height=8, count=1,
                       dtype="float32", crs="EPSG:32649",
                       transform=from_origin(500000, 4200000, 30, 30)) as dst:
        dst.write(np.zeros((8, 8), np.float32), 1)
    monkeypatch.setattr(B, "get_scene", lambda sid: {
        "scene_id": sid, "bands": {"red": p, "nir": p}})
    info = B.scene_resolution("x")
    assert info["quality"] == "coarse"
    assert info["gsd_m"] == pytest.approx(30.0, abs=0.01)


def test_scene_resolution_missing_scene(monkeypatch):
    monkeypatch.setattr(B, "get_scene", lambda sid: None)
    with pytest.raises(RuntimeError):
        B.scene_resolution("nope")
