# -*- coding: utf-8 -*-
"""NDBI / IBI / UTFVI 三个新增指数的测试（优化报告 P1-5）。"""
import numpy as np
import pytest

from backend.indices import pipeline, registry
from backend.indices import urban as U


class _Ctx:
    def __init__(self, size=48, swir_boost=0.0, lst=300.0):
        n = size * size
        veg = np.linspace(0.1, 0.9, n).reshape(size, size).astype(np.float32)
        self._bands = {
            "green": (0.08 + 0.06 * veg).astype(np.float32),
            "red": (0.18 - 0.09 * veg).astype(np.float32),
            "nir": (0.18 + 0.35 * veg).astype(np.float32),
            "swir1": (0.32 - 0.18 * veg + swir_boost).astype(np.float32),
        }
        self._st = np.full((size, size), lst, np.float32) + veg * 3.0
        self.source = "landsat"
        self.paths = dict(self._bands)
        self.paths["st"] = "ST_B10"
        self.total_px = n
        self.scene = {"scene_id": "t", "source": "landsat"}
        self.profile = {"width": size, "height": size}
        self.full_scene = False
        self.inside = None

    def p(self, name):
        return {}

    def refl(self, k):
        return self._bands[k]

    def st(self):
        return self._st

    def st_nodata_error(self):
        return RuntimeError("ST 无有效值")


def test_all_three_are_registered():
    for name in ("NDBI", "IBI", "UTFVI"):
        assert name in registry.SPECS, f"{name} 未注册"
        assert name in registry.ORDER, f"{name} 未进入 ORDER"
        assert name in pipeline.RUNNERS, f"{name} 未注册运行器"


def test_ndbi_bounded_and_responds_to_swir():
    lo = U.run_ndbi(_Ctx(swir_boost=0.0), save=False)["arr"]
    hi = U.run_ndbi(_Ctx(swir_boost=0.15), save=False)["arr"]
    v = lo[np.isfinite(lo)]
    assert v.min() >= -1 and v.max() <= 1
    assert np.nanmean(hi) > np.nanmean(lo), "SWIR1 抬升应让 NDBI 升高"


def test_ibi_non_negative_and_clipped():
    arr = U.run_ibi(_Ctx(), save=False)["arr"]
    v = arr[np.isfinite(arr)]
    assert v.size > 0
    assert v.min() >= 0.0 and v.max() <= 2.0


def test_utfvi_zero_mean_by_construction():
    """UTFVI 按本景均温归一，全图有效像元的均值应约为 0"""
    out = U.run_utfvi(_Ctx(), save=False)
    arr = out["arr"]
    assert abs(float(np.nanmean(arr))) < 1e-3
    assert out["extra"]["lst_mean_k"] > 0
    assert "跨景" in out["extra"]["cross_scene_caveat"]


def test_utfvi_requires_lst():
    ctx = _Ctx()
    ctx._st = np.full((48, 48), np.nan, np.float32)
    with pytest.raises(RuntimeError):
        U.run_utfvi(ctx, save=False)


def test_utfvi_class_scheme_consistent():
    """分级断点数必须比标签数少 1，否则分级图为空"""
    sch = registry.CLASS_SCHEMES["UTFVI"]
    assert len(sch["breaks"]) == len(sch["labels"]) - 1
    assert sch["color"] in registry.CLASS_COLORS
