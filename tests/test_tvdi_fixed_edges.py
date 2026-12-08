# -*- coding: utf-8 -*-
"""TVDI 固定干湿边测试（优化报告 P0-2）。

逐景拟合时干湿边随各景 NDVI/LST 分布漂移，同一地块跨期 TVDI 差值混入
拟合漂移。fixed 模式沿用基准景边线，使 TVDI 差值只反映地表变化。
"""
import numpy as np
import pytest

from backend.indices import tvdi as T

NAMES = ["nodata", "", "", "", "", "", ""]


class _Ctx:
    def __init__(self, seed=3, size=64, lst_shift=0.0):
        rng = np.random.default_rng(seed)
        n = size * size
        # NDVI 覆盖 0.05-0.85，保证分箱足够
        ndvi = np.linspace(0.05, 0.85, n).reshape(size, size).astype(np.float32)
        ndvi = ndvi + rng.normal(0, 0.01, ndvi.shape).astype(np.float32)
        self._bands = {
            "red": (0.20 - 0.10 * ndvi).astype(np.float32),
            "nir": (0.15 + 0.45 * ndvi).astype(np.float32),
        }
        # LST 与 NDVI 负相关（干边），叠加上下扰动形成特征空间
        self._lst = (315.0 - 25.0 * ndvi + rng.normal(0, 2.5, ndvi.shape)
                     + lst_shift).astype(np.float32)
        self.source = "landsat"
        self.paths = {"red": "B4", "nir": "B5", "st": "ST_B10"}
        self._params = {}
        self.total_px = size * size
        self.scene = {"scene_id": "test-tvdi", "source": "landsat"}
        self.profile = {"width": size, "height": size}
        self.full_scene = False
        self.inside = None

    def p(self, name):
        return self._params

    def refl(self, name):
        return self._bands[name]

    def st(self):
        return self._lst

    def st_nodata_error(self):
        return RuntimeError("ST 无有效值")


def _run(ctx):
    return T.run_tvdi(ctx, save=False)


def test_per_scene_fits_edges():
    ctx = _Ctx()
    out = _run(ctx)
    ex = out["extra"]
    assert ex["edge_mode"] == "per_scene"
    assert len(ex["dry_edge_coeff"]) == 2
    assert np.isfinite(out["arr"]).any()


def test_fixed_edges_are_used_verbatim():
    """固定模式下必须原样使用给定边线，不再拟合"""
    ctx = _Ctx()
    edge = {"dry": [320.0, -20.0], "wet": [290.0, -5.0], "ndvi": [0.05, 0.85]}
    ctx._params = {"edge_mode": "fixed", "edge_fixed": edge}
    ex = _run(ctx)["extra"]
    assert ex["edge_mode"] == "fixed"
    assert ex["dry_edge_coeff"] == [320.0, -20.0]
    assert ex["wet_edge_coeff"] == [290.0, -5.0]


def test_fixed_mode_rejects_missing_edges():
    ctx = _Ctx()
    ctx._params = {"edge_mode": "fixed"}
    with pytest.raises(RuntimeError) as ei:
        _run(ctx)
    assert "edge_fixed" in str(ei.value)


def test_fixed_mode_rejects_contradictory_edges():
    """干边在 NDVI 上界处不高于湿边 → 边线自相矛盾，必须报错而不是产出垃圾"""
    ctx = _Ctx()
    ctx._params = {"edge_mode": "fixed",
                   "edge_fixed": {"dry": [300.0, -10.0], "wet": [305.0, -1.0],
                                  "ndvi": [0.05, 0.85]}}
    with pytest.raises(RuntimeError) as ei:
        _run(ctx)
    assert "自相矛盾" in str(ei.value)


def test_fixed_edges_make_lst_increase_visible():
    """同一固定边线下，整幅升温必须抬高 TVDI 均值。

    逐景拟合会把 LST 整体抬升吸收进边线（干湿边一起上移），
    TVDI 均值几乎不变；固定边线则如实反映升温。
    """
    edge = {"dry": [320.0, -20.0], "wet": [290.0, -5.0], "ndvi": [0.05, 0.85]}
    params = {"edge_mode": "fixed", "edge_fixed": edge}

    c0 = _Ctx(lst_shift=0.0)
    c0._params = dict(params)
    m0 = float(np.nanmean(_run(c0)["arr"]))

    c1 = _Ctx(lst_shift=4.0)      # 整幅升温 4 K
    c1._params = dict(params)
    m1 = float(np.nanmean(_run(c1)["arr"]))

    assert m1 > m0, f"固定边线下升温应抬高 TVDI：{m0:.4f} → {m1:.4f}"
