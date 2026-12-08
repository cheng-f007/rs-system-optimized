"""国产高分 GF-1/2/6 接入与本底反演测试"""

import os
import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
import pytest

from backend.downloader import gf
from backend.indexer import scan_bands


def test_parse_gf_name():
    p = gf.parse_name("GF2_PMS1_E109.4_N38.2_20260901_L1A0000123456")
    assert p["satellite"] == "GF-2" and p["sensor"] == "PMS1"
    assert p["date"] == "2026-09-01" and p["level"] == "L1A"
    assert gf.parse_name("LC08_L2SP_127033_20260901_02_T1") == {}


def test_gf_band_mapping_opposite_to_landsat():
    # 高分 B1=蓝、B2=绿、B3=红、B4=近红（与 Landsat _B2=蓝 相反）
    assert gf.band_of("GF2_PMS1_xxx_B1.tif") == "blue"
    assert gf.band_of("GF2_PMS1_xxx_B2.tif") == "green"
    assert gf.band_of("GF2_PMS1_xxx_B3.tif") == "red"
    assert gf.band_of("GF2_PMS1_xxx_B4.tif") == "nir"
    assert gf.band_of("GF2_PMS1_xxx_PAN.tif") == "pan"
    assert gf.band_of("LC08_L2SP_xxx_SR_B2.TIF") is None  # 不误吞 Landsat 文件


def test_scan_bands_gf():
    root = os.path.join(os.path.dirname(__file__), "..", "data", "synth",
                        "GF2_PMS1_E109.4_N38.2_20260901_L1A0000123456")
    if not os.path.isdir(root):
        pytest.skip("合成 GF 产品未生成（运行 tools/make_synth_gf.py）")
    b = scan_bands(root)
    for k in ("blue", "green", "red", "nir", "pan"):
        assert k in b, f"缺少 {k}"


def test_gf_calibration_l1():
    from backend.indices.preprocess import calibrate
    dn = np.full((10, 10), 4200, np.float32)   # ρ=0.42 的近红外
    meta = {"quant": 10000.0, "gain": "1.0", "offset": "0.0",
            "sun_elevation": 58.5, "level_hint": "L1A"}
    out, rec = calibrate(dn, "nir", "gf", "L1", meta)
    assert out[0, 0] == pytest.approx(0.42, abs=1e-5)
    assert "L1A" in rec["method"] and rec["coef_source"] == "产品 XML"


def test_gf_calibration_l2_no_coef_warns():
    from backend.indices.preprocess import calibrate
    dn = np.full((10, 10), 3000, np.float32)
    out, rec = calibrate(dn, "red", "gf", "L2", {"quant": 10000.0})
    assert out[0, 0] == pytest.approx(0.3, abs=1e-5)
    assert "L2A" in rec["method"]


def test_gf_detect_level():
    from backend.indices.preprocess import detect_level
    assert detect_level({"source": "gf", "gf_level": "L1A"}) == "L1"
    assert detect_level({"source": "gf", "gf_level": "L2A"}) == "L2"
    assert detect_level({"source": "gf", "name":
                         "GF1_PMS1_E109_N38_20260901_L1A0000123456"}) == "L1"


def test_gf_ndvi_savi_end_to_end():
    from backend.indices.pipeline import compute_array
    from backend.config import get_scene, save_scenes
    sc = get_scene("GF2_SYNTH")
    if not sc:
        pytest.skip("合成 GF 场景未注册")
    ndvi, _ = compute_array("GF2_SYNTH", "NDVI")
    savi, _ = compute_array("GF2_SYNTH", "SAVI")
    # 合成影像右上角为草地：NDVI 高；左上角为水体：NDVI 负
    assert ndvi[50, 50] > 0.6
    assert ndvi[10, 10] < 0
    v = ndvi[np.isfinite(ndvi)]
    assert 0.2 < v.mean() < 0.6
    assert np.isfinite(savi).any()


# ---------------- 高景一号 SuperView-1 ----------------

def test_superview_name_parse():
    cases = {
        "SV1-02_20170401_L1B0000012345_1101170212345_01":
            ("SV-1-02", "2017-04-01", "L1B"),
        "SVN1-01_20260129_L1B0001612345_6062500123412345_01":
            ("SV-1-01", "2026-01-29", "L1B"),
        "SV2-02_20230715_L2A0000612345_8042300010112345_01":
            ("SV-2-02", "2023-07-15", "L2A"),
    }
    for name, (sat, date, level) in cases.items():
        p = gf.parse_name(name)
        assert p["series"] == "superview"
        assert (p["satellite"], p["date"], p["level"]) == (sat, date, level)
        assert gf.is_gf(name)


def test_superview_band_mapping():
    assert gf.band_of("SV1-02_20260901_L1B_x_B1.tif") == "blue"
    assert gf.band_of("SV1-02_20260901_L1B_x_B4.tif") == "nir"
    assert gf.band_of("SV1-02_20260901_L1B_x_PAN.tif") == "pan"


def test_superview_calibration_l1b():
    from backend.indices.preprocess import calibrate
    dn = np.full((10, 10), 4200, np.float32)
    meta = {"quant": 10000.0, "gain": "1.0", "offset": "0.0",
            "level_hint": "L1B", "series": "superview"}
    out, rec = calibrate(dn, "nir", "gf", "L1", meta)
    assert out[0, 0] == pytest.approx(0.42, abs=1e-5)
    assert "高景" in rec["method"] and "L1B" in rec["method"]


def test_superview_detect_level():
    from backend.indices.preprocess import detect_level
    assert detect_level({"source": "gf", "gf_level": "L1B"}) == "L1"
    assert detect_level({"source": "gf", "gf_level": "L2A"}) == "L2"


def test_superview_end_to_end():
    from backend.indices.pipeline import compute_array
    from backend.config import get_scene
    if not get_scene("SV1_SYNTH"):
        pytest.skip("合成高景场景未注册")
    ndvi, _ = compute_array("SV1_SYNTH", "NDVI")
    assert ndvi[50, 50] > 0.6 and ndvi[10, 10] < 0
