"""整景重试模式回归测试。

固化本轮需求：边界裁剪后无有效像元时，重试可触发整景处理——计算期只应用
云掩膜（跳过边界掩膜），整景算完再按原边界裁剪输出；若边界内仍无有效像元，
自动关闭云掩膜兜底重试；兜底后仍无则给出明确诊断。前端双入口（失败卡片按钮
+ 任务级 retry）与后端端点/任务工厂/任务重建均须保持契约。
"""
import inspect
import os
import sys
from types import SimpleNamespace

import numpy as np
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.indices import common, pipeline  # noqa: E402
from backend.indices.pipeline import SceneCtx  # noqa: E402


# ---------------- SceneCtx 掩膜：整景模式跳过边界掩膜 ----------------
def _mask_ctx(full_scene, *, inside, cloud=None):
    """构造仅含掩膜所需属性的轻量 ctx，直接调用未绑定的 _build_mask。"""
    c = SimpleNamespace()
    c.full_scene = full_scene
    c.inside = None
    c.clip = {"geojson": {"type": "Polygon", "coordinates": []}} if inside is not None else None
    c.opts = {"mask": "cloud"}
    c.profile = {"transform": None, "crs": None}
    c.shape = (4, 4)
    calls = {}

    def fake_clip_mask():
        c.inside = inside
        return inside

    def fake_cloud():
        return cloud

    c._clip_mask = fake_clip_mask
    c._build_cloud = fake_cloud
    return c


def test_normal_mode_merges_clip_and_cloud():
    """普通模式：掩膜 = 云掩膜 | 边界外（边界外像元被剔除）"""
    inside = np.ones((4, 4), bool)
    inside[0, :] = False
    cloud = np.zeros((4, 4), bool)
    cloud[3, :] = True
    c = _mask_ctx(False, inside=inside, cloud=cloud)
    m = SceneCtx._build_mask(c)
    assert m[0, 0] and m[3, 0]           # 边界外 + 云区都被掩膜
    assert not m[1, 1]                    # 边界内非云保留


def test_full_scene_mode_ignores_clip_mask():
    """整景模式：计算期掩膜只含云掩膜，边界外像元保留供全局统计"""
    inside = np.ones((4, 4), bool)
    inside[0, :] = False                  # 第 0 行在边界外
    cloud = np.zeros((4, 4), bool)
    cloud[3, :] = True                    # 第 3 行是云
    c = _mask_ctx(True, inside=inside, cloud=cloud)
    m = SceneCtx._build_mask(c)
    assert m is cloud                      # 直接返回云掩膜对象
    assert not m[0, 0]                     # 边界外不再被掩膜（整景保留）
    assert m[3, 0]                         # 云区仍被掩膜
    assert c.inside is inside              # 但 inside 仍被计算，供输出裁剪


def test_full_scene_mode_without_cloud_returns_none():
    """整景模式无云掩膜波段时返回 None（不做任何掩膜）"""
    c = _mask_ctx(True, inside=np.ones((4, 4), bool), cloud=None)
    assert SceneCtx._build_mask(c) is None


# ---------------- 输出裁剪：整景模式 emit 按边界裁剪 ----------------
def test_emit_clips_output_to_boundary_in_full_scene(monkeypatch):
    """整景模式 emit 保存前把边界外置 NaN，统计分母仍为边界内像元数"""
    inside = np.ones((4, 4), bool)
    inside[0, :] = False                  # 第 0 行边界外
    ctx = SimpleNamespace()
    ctx.full_scene = True
    ctx.inside = inside
    ctx.total_px = int(inside.sum())      # 12
    ctx.scene = {"scene_id": "S"}
    ctx.profile = {}
    arr = np.ones((4, 4), np.float32) * 5

    captured = {}

    def fake_save_result(scene, name, a, profile, **kw):
        captured["arr"] = a.copy()
        captured["total_px"] = kw.get("total_px")
        return {"scene_id": "S", "index": name, "stats": {}}

    monkeypatch.setattr(common, "save_result", fake_save_result)
    from backend.indices import registry
    # 用一个已注册指数名
    out = common.emit(ctx, "NDVI", arr, save=True)
    a = captured["arr"]
    assert np.isnan(a[0]).all()            # 边界外全置 NaN
    assert (a[1:] == 5).all()              # 边界内保持
    assert captured["total_px"] == 12      # 统计分母是边界内像元数


def test_emit_no_clip_in_normal_mode(monkeypatch):
    """普通模式 emit 不做输出裁剪（arr 已由掩膜处理）"""
    ctx = SimpleNamespace()
    ctx.full_scene = False
    ctx.inside = np.ones((4, 4), bool)
    ctx.total_px = None
    ctx.scene = {"scene_id": "S"}
    ctx.profile = {}
    arr = np.ones((4, 4), np.float32) * 5
    captured = {}

    def fake_save_result(scene, name, a, profile, **kw):
        captured["arr"] = a.copy()
        return {"scene_id": "S", "index": name, "stats": {}}

    monkeypatch.setattr(common, "save_result", fake_save_result)
    common.emit(ctx, "NDVI", arr, save=True)
    assert not np.isnan(captured["arr"]).any()


# ---------------- 兜底判定：边界内无有效像元 ----------------
def test_no_valid_in_clip_detection():
    """stats.valid_pct<=0 判为边界内无有效像元；有值则不触发兜底"""
    assert pipeline._no_valid_in_clip(None) is True
    assert pipeline._no_valid_in_clip({"stats": {}}) is True
    assert pipeline._no_valid_in_clip({"stats": {"valid_pct": 0.0}}) is True
    assert pipeline._no_valid_in_clip({"stats": {"valid_pct": 12.5}}) is False


def test_full_scene_failure_has_diagnosis(monkeypatch):
    """兜底后仍失败：给带诊断与建议的明确异常"""
    ctx = SimpleNamespace()
    ctx.st_nodata_detail = lambda: {
        "message": "测试诊断信息", "suggestion": "测试建议"}
    err = pipeline._full_scene_failure("LST", ctx, None, RuntimeError("raw"), "cloud")
    msg = str(err)
    assert "整景重试失败" in msg
    assert "诊断：" in msg and "测试诊断信息" in msg
    assert "建议：" in msg and "测试建议" in msg


# ---------------- 兜底流程：整景无像元 → 关云掩膜重试 ----------------
def test_run_one_full_scene_falls_back_to_no_mask(monkeypatch):
    """首次整景计算后边界内无有效像元 → 自动关云掩膜兜底成功并标记"""
    calls = []

    def fake_attempt(scene, name, bbox, gopts, params, clip, mask_override=None):
        calls.append(mask_override)
        ctx = SimpleNamespace()
        ctx.full_scene = True
        ctx.inside = np.ones((4, 4), bool)
        ctx.total_px = 16
        ctx.mask_pct = 100 if mask_override is None else None
        ctx.opts = {"mask": mask_override or gopts.get("mask", "cloud")}
        ctx.cloud_errors = []
        ctx.pp_bands = {}
        ctx.clip = None
        ctx.max_px = 0
        ctx.pp_summary = lambda: {}
        ctx.pp = {"method": "product"}
        if mask_override is None:
            # 首次：边界内无有效像元
            return {"stats": {"valid_pct": 0.0}}, None, ctx
        # 兜底关云掩膜：成功
        return {"stats": {"valid_pct": 80.0}}, None, ctx

    monkeypatch.setattr(pipeline, "_full_scene_attempt", fake_attempt)
    monkeypatch.setattr(pipeline, "_annotate", lambda info, ctx: info)
    monkeypatch.setattr(pipeline, "registry", pipeline.registry)  # no-op 保真

    update = lambda p, m="": None
    out = pipeline._run_one_full_scene(
        {"scene_id": "S"}, ["LST"], None, {"mask": "cloud"}, {}, update, 0, 1)
    assert calls == [None, "none"]          # 先整景，后关云掩膜兜底
    assert len(out) == 1
    assert out[0]["full_scene_retry"] is True
    assert out[0]["fallback_no_mask"] is True
    assert "retry_note" in out[0]


def test_run_one_full_scene_success_without_fallback(monkeypatch):
    """首次整景计算边界内有有效像元 → 不触发兜底"""
    calls = []

    def fake_attempt(scene, name, bbox, gopts, params, clip, mask_override=None):
        calls.append(mask_override)
        return {"stats": {"valid_pct": 60.0}}, None, SimpleNamespace()

    monkeypatch.setattr(pipeline, "_full_scene_attempt", fake_attempt)
    monkeypatch.setattr(pipeline, "_annotate", lambda info, ctx: info)
    out = pipeline._run_one_full_scene(
        {"scene_id": "S"}, ["LST"], None, {}, {}, lambda p, m="": None, 0, 1)
    assert calls == [None]
    assert out[0]["full_scene_retry"] is True
    assert "fallback_no_mask" not in out[0]


def test_run_one_full_scene_raises_after_failed_fallback(monkeypatch):
    """整景与关云掩膜兜底都无有效像元 → 抛确诊异常"""
    def fake_attempt(scene, name, bbox, gopts, params, clip, mask_override=None):
        ctx = SimpleNamespace()
        ctx.st_nodata_detail = lambda: {"message": "源数据问题", "suggestion": "换数据"}
        return {"stats": {"valid_pct": 0.0}}, None, ctx

    monkeypatch.setattr(pipeline, "_full_scene_attempt", fake_attempt)
    with pytest.raises(RuntimeError, match="整景重试失败"):
        pipeline._run_one_full_scene(
            {"scene_id": "S"}, ["LST"], None, {}, {}, lambda p, m="": None, 0, 1)


def test_run_one_full_scene_skips_fallback_when_mask_already_none(monkeypatch):
    """云掩膜本就关闭（none）→ 无兜底空间，直接失败"""
    calls = []

    def fake_attempt(scene, name, bbox, gopts, params, clip, mask_override=None):
        calls.append(mask_override)
        ctx = SimpleNamespace()
        ctx.st_nodata_detail = lambda: {"message": "无数据", "suggestion": "换数据"}
        return {"stats": {"valid_pct": 0.0}}, None, ctx

    monkeypatch.setattr(pipeline, "_full_scene_attempt", fake_attempt)
    with pytest.raises(RuntimeError, match="整景重试失败"):
        pipeline._run_one_full_scene(
            {"scene_id": "S"}, ["LST"], None, {"mask": "none"}, {},
            lambda p, m="": None, 0, 1)
    assert calls == [None]                  # 只尝试一次，未做关云掩膜兜底


# ---------------- 静态契约：API / 任务工厂 / 任务重建 ----------------
def test_full_scene_retry_endpoint_exists():
    """后端提供任务级整景重试端点"""
    import backend.app as app
    routes = {getattr(r, "path", "") for r in app.app.routes}
    assert "/api/tasks/{task_id}/retry-full-scene" in routes


def test_retry_task_supports_full_scene_override():
    """retry_task 支持强制覆盖整景重试标志"""
    sig = inspect.signature(__import__("backend.tasks", fromlist=["retry_task"]).retry_task)
    assert "full_scene_retry" in sig.parameters


def test_process_in_has_full_scene_field():
    import backend.app as app
    fields = app.ProcessIn.model_fields
    assert "full_scene_retry" in fields
    assert fields["full_scene_retry"].default is False


def test_rebuild_process_keeps_full_scene_flag():
    """进程重启后任务重建保留整景重试标志"""
    import backend.app as app
    payload = {"scene_ids": ["S"], "indices": ["LST"], "full_scene_retry": True}
    fn, args = app._rebuild_process(payload)
    assert fn is pipeline.run_indices
    assert args[-1] is True                # full_scene_retry 位置参数


# ---------------- 前端静态契约：双入口 + 标签 ----------------
def test_frontend_two_entries_and_labels():
    """失败卡片 + 任务列表双入口、结果标签均须存在"""
    js_path = os.path.join(ROOT, "frontend", "app.js")
    with open(js_path, encoding="utf-8") as f:
        js = f.read()
    # 任务级整景重试端点被两处调用（任务卡片 + 卡片级函数）
    assert js.count('"retry-full-scene"') >= 2
    # 失败卡片按钮与回调
    assert "class=\"btn small ghost r-full-retry\"" in js or "r-full-retry" in js
    assert "fullSceneRetryFromCard" in js
    # 成功结果卡片标签
    assert "整景重试</span>" in js
    assert "无掩膜兜底</span>" in js
    # 卡片级回退走 /api/process 且带 full_scene_retry
    assert "full_scene_retry: true" in js
