# -*- coding: utf-8 -*-
"""RSEI 赋权法测试：熵权 / CRITIC / 等权 与效益化极性对齐。

对应优化报告 P0-3。重点验证两件事：
1. 权重数学正确（和为 1、离散度大的指标权重高、冗余指标被降权）
2. 逆向指标（干度/热度）在加权前被翻转，否则加权和会自相抵消
"""
import numpy as np
import pytest

from backend.indices import rsei as R


# ---------- 纯函数 ----------

def test_entropy_weights_favour_variance():
    """列 0 有丰富变化、列 1 几乎恒定 → 列 0 权重应显著更大，且和为 1"""
    rng = np.random.default_rng(0)
    col0 = rng.random(500)
    col1 = np.full(500, 0.5)
    X = np.stack([col0, col1], axis=1)
    w = R._entropy_weights(X)
    assert w.sum() == pytest.approx(1.0, abs=1e-9)
    assert w[0] > 0.9, f"恒定列不应获得权重，实际 {w}"
    assert all(v >= 0 for v in w)


def test_entropy_weights_degenerate_is_uniform():
    """两列完全相同 → 信息量相同，权重应均分而不是 NaN"""
    X = np.tile(np.linspace(0, 1, 200)[:, None], (1, 2))
    w = R._entropy_weights(X)
    assert np.isfinite(w).all()
    assert w == pytest.approx([0.5, 0.5], abs=1e-6)


def test_critic_penalises_redundant_column():
    """两根高度相关 + 一根独立：重复信息应被降权"""
    rng = np.random.default_rng(1)
    a = rng.random(400)
    b = a + rng.normal(0, 0.01, 400)     # 与 a 近乎完全相关
    c = rng.random(400)                  # 独立
    a, b, c = [(x - x.min()) / (x.max() - x.min()) for x in (a, b, c)]
    w = R._critic_weights(np.stack([a, b, c], axis=1))
    assert w.sum() == pytest.approx(1.0, abs=1e-9)
    assert w[2] > w[0] and w[2] > w[1], f"独立列应获得更高权重，实际 {w}"


def test_benefit_matrix_inverts_dryness_and_heat():
    """干度/热度必须取 1-x，绿度/湿度保持原值"""
    norm = [np.array([0.2, 0.8]), np.array([0.3, 0.7]),
            np.array([0.1, 0.9]), np.array([0.4, 0.6])]
    names = ["greenness", "wetness", "dryness", "heat"]
    out = R._benefit_matrix(norm, names)
    assert out[0] == pytest.approx([0.2, 0.8])          # 绿度不变
    assert out[1] == pytest.approx([0.3, 0.7])          # 湿度不变
    assert out[2] == pytest.approx([0.9, 0.1])          # 干度翻转
    assert out[3] == pytest.approx([0.6, 0.4])          # 热度翻转


def test_benefit_matrix_handles_three_component():
    """哨兵-2 无热红外时只有 3 分量，不应越界"""
    norm = [np.zeros(3), np.zeros(3), np.zeros(3)]
    out = R._benefit_matrix(norm, ["greenness", "wetness", "dryness"])
    assert len(out) == 3


# ---------- 端到端：四种赋权法都要能跑通 ----------

class _Ctx:
    """最小 ctx 桩，只提供 run_rsei 实际读到的属性。"""

    def __init__(self, seed=2, size=48):
        rng = np.random.default_rng(seed)
        base = np.linspace(0.1, 0.9, size)          # 横向梯度
        gx = np.tile(base, (size, 1)).astype(np.float32)
        gy = np.tile(base[:, None], (1, size)).astype(np.float32)
        veg = 0.5 * (gx + gy)                        # 0-1 植被梯度
        noise = lambda s=0.02: rng.normal(0, s, (size, size)).astype(np.float32)
        self._bands = {
            "blue":  0.06 + 0.03 * veg + noise(),
            "green": 0.09 + 0.05 * veg + noise(),
            "red":   0.15 - 0.08 * veg + noise(),
            "nir":   0.20 + 0.30 * veg + noise(),
            "swir1": 0.30 - 0.15 * veg + noise(),
            "swir2": 0.18 - 0.06 * veg + noise(),
        }
        # 热度与植被负相关（越绿越凉），符合真实地表
        self._st = (310.0 - 25.0 * veg).astype(np.float32)
        self.source = "landsat"
        self.paths = dict(self._bands)
        self.paths["st"] = "ST_B10.tif"
        self._params = {}
        self.total_px = size * size
        self.scene = {"scene_id": "test-rsei", "source": "landsat"}
        self.profile = {"width": size, "height": size, "count": 1,
                        "dtype": "float32", "crs": None, "transform": None}
        self.full_scene = False
        self.inside = None

    def p(self, name):
        return self._params

    def refl(self, name):
        return self._bands[name]

    def st(self):
        return self._st

    def st_nodata_error(self):
        return RuntimeError("ST 无有效值")


@pytest.mark.parametrize("method", ["pca", "entropy", "critic", "equal"])
def test_all_weight_methods_produce_valid_rsei(method):
    ctx = _Ctx()
    ctx._params = {"weight_method": method, "allow_no_heat": True}
    out = R.run_rsei(ctx, save=False)
    arr = out["arr"]
    assert arr.shape == (48, 48)
    finite = arr[np.isfinite(arr)]
    assert finite.size > 0, f"{method} 没有任何有效像元"
    assert finite.min() >= 0.0 and finite.max() <= 1.0, f"{method} 越界"


def test_unknown_method_falls_back_to_pca():
    ctx = _Ctx()
    ctx._params = {"weight_method": "magic", "allow_no_heat": True}
    out = R.run_rsei(ctx, save=False)      # 不应抛异常
    assert np.isfinite(out["arr"]).any()


def test_methods_are_deterministic():
    """同一景、同一方法跑两次必须完全一致（抽样种子固定）"""
    for m in ("pca", "entropy", "critic"):
        ctx = _Ctx()
        ctx._params = {"weight_method": m, "allow_no_heat": True}
        a = R.run_rsei(ctx, save=False)["arr"]
        b = R.run_rsei(ctx, save=False)["arr"]
        assert np.allclose(a, b, equal_nan=True), f"{m} 不可复现"


def _boost_vegetation(ctx, boost):
    """整幅抬高植被：近红外/绿升、红与短波红外降、地表温度降"""
    for k in ("nir", "green"):
        ctx._bands[k] = ctx._bands[k] + boost
    ctx._bands["red"] = ctx._bands["red"] - boost * 0.5
    ctx._bands["swir1"] = ctx._bands["swir1"] - boost * 0.5
    ctx._st = ctx._st - boost * 100.0
    return ctx


def _mean_rsei(ctx):
    arr = R.run_rsei(ctx, save=False)["arr"]
    return float(np.nanmean(arr))


def test_perscene_normalisation_masks_absolute_change():
    """P0-1 取证：逐景归一化下，整幅显著提升植被后 RSEI 均值几乎不动。

    每景都被拉伸填满 0-1，绝对退化/改善信号被系统性抹平 ——
    这正是跨期对比失效的直接证据。此断言锁定现有默认行为，防止回归。
    """
    base = _Ctx()
    base._params = {"weight_method": "equal", "allow_no_heat": True}
    boosted = _boost_vegetation(_Ctx(), 0.05)
    boosted._params = {"weight_method": "equal", "allow_no_heat": True}
    delta = abs(_mean_rsei(boosted) - _mean_rsei(base))
    assert delta < 0.02, f"逐景归一化本应压缩差异，实际差异 {delta:.4f}"


def test_fixed_range_preserves_absolute_change():
    """P0-1 修复验证：固定基准区间后，提升植被必须抬高 RSEI。

    基准景给出分量与得分区间 → 该区间固定用于两幅影像 → 差异不再被拉伸掉。
    """
    base = _Ctx()
    base._params = {"weight_method": "equal", "allow_no_heat": True}
    b = R.run_rsei(base, save=False)
    extra = b["extra"]
    names = ["greenness", "wetness", "dryness", "heat"]
    comp_range = [extra["component_norm_range"][k] for k in names]
    fixed = {
        "weight_method": "equal", "allow_no_heat": True,
        "norm_mode": "fixed",
        "norm_comp_range": comp_range,
        "norm_score_range": extra["score_norm_range"],
    }

    base._params = dict(fixed)
    m_base = _mean_rsei(base)

    boosted = _boost_vegetation(_Ctx(), 0.05)
    boosted._params = dict(fixed)
    m_boost = _mean_rsei(boosted)

    assert m_boost > m_base + 0.01, (
        f"固定区间下提升植被应抬高 RSEI，实际 {m_base:.4f} → {m_boost:.4f}")


def test_fixed_mode_requires_ranges():
    """固定模式缺区间必须给出可操作报错，而不是静默退回逐景"""
    ctx = _Ctx()
    ctx._params = {"weight_method": "equal", "norm_mode": "fixed"}
    with pytest.raises(RuntimeError) as ei:
        R.run_rsei(ctx, save=False)
    assert "norm_comp_range" in str(ei.value)


def test_fixed_mode_rejects_inverted_range():
    ctx = _Ctx()
    ctx._params = {"norm_mode": "fixed",
                   "norm_comp_range": [[0.9, 0.1]] * 4,
                   "norm_score_range": [0, 1]}
    with pytest.raises(RuntimeError) as ei:
        R.run_rsei(ctx, save=False)
    assert "上界必须大于下界" in str(ei.value)
