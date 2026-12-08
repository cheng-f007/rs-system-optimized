"""热红外无有效像元诊断回归测试。

固化本轮修复：LST/TVDI/RSEI 在 ST 整幅无有效像元时，不再抛笼统且带
误导性的「可能整幅被云掩膜剔除」，而是分三类根因给出可自助排查的提示：
A 源数据/定标问题、B 边界裁剪全剔除、C 云掩膜剔除全部。
RSEI 允许无热红外降级为 3 分量，不该被热度分量拖成整景失败。
"""
import os
import sys
from types import SimpleNamespace

import numpy as np
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.indices import pipeline, rsei  # noqa: E402
from backend.indices.pipeline import SceneCtx  # noqa: E402


def make_ctx(unmasked, *, cloud_mask=None, inside=None, mask="cloud",
             source="landsat", level="L2", total_px=None):
    """构造仅含诊断所需属性的轻量 ctx，直接调用 SceneCtx 未绑定方法。"""
    c = SimpleNamespace()
    c.opts = {"mask": mask}
    c._st_unmasked = lambda: unmasked
    c.level = level
    c.source = source
    c.inside = inside
    c.total_px = total_px
    c.st_nodata_detail = lambda: SceneCtx.st_nodata_detail(c)
    if cloud_mask is None:
        c.mask_pct = None
    else:
        ref = cloud_mask if inside is None else cloud_mask[inside]
        c.mask_pct = round(float(ref.mean() * 100), 1) if ref.size else None
    return c


def detail(c):
    return SceneCtx.st_nodata_detail(c)


def error(c):
    return SceneCtx.st_nodata_error(c)


# ---------------- A. 源数据 / 定标问题 ----------------
def test_unmasked_none_is_source_or_calibration():
    """连未掩膜的原始 ST 都读不到 → 判为源数据/定标问题"""
    d = detail(make_ctx(None))
    assert d["cause"] == "source_or_calibration"
    assert "180" in d["message"] and "400" in d["message"]
    assert "L2" in d["suggestion"] or "产品包" in d["suggestion"]


def test_unmasked_all_nan_is_source_or_calibration():
    """未掩膜定标结果全 NaN（DN 越界）→ 同样归为源数据/定标问题"""
    d = detail(make_ctx(np.full((4, 4), np.nan, np.float32)))
    assert d["cause"] == "source_or_calibration"


def test_sentinel_source_gets_targeted_message():
    """哨兵-2 无热红外，应给出明确的数据源提示"""
    d = detail(make_ctx(None, source="sentinel"))
    assert "哨兵-2" in d["message"]
    assert "Landsat" in d["message"]


# ---------------- B. 边界裁剪全剔除 ----------------
def test_empty_clip_is_clip_all():
    """边界栅格化后无任何像元 → 判为边界裁剪全剔除"""
    inside = np.zeros((4, 4), bool)
    c = make_ctx(np.full((4, 4), 300.0, np.float32), inside=inside, total_px=0)
    d = detail(c)
    assert d["cause"] == "clip_all"
    assert "WGS84" in d["message"] or "经纬度" in d["message"]


# ---------------- C. 云掩膜剔除全部 ----------------
def test_full_cloud_mask_is_mask_all():
    """未掩膜有效但云掩膜 100% → 判为云掩膜剔除，建议关掩膜重试"""
    unmasked = np.full((4, 4), 300.0, np.float32)
    cloud = np.ones((4, 4), bool)
    d = detail(make_ctx(unmasked, cloud_mask=cloud))
    assert d["cause"] == "mask_all"
    assert "100" in d["message"]
    assert "none" in d["suggestion"]


def test_low_mask_pct_still_mask_all_with_alternative_hint():
    """掩膜比例低于阈值却整幅无效 → 仍归 mask_all，但给出未掩膜有效的证据"""
    unmasked = np.full((4, 4), 300.0, np.float32)
    cloud = np.zeros((4, 4), bool)  # 云掩膜剔除 0%
    d = detail(make_ctx(unmasked, cloud_mask=cloud))
    assert d["cause"] == "mask_all"
    assert "未掩膜数据本身有效" in d["message"]


# ---------------- 错误文案结构 ----------------
def test_error_has_diagnosis_and_suggestion():
    """RuntimeError 必须含诊断数据与建议两部分，替代旧笼统文案"""
    e = error(make_ctx(np.full((4, 4), 300.0, np.float32),
                       cloud_mask=np.ones((4, 4), bool)))
    msg = str(e)
    assert "诊断：" in msg and "建议：" in msg
    assert "未掩膜有效像元" in msg
    assert "掩膜策略" in msg
    assert "可能整幅被云掩膜剔除" not in msg


# ---------------- 静态契约：热红外路径统一复用诊断 ----------------
def test_thermal_runners_use_shared_diagnosis():
    """LST/TVDI 抛错、RSEI 降级均须走 st_nodata_error / 无旧文案"""
    import inspect
    from backend.indices import lst, tvdi
    lst_src = inspect.getsource(lst.run_lst)
    tvdi_src = inspect.getsource(tvdi.run_tvdi)
    assert "st_nodata_error" in lst_src
    assert "可能整幅被云掩膜剔除" not in lst_src
    assert "st_nodata_error" in tvdi_src


# ---------------- LST 行为：st() 全 NaN 时抛确诊错误 ----------------
def test_run_lst_raises_diagnosed_error(monkeypatch):
    """run_lst 在 st() 全无效时抛出的异常来自 st_nodata_error()"""
    fake = SimpleNamespace()
    fake.p = lambda _i: {}
    fake.st = lambda: np.full((4, 4), np.nan, np.float32)
    sentinel = RuntimeError("DIAGNOSED")
    fake.st_nodata_error = lambda: sentinel
    from backend.indices.lst import run_lst
    with pytest.raises(RuntimeError, match="DIAGNOSED"):
        run_lst(fake, save=False)


# ---------------- RSEI 降级：ST 整幅无效不拖垮整景 ----------------
def test_rsei_degrades_to_three_components_on_dead_st(monkeypatch):
    """ST 波段存在但整幅无效且 allow_no_heat=True → 降级 3 分量并标注"""
    rng = np.random.default_rng(0)
    ndvi = rng.uniform(0.1, 0.9, (32, 32)).astype(np.float32)
    wet = rng.uniform(0.1, 0.9, (32, 32)).astype(np.float32)
    dry = rng.uniform(0.1, 0.9, (32, 32)).astype(np.float32)

    fake = SimpleNamespace()
    fake.p = lambda _i: {"allow_no_heat": True}
    fake.refl = lambda k: ndvi if k == "red" else wet
    fake.paths = {"st": "fake.tif"}
    fake.st = lambda: np.full((32, 32), np.nan, np.float32)
    fake.source = "landsat"
    fake.total_px = None
    fake.scene = {"scene_id": "S"}
    fake.profile = {}

    monkeypatch.setattr(rsei, "_wetness", lambda c: wet)
    monkeypatch.setattr(rsei, "_ndbsi", lambda c: dry)
    captured = {}

    def fake_emit(ctx, name, arr, **kw):
        captured.update(kw.get("extra") or {})
        return {"index": name, "arr": arr}

    monkeypatch.setattr(rsei, "emit", fake_emit)
    out = rsei.run_rsei(fake, save=False)
    assert out["index"] == "RSEI"
    notes = captured.get("notes") or []
    assert any("地表温度波段整幅无有效像元" in n for n in notes)
    assert "Sentinel-2 无热红外" not in " ".join(notes)
    assert "热度" not in captured.get("components", [])
