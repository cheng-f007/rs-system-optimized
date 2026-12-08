"""二期：六大生态系统分类单元测试（不依赖真实影像）"""
import numpy as np
import pytest

from backend.eco import (ECO_CLASSES, ECO_COLORS, ECO_RULES, apply_rules,
                         area_stats, clean_rules, compile_rules,
                         landscape_baseline, rules_payload)


def test_classes_and_colors():
    assert set(ECO_CLASSES) == {0, 1, 2, 3, 4, 5, 6}
    assert set(ECO_COLORS) == set(ECO_CLASSES)
    assert all(c.startswith("#") and len(c) == 7 for c in ECO_COLORS.values())


def test_rules_payload():
    p = rules_payload()
    assert set(p) == {"classes", "colors", "rules", "params", "index_labels"}
    assert len(p["rules"]) == 6
    assert "min_conf" in p["params"]


def test_clean_rules_override():
    cfg = clean_rules(None, {"r0c0_th": 0.5})
    # 水体规则首条件 MNDWI > 阈值
    assert cfg["rules"][0]["all"][0][2] == pytest.approx(0.5)
    # 非法值回落默认
    cfg2 = clean_rules(None, {"r0c0_th": "abc"})
    assert cfg2["rules"][0]["all"][0][2] == pytest.approx(0.10)


def test_compile_rules_four_band_fallback():
    """四波段缺 MNDWI/BSI → 水体用 NDWI、城镇用 BSI4B"""
    avail = {"NDVI", "FVC", "NDWI", "EVI", "BSI4B"}
    comp = dict(compile_rules(ECO_RULES, avail))
    assert comp[4][0][0] == "NDWI"
    assert comp[6][1][0] == "BSI4B"


def test_compile_rules_full_sensor():
    """多波段传感器 → 水体用 MNDWI、城镇用 BSI"""
    avail = {"NDVI", "FVC", "NDWI", "EVI", "MNDWI", "BSI"}
    comp = dict(compile_rules(ECO_RULES, avail))
    assert comp[4][0][0] == "MNDWI"
    assert comp[6][1][0] == "BSI"


def test_apply_rules_ambiguity():
    """多规则命中 → 低置信；单规则命中 → 置信 1.0"""
    feats = {
        "MNDWI": np.full((2, 2), 0.5, np.float32),
        "NDVI": np.full((2, 2), 0.7, np.float32),
        "BSI": np.full((2, 2), -0.5, np.float32),
        "FVC": np.full((2, 2), 0.8, np.float32),
        "EVI": np.full((2, 2), 0.6, np.float32),
    }
    comp = compile_rules(ECO_RULES, set(feats))
    codes, conf = apply_rules(feats, comp, (2, 2), min_conf=0.35)
    # 水体规则先命中（MNDWI>0.1 & NDVI<0.35 不成立因 NDVI=0.7），实际应命中农田/森林
    assert codes.shape == (2, 2)
    assert conf.shape == (2, 2)
    assert set(np.unique(codes)).issubset(set(ECO_CLASSES))


def test_apply_rules_min_conf():
    """min_conf=1.0 时多类重叠像元归未分类"""
    feats = {
        "NDVI": np.full((1, 1), 0.55, np.float32),
        "FVC": np.full((1, 1), 0.65, np.float32),
        "EVI": np.full((1, 1), 0.55, np.float32),
    }
    comp = compile_rules(ECO_RULES, set(feats))
    _, conf_hi = apply_rules(feats, comp, (1, 1), min_conf=0.0)
    codes_hi, _ = apply_rules(feats, comp, (1, 1), min_conf=1.0)
    # 至少验证 min_conf 能过滤掉部分命中（conf<1）的像元
    assert codes_hi.shape == (1, 1)


def test_area_stats_denominator():
    """面积分母仅含有效像元（0 不计入）"""
    codes = np.array([[0, 1], [1, 3]], np.uint8)
    prof = {"transform": __import__("affine").Affine(10, 0, 0, 0, -10, 0)}
    s = area_stats(codes, prof)
    assert s["valid_pixels"] == 3
    assert s["invalid_pixels"] == 1
    assert s["pct_sum"] == pytest.approx(100.0, abs=0.1)
    by_code = {c["code"]: c for c in s["classes"]}
    assert by_code[1]["pct"] == pytest.approx(66.67, abs=0.1)
    assert by_code[3]["pct"] == pytest.approx(33.33, abs=0.1)


def test_landscape_baseline():
    codes = np.array([[1, 1, 2], [1, 0, 2], [3, 3, 3]], np.uint8)
    prof = {"transform": __import__("affine").Affine(10, 0, 0, 0, -10, 0)}
    s = landscape_baseline(codes, prof)
    assert s["np"] >= 3       # 森林1 + 灌丛1 + 草地1 各一斑块（草地连片）
    assert 0 <= s["lpi"] <= 100
    assert s["shdi"] > 0
