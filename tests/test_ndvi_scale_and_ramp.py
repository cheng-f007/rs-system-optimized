"""NDVI 严格 [-1,1] 取值 + 6 段参考图配色回归测试。

参考开源实现（Sentinel-Hub ColorMapVisualizer / QGIS CLASS EXPRESSION /
datacube-ows color_ramp）的正确做法：固定物理域 [-1,1] + 分段配色 + 端点钳制。

固化：
1. NDVI spec 固定域 [-1,1]、ramp=ndvi、classes=NDVI；
2. 6 段色值严格等于用户参考图（砖红/橙/黄/绿/青/深蓝）；
3. ndvi_arr 严格 clip 到 [-1,1]；run_ndvi 再显式兜底；
4. 端到端：TIF 值域 [-1,1]、6 分级、符号化断点/颜色、主预览为 6 段纯色无渐变；
5. 不影响其它指数（SAVI/EVI/FVC 等 range/ramp 未变）。
"""
import json
import os
import re
import sys
import tempfile

import numpy as np
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.indices import registry  # noqa: E402
from backend.indices.utils import ndvi_arr, classify, class_preview  # noqa: E402

# 参考图 6 段精确色值
REFERENCE_COLORS = [
    (194, 82, 60),    # -1~0 砖红
    (238, 161, 19),   # 0~0.2 橙
    (255, 255, 0),    # 0.2~0.4 黄
    (0, 220, 0),      # 0.4~0.6 绿
    (32, 154, 143),   # 0.6~0.8 青
    (11, 44, 123),    # 0.8~1 深蓝
]


# ---------------- 1. 元数据 ----------------
def test_ndvi_spec_fixed_domain():
    spec = registry.SPECS["NDVI"]
    assert spec["range"] == [-1, 1], "NDVI 必须固定 [-1,1]"
    assert spec["ramp"] == "ndvi"
    assert spec.get("classes") == "NDVI"
    assert "-1~1" in spec["desc"] or "-1~1" in spec["desc"]


def test_ndvi_ramp_matches_reference():
    assert registry.CLASS_COLORS["ndvi"] == REFERENCE_COLORS
    assert registry.RAMP_DEFS["ndvi"]["continuous"] == REFERENCE_COLORS


def test_ndvi_scheme_six_classes():
    s = registry.CLASS_SCHEMES["NDVI"]
    assert s["breaks"] == [0, 0.2, 0.4, 0.6, 0.8], "6 段需 5 个断点"
    assert len(s["labels"]) == 6
    assert s["color"] == "ndvi"
    assert s.get("discrete_preview") is True


# ---------------- 2. 值域 ----------------
def test_ndvi_arr_clipped():
    red = np.array([0.9, 0.5, 0.1, 0.4], np.float32)
    nir = np.array([0.1, 0.5, 0.9, 0.6], np.float32)
    out = ndvi_arr(red, nir)
    assert out.min() >= -1 and out.max() <= 1
    assert np.all(np.isfinite(out))


def test_run_ndvi_source_explicit_clip():
    """run_ndvi 源码须显式 np.clip(-1,1) 兜底。"""
    import inspect
    from backend.indices import ndvi_fvc
    src = inspect.getsource(ndvi_fvc.run_ndvi)
    assert "np.clip" in src and "-1.0" in src and "1.0" in src


# ---------------- 3. 分级 ----------------
def test_six_class_boundaries():
    s = registry.CLASS_SCHEMES["NDVI"]
    vals = np.array([-1.0, -0.01, 0.0, 0.2, 0.4, 0.6, 0.8, 1.0], np.float32)
    cls, _ = classify(vals, s["breaks"], s["labels"])
    # np.digitize(right=False)：边界归较高一级
    # -1,-0.01 -> 0；0 -> 1；0.2 -> 2；...；1.0 -> 5
    assert cls.tolist() == [0, 0, 1, 2, 3, 4, 5, 5]


def test_class_preview_uses_reference_colors():
    cls = np.array([[0, 1, 2, 3, 4, 5]], np.int16)
    rgb = class_preview(cls, REFERENCE_COLORS)
    got = [tuple(int(x) for x in rgb[0, i]) for i in range(6)]
    assert got == REFERENCE_COLORS


# ---------------- 4. 端到端 ----------------
class _FakeCtx:
    full_scene = False
    inside = None
    total_px = 12

    def __init__(self, tmp, red, nir):
        from rasterio.transform import from_origin
        self.scene = {"scene_id": "NDVI_TEST", "name": "NDVI_TEST", "source": "landsat"}
        self.profile = {"width": len(red), "height": 1,
                        "transform": from_origin(0, 0, 10, 10), "crs": "EPSG:4326"}
        self._red, self._nir = red, nir

    def refl(self, key):
        return self._red if key == "red" else self._nir


def test_end_to_end_domain_classes_symbology(monkeypatch):
    import backend.config as cfg
    import backend.indices.utils as u
    from backend.indices.ndvi_fvc import run_ndvi
    import rasterio

    tmp = tempfile.mkdtemp()
    monkeypatch.setattr(cfg, "get_results_root", lambda: tmp)
    monkeypatch.setattr(u, "get_results_root", lambda: tmp)

    n = 12
    red = np.linspace(-0.5, 1.5, n, dtype=np.float32)   # 故意越界输入
    nir = np.linspace(0.8, -0.3, n, dtype=np.float32)
    ctx = _FakeCtx(tmp, red.reshape(1, -1), nir.reshape(1, -1))
    info = run_ndvi(ctx)

    # 固定域 legend
    assert info["legend"]["vmin"] == -1 and info["legend"]["vmax"] == 1
    assert info["legend"]["ramp"] == "ndvi"
    # 6 分级
    assert len(info["classes"]) == 6
    assert info["class_colors"] == ["#%02X%02X%02X" % c for c in REFERENCE_COLORS]
    # TIF 值域严格 [-1,1]
    with rasterio.open(info["tif"]) as src:
        arr = src.read(1)
    assert np.nanmin(arr) >= -1 and np.nanmax(arr) <= 1
    # 符号化断点/颜色
    sym = json.load(open(info["sym_symbology_json"], encoding="utf-8"))
    assert sym["breaks"] == [0.0, 0.2, 0.4, 0.6, 0.8]
    assert sym["colors"] == [list(c) for c in REFERENCE_COLORS]
    assert sym["vmin"] == -1.0 and sym["vmax"] == 1.0
    # 主预览为 6 段纯色（无渐变中间色）
    with rasterio.open(info["preview_fs"]) as src:
        rgb = src.read()
    px = np.stack([rgb[0].ravel(), rgb[1].ravel(), rgb[2].ravel()], axis=1)
    uniq = {tuple(int(x) for x in c) for c in np.unique(px, axis=0)}
    allowed = set(REFERENCE_COLORS) | {(205, 205, 205)}
    assert uniq.issubset(allowed), f"预览含非参考色：{uniq - allowed}"


# ---------------- 5. 不影响其它指数 ----------------
def test_other_indices_unchanged():
    savi = registry.SPECS["SAVI"]
    evi = registry.SPECS["EVI"]
    fvc = registry.SPECS["FVC"]
    assert savi["range"] == [-0.2, 0.9] and savi["ramp"] == "veg"
    assert evi["range"] == [-0.2, 0.9] and evi["ramp"] == "veg"
    assert fvc["range"] == [0, 1] and fvc["ramp"] == "veg"
    assert "discrete_preview" not in registry.CLASS_SCHEMES["FVC"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
