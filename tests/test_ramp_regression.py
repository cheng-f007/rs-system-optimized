"""色带切换回归测试：单一数据源、eco 补齐、预览重着色不覆盖原图

固化本轮「色带切换最小闭环」：消除 registry.CLASS_COLORS 与 utils.RAMPS
双源不一致（RSEI 的 eco 曾在 RAMPS 缺失静默回退 veg）。
"""
import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.indices import registry, utils  # noqa: E402


def test_ramp_single_source_consistency():
    """RAMP_DEFS 是唯一源：CLASS_COLORS 与 RAMPS 均由其派生且键一致"""
    assert set(registry.CLASS_COLORS) == set(registry.RAMP_DEFS)
    assert set(utils.RAMPS) == set(registry.RAMP_DEFS)
    for k, defn in registry.RAMP_DEFS.items():
        assert registry.CLASS_COLORS[k] == defn["discrete"]
        assert utils.RAMPS[k] == defn["continuous"]


def test_eco_continuous_ramp_present():
    """eco 连续色带显式存在，不再静默回退 veg"""
    assert "eco" in utils.RAMPS
    assert len(utils.RAMPS["eco"]) >= 5
    assert "eco" in registry.ramp_payload()
    assert "label" in registry.ramp_payload()["eco"]


def test_all_index_ramps_in_table():
    """9 个指数的 ramp 都在色带表内，无缺失"""
    for name, spec in registry.SPECS.items():
        ramp = spec.get("ramp", "veg")
        assert ramp in registry.RAMP_DEFS, f"{name} 的色带 {ramp} 缺失"


def test_specs_payload_includes_ramps():
    """specs_payload 携带 ramps 供前端下拉"""
    p = registry.specs_payload()
    assert "ramps" in p
    assert set(p["ramps"]) == set(registry.RAMP_DEFS)


def test_colorize_uses_requested_ramp():
    """colorize 使用传入色带：不同色带产生不同像素"""
    arr = np.linspace(0, 1, 100, dtype=np.float32).reshape(10, 10)
    a = utils.colorize(arr, 0, 1, ramp=utils.RAMPS["veg"])
    b = utils.colorize(arr, 0, 1, ramp=utils.RAMPS["water"])
    assert a.shape == b.shape == (10, 10, 3)
    assert not np.array_equal(a, b)


def test_recolor_preview_creates_separate_file(tmp_path, monkeypatch):
    """重着色生成独立 PNG，不覆盖原 _preview.png"""
    from rasterio.transform import Affine
    sid = "TEST_RAMP_SCENE"
    monkeypatch.setattr(utils, "get_results_root", lambda: str(tmp_path))
    out_dir = tmp_path / sid / "NDVI"
    out_dir.mkdir(parents=True)
    arr = np.linspace(0, 1, 64, dtype=np.float32).reshape(8, 8)
    prof = dict(driver="GTiff", width=8, height=8, count=1,
                dtype="float32", crs="EPSG:4326",
                transform=Affine(1, 0, 0, 0, -1, 8))
    utils.save_geotiff(arr, prof, str(out_dir / "NDVI.tif"))
    import json
    with open(out_dir / "stats.json", "w") as f:
        json.dump({"legend": {"vmin": 0, "vmax": 1, "ramp": "veg"}}, f)
    original_png = out_dir / "NDVI_preview.png"
    original_png.write_bytes(b"ORIGINAL")
    scene = {"scene_id": sid, "name": sid}
    info = utils.recolor_preview(scene, "NDVI", "water")
    assert os.path.exists(info["path"])
    assert info["ramp"] == "water"
    assert info["path"] != str(original_png)
    assert original_png.read_bytes() == b"ORIGINAL"  # 原图未被覆盖


def test_recolor_unknown_ramp_falls_back(tmp_path, monkeypatch):
    """未知色带名安全回退 veg"""
    from rasterio.transform import Affine
    sid = "TEST_RAMP_FALLBACK"
    monkeypatch.setattr(utils, "get_results_root", lambda: str(tmp_path))
    out_dir = tmp_path / sid / "NDVI"
    out_dir.mkdir(parents=True)
    arr = np.ones((4, 4), np.float32)
    prof = dict(driver="GTiff", width=4, height=4, count=1,
                dtype="float32", crs="EPSG:4326",
                transform=Affine(1, 0, 0, 0, -1, 4))
    utils.save_geotiff(arr, prof, str(out_dir / "NDVI.tif"))
    info = utils.recolor_preview({"scene_id": sid, "name": sid},
                                 "NDVI", "not_exist")
    assert info["ramp"] == "veg"
