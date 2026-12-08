"""三期/四期单元测试：格局/转移/边界/城镇/水域/退化/耕地（不依赖真实影像）"""
import numpy as np
import pytest
from affine import Affine

from backend.eco import (
    landscape_metrics, transition_matrix, boundary_change, water_pattern,
    water_dynamics, urban_transition, urban_form, green_coverage,
    degradation_payload, assess_degradation, DEG_LABELS,
    fragmentation_metrics, farmland_dynamics, fragmentation_series,
    check_consistency, EcoAlignmentError, BOUNDARY,
)


def prof(res=30.0):
    """米制投影 profile（像素为 res 米，pixel_km2 用 a×e/1e6 = res²/1e6）"""
    return {"height": 33, "width": 33, "transform": Affine(res, 0, 500000.0, 0, -res, 4200000.0),
            "crs": "EPSG:32649", "dtype": "uint8", "nodata": 0}


def q(ids, dates, level="OK", pixel_km2=None):
    return {"level": level, "reasons": [], "warnings": [], "dates": dates,
            "pixel_km2": pixel_km2 or (900 / 1e6), "missing": [],
            "ok_ids": ids, "rules_version": "v1", "overlap_pct": 90.0,
            "resolutions": [30]}


# ---------------- 三期 ----------------
def test_landscape_metrics_full():
    codes = np.zeros((10, 10), np.uint8)
    codes[1:5, 1:5] = 1
    codes[6:9, 6:9] = 4
    m = landscape_metrics(codes, prof(), 4)
    assert m["np"] == 2
    assert m["lpi"] == pytest.approx(64.0, abs=1)   # 16px 块 / 25px 有效 = 64%
    assert m["ai"] == 100.0            # 两块各为实心方块
    assert m["shdi"] > 0
    assert 0 <= m["ai"] <= 100
    assert isinstance(m["ed"], float)  # JSON 序列化安全


def test_transition_matrix_consistency():
    a = np.zeros((6, 6), np.uint8)
    b = np.zeros((6, 6), np.uint8)
    a[0:3, 0:3] = 5                    # 农田 9px
    b[0:2, 0:3] = 5                    # 农田 6px（3→森林）
    b[2, 0:3] = 1
    t = transition_matrix(a, b, 0.0009)
    assert t["check"]["sum_match"] is True
    assert t["matrix"][5][5] == 6
    assert t["matrix"][5][1] == 3      # 3px 农田→森林
    assert any(x["from"] == "农田" and x["to"] == "森林" for x in t["top"])


def test_boundary_change():
    a = np.zeros((10, 10), np.uint8)
    b = np.zeros((10, 10), np.uint8)
    a[2:5, 2:5] = 6
    b[2:6, 2:6] = 6                    # 城镇扩张 1 圈
    d = boundary_change(a, b, prof(), 6)
    assert d["gain_km2"] > 0
    assert d["loss_km2"] == 0
    assert d["boundary_a_km"] > 0 and d["boundary_b_km"] > 0


def test_urban_transition_and_form():
    a = np.zeros((10, 10), np.uint8)
    a[2:5, 2:5] = 6
    u = urban_transition(a, a, prof(), years=2)
    assert u["stable_km2"] > 0
    assert u["gain_km2"] == 0 and u["loss_km2"] == 0
    form = urban_form(a, prof(), 6)
    assert form["np"] == 1
    assert 0 < form["compactness"] <= 1.5


def test_green_coverage():
    codes = np.zeros((6, 6), np.uint8)
    codes[1:4, 1:4] = 6                # 城镇 9px
    fvc = np.full((6, 6), 0.7, np.float32)
    ndvi = np.full((6, 6), 0.8, np.float32)
    g = green_coverage(codes, fvc, ndvi, prof())
    assert g["ugc_pct"] == pytest.approx(100.0, abs=1)
    assert set(g["fvc_grades_pct"]) == {"<0.2", "0.2-0.4", "0.4-0.6", ">=0.6"}


def test_water_pattern_and_dynamics():
    water = np.zeros((10, 10), bool)
    water[2:4, 2:8] = True             # 单一连通水体
    p = water_pattern(water, prof())
    assert p["n"] == 1
    assert p["connectivity"] == pytest.approx(1.0, abs=1e-6)
    a = np.zeros((10, 10), np.uint8); a[2:4, 2:8] = 4
    b = np.zeros((10, 10), np.uint8); b[2:4, 2:9] = 4
    stack = np.stack([a, b])
    d = water_dynamics(stack, [prof(), prof()], q(["a", "b"], ["2025-01-01", "2026-01-01"]))
    assert d["summary"]["area_change"]["delta_pct"] > 0
    assert d["summary"]["frequency"]["permanent_px"] > 0
    assert len(d["records"]) == 2


# ---------------- 四期 ----------------
def test_degradation_payload_boundary():
    p = degradation_payload()
    assert set(p["indicators"]) == {"sand", "salt", "erosion"}
    for ind in p["indicators"]:
        assert p["boundary"][ind]["proxy"] is True
        assert "非实测" in p["boundary"][ind]["statement"] or "非 RUSLE" in p["boundary"][ind]["statement"]


def test_grade_functions():
    """三指标分级：0=未判，1..4 风险级；占比合计 100"""
    from backend.eco.degradation import _grade, _code_stats
    v = np.array([0.0, 0.05, 0.12, 0.3], np.float32)
    g = _grade(v, [0.02, 0.08, 0.15])   # <b1=1, [b1,b2)=2, [b2,b3)=3, >=b3=4
    assert g.tolist() == [1, 2, 3, 4]
    st = _code_stats(g, DEG_LABELS["sand"], 0.0009)
    assert sum(c["pct"] for c in st) == pytest.approx(100.0, abs=0.1)


def test_fragmentation_metrics():
    codes = np.zeros((12, 12), np.uint8)
    codes[1:6, 1:6] = 5                # 一大块耕地
    f = fragmentation_metrics(codes, prof())
    assert f["np"] == 1
    assert f["div"] == pytest.approx(0.0, abs=1e-6)  # 单斑块无分割
    assert f["ai"] is not None and f["ai"] > 0


def test_fragmentation_series_fi():
    a = np.zeros((12, 12), np.uint8); a[1:6, 1:6] = 5
    b = np.zeros((12, 12), np.uint8)
    b[1:3, 1:6] = 5; b[5:7, 1:6] = 5  # 碎成两块
    stack = np.stack([a, b])
    p = prof()
    d = fragmentation_series(stack, [p, p], q(["a", "b"], ["2025-01-01", "2026-01-01"]))
    assert len(d["index"]["FI"]) == 2
    assert d["index"]["FI"][0] == 1.0  # 首期基线
    assert d["periods"][0]["np"] == 1 and d["periods"][1]["np"] == 2


def test_farmland_dynamics_phenology_reject():
    a = np.zeros((8, 8), np.uint8); a[1:4, 1:4] = 5
    b = np.zeros((8, 8), np.uint8); b[1:4, 1:4] = 5
    qq = q(["a", "b"], ["2025-01-01", "2025-07-01"])  # 半年 → 季相不符
    d = farmland_dynamics(np.stack([a, b]), [prof(), prof()], qq, strict=True)
    assert d["summary"]["rejected"] is True
    d2 = farmland_dynamics(np.stack([a, b]), [prof(), prof()], qq, strict=False)
    assert d2["summary"]["rejected"] is False
    assert d2["transitions"]["stable_km2"] > 0


# ---------------- 一致性校验 ----------------
def test_check_consistency_block_version():
    p = prof()
    items = [
        {"scene_id": "a", "codes": np.zeros((33, 33), np.uint8), "profile": p,
         "meta": {"rules_version": "v1", "thresholds": {}, "date": "2025-01-01"}},
        {"scene_id": "b", "codes": np.zeros((33, 33), np.uint8), "profile": p,
         "meta": {"rules_version": "v2", "thresholds": {}, "date": "2026-01-01"}},
    ]
    r = check_consistency(items)
    assert r["level"] == "BLOCK"
    assert any("规则版本" in x for x in r["reasons"])


def test_check_consistency_warn_sensor():
    p = prof()
    items = [
        {"scene_id": "a", "codes": np.ones((33, 33), np.uint8), "profile": p,
         "meta": {"rules_version": "v1", "thresholds": {}, "date": "2026-01-01", "source": "landsat"}},
        {"scene_id": "b", "codes": np.ones((33, 33), np.uint8), "profile": p,
         "meta": {"rules_version": "v1", "thresholds": {}, "date": "2026-01-01", "source": "gf"}},
    ]
    r = check_consistency(items)
    assert r["level"] == "WARN"
    assert any("传感器" in x for x in r["warnings"])
