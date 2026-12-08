# -*- coding: utf-8 -*-
"""建筑提取端到端测试（SAM 真实推理）

需要 375MB 的 sam_vit_b 权重，CI 上没有该文件 → 自动跳过。
本地跑法：python -c "from samgeo import SamGeo; SamGeo('vit_b')" 会自动下载到 models/。

这里刻意用「已知尺寸的矩形建筑 + 一块高 NDVI 植被」做真值对照：
既验证几何精度（面积误差），也验证语义过滤真的把植被挡住了——
只数多边形个数是不够的，植被要是混进来个数也会对不上。
"""
import os

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from backend import buildings as B

MODEL = os.path.join(B.MODEL_DIR, "sam_vit_b_01ec64.pth")
pytestmark = pytest.mark.skipif(
    not os.path.exists(MODEL),
    reason="未下载 SAM 权重，跳过端到端推理测试（models/sam_vit_b_01ec64.pth）")

GSD = 0.8
N = 320
SOIL = (0.17, 0.19, 0.15, 0.24)
ROOF = (0.31, 0.31, 0.31, 0.33)
PLANT = (0.04, 0.09, 0.03, 0.42)
# (行0, 列0, 高, 宽) 单位像元 → 20x40m 与 24x24m
TRUTH = [(30, 40, 25, 50), (170, 200, 30, 30)]
VEG = (60, 220, 60, 60)


# points_per_side 不能设得太小：8×8 时采样点间距 40px，比目标本身还粗，
# 实测会漏掉 20x40m 的厂房。16 是本模块能稳定工作的下限（默认值取 16）。
def _scene(tmp_path):
    prof = dict(driver="GTiff", width=N, height=N, count=1, dtype="float32",
                crs="EPSG:32649",
                transform=from_origin(500000.0, 4200000.0, GSD, GSD))
    base = np.zeros((N, N, 4), np.float32)
    for i in range(4):
        base[..., i] = SOIL[i]
    for r, c, h, w in TRUTH:
        base[r:r + h, c:c + w, :] = ROOF
    r, c, h, w = VEG
    base[r:r + h, c:c + w, :] = PLANT
    base += np.random.default_rng(3).normal(0, 0.004, base.shape).astype(np.float32)
    bands = {}
    for i, key in enumerate(("red", "green", "blue", "nir")):
        p = str(tmp_path / f"{key}.tif")
        with rasterio.open(p, "w", **prof) as dst:
            dst.write(base[..., i].astype(np.float32), 1)
        bands[key] = p
    return {"scene_id": "SYN", "name": "合成", "source": "uploaded",
            "date": "2026-01-01", "cloud": 0, "root": str(tmp_path),
            "bands": bands, "has_thermal": False}


def test_extract_detects_buildings_and_rejects_vegetation(tmp_path, monkeypatch):
    scene = _scene(tmp_path)
    monkeypatch.setattr(B, "get_scene", lambda sid: scene if sid == "SYN" else None)
    monkeypatch.setattr(B, "results_base", lambda s: str(tmp_path / "results"))

    info = B.extract("SYN", None, {}, None,
                     {"points_per_side": 16, "tile_size": 1024}, lambda p, m="": None)

    assert info["quality"] == "ok"
    assert info["gsd_m"] == pytest.approx(GSD, abs=0.01)

    got = sorted((f["properties"]["AREA_M2"] for f in info["features"]), reverse=True)
    exp = sorted((h * w * GSD * GSD for r, c, h, w in TRUTH), reverse=True)
    assert len(got) == len(exp), f"要素数不符：真值 {len(exp)}，检出 {len(got)}（{got}）"
    for g, e in zip(got, exp):
        assert abs(g - e) / e < 0.10, f"面积误差过大：检出 {g:.1f}，真值 {e:.1f}"

    # 植被块不得出现在成果里
    ndvi = [f["properties"]["NDVI_MEAN"] for f in info["features"]]
    assert all(v is None or v < 0.30 for v in ndvi), f"高 NDVI 目标未被过滤：{ndvi}"

    for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
        assert os.path.exists(info["shp"].replace(".shp", ext))


def test_extract_refuses_coarse_gsd(tmp_path, monkeypatch):
    """10m 级影像必须被拒绝，除非显式 allow_coarse

    这是本模块最重要的行为契约：宁可报错，也不输出看起来像建筑、
    实际对不上的多边形。
    """
    import rasterio as rio
    from rasterio.transform import from_origin as fo
    bands = {}
    for key in ("red", "green", "blue", "nir"):
        p = str(tmp_path / f"{key}.tif")
        with rio.open(p, "w", driver="GTiff", width=32, height=32, count=1,
                      dtype="float32", crs="EPSG:32649",
                      transform=fo(500000.0, 4200000.0, 10.0, 10.0)) as dst:
            dst.write(np.full((32, 32), 0.2, np.float32), 1)
        bands[key] = p
    scene = {"scene_id": "C10", "name": "10m", "source": "uploaded",
             "date": "2026-01-01", "cloud": 0, "root": str(tmp_path),
             "bands": bands, "has_thermal": False}
    monkeypatch.setattr(B, "get_scene", lambda sid: scene)
    monkeypatch.setattr(B, "results_base", lambda s: str(tmp_path / "r"))

    with pytest.raises(RuntimeError, match="地面分辨率"):
        B.extract("C10", None, {}, None, {}, lambda p, m="": None)
