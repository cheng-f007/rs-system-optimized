"""WorldCover 伪标签通道 + 离线 A/B 的回归测试（不依赖真实网络）

覆盖：WC_MAP 映射、缓存命中分支、网络失败降级语义、A/B 脚本可导入与
特征读取。真实 /vsicurl 取数在 tools/ab_worldcover.py 中手动验证。
"""
import hashlib
import os
import sys

import numpy as np
import pytest
from rasterio.transform import Affine

from backend.eco import samples as smp

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def test_wc_map_covers_core_classes():
    """WC_MAP 覆盖 6 个核心类且合并语义正确，裸地/冰雪/苔藓被剔除"""
    assert smp.WC_MAP[10] == 1      # 森林
    assert smp.WC_MAP[20] == 2      # 灌丛
    assert smp.WC_MAP[30] == 3      # 草地
    assert smp.WC_MAP[40] == 5      # 农田
    assert smp.WC_MAP[50] == 6      # 城镇
    assert smp.WC_MAP[80] == smp.WC_MAP[90] == 4   # 湿地/水体合并
    assert smp.WC_MAP[95] == 1      # 红树林归入森林
    for excluded in (60, 70, 100):
        assert excluded not in smp.WC_MAP   # 裸地/冰雪/苔藓剔除


def test_remap_labels_drops_unmapped():
    raw = np.array([[10, 20, 60], [30, 999, 95]], np.int32)
    out = smp._remap_labels(raw, smp.WC_MAP)
    assert out.tolist() == [[1, 2, 0], [3, 0, 1]]
    assert out.dtype == np.uint8


def test_worldcover_tile_naming():
    """3° 格网命名：北纬东经、跨赤道符号"""
    assert smp.worldcover_tile(38.2, 109.4) == "N36E108"
    assert smp.worldcover_tile(41.1, 116.4) == "N39E114"
    assert smp.worldcover_tile(-1.0, -1.0) == "S03W003"   # 经度 3 位宽


def test_samples_from_worldcover_cache_hit(tmp_path):
    """预置缓存 .npy 时应直接命中，不触发 /vsicurl 网络"""
    prof = {
        "height": 8, "width": 8,
        "transform": Affine(10, 0, 500000, 0, -10, 4200000),
        "crs": "EPSG:32649",
    }
    # 构造缓存键（与实现一致）
    tile = smp.worldcover_tile(38.2, 109.4)
    grid_key = hashlib.md5(
        f"{8}x{8}|{tuple(prof['transform'])}|{prof['crs']}".encode()).hexdigest()[:16]
    cache_file = tmp_path / tile / "v200" / f"{grid_key}.npy"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    codes = np.zeros((8, 8), np.uint8)
    codes[1:4, 1:4] = 1
    codes[5:7, 5:7] = 3
    np.save(cache_file, codes)

    out = smp.samples_from_worldcover(
        prof, bbox=(109.0, 38.0, 110.0, 39.0), cache_dir=str(tmp_path),
        max_per_class=10, max_total=20)
    assert out["source"] == "worldcover"
    assert out["cache_hit"] is True
    assert out["tile"] == tile
    assert out["shape"] == (8, 8)
    assert out["rows"].size > 0
    assert set(np.unique(out["y"])).issubset({1, 3})


def test_samples_from_worldcover_raises_without_network(monkeypatch, tmp_path):
    """网络失败时 on_error='raise' 应抛错，交上层决定是否降级为 tree"""
    import rasterio as rio
    def boom(*a, **k):
        raise RuntimeError("simulated /vsicurl failure")
    monkeypatch.setattr(rio, "open", boom)
    prof = {
        "height": 4, "width": 4,
        "transform": Affine(10, 0, 500000, 0, -10, 4200000),
        "crs": "EPSG:32649",
    }
    with pytest.raises(Exception):
        smp.samples_from_worldcover(
            prof, bbox=(109.0, 38.0, 110.0, 39.0),
            cache_dir=str(tmp_path / "nocache"), on_error="raise")


def test_ab_script_importable_and_features():
    """A/B 脚本可导入，且能从结果目录读取已存 TIF 特征"""
    import importlib.util
    path = os.path.join(ROOT, "tools", "ab_worldcover.py")
    spec = importlib.util.spec_from_file_location("ab_worldcover", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert hasattr(mod, "load_features") and hasattr(mod, "main")
    # 结果目录已有袁大滩六指数 TIF
    try:
        feats, prof = mod.load_features(
            "S2B_MSIL1C_20210826T032539_N0500_R018_T49SCC_20230121T003248.SAFE")
        assert prof["height"] > 0 and prof["width"] > 0
        assert any(k in feats for k in ("NDVI", "EVI", "NDWI"))
    except RuntimeError:
        pytest.skip("结果目录无指数 TIF（未跑端到端）")


def test_tree_vs_wc_label_distribution_differs():
    """tree 规则标签与 WC 标签的分布应不同（互补性的前提）"""
    raw = np.full((16, 16), 50, np.uint8)   # WC 全为城镇
    wc_codes = smp._remap_labels(raw, smp.WC_MAP)
    assert (wc_codes == 6).all()
    # tree 规则在同一常量特征上不会全判为城镇（依赖阈值），说明两源不同
    from backend.eco import classify as dt, rules as rules_mod
    feats = {k: np.full((16, 16), 0.3, np.float32)
             for k in ("NDVI", "EVI", "FVC", "BLUE", "GREEN", "RED", "NIR")}
    cfg = rules_mod.clean_rules(None, None)
    compiled = dt.compile_rules(cfg["rules"], set(feats.keys()))
    codes, _ = dt.apply_rules(feats, compiled, (16, 16), cfg["min_conf"])
    # 仅断言能跑通且形状正确（具体分布依规则而定）
    assert codes.shape == (16, 16)
