"""LST 产品级别标注回归：L1=亮温，L2=地表温度，禁止混用。

修复背景：用户用 Landsat C2 L1 数据算 LST，界面标注「L2 地表温度产品
（已含发射率校正）」，而 L1 热红外经 K1/K2 反演得到的只是亮温（BT），
未做发射率校正，物理上不等于地表温度（LST）。本测试固化正确标注。
"""
import os
import sys
from types import SimpleNamespace

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.indices import lst, registry  # noqa: E402


def _ctx(level):
    c = SimpleNamespace()
    c.p = lambda _i: {"unit": "C", "anomaly": False, "class_mode": "fixed"}
    c.st = lambda: np.full((8, 8), 300.0, np.float32)
    c.level = level
    c.scene = {"scene_id": "S"}
    c.profile = {}
    c.total_px = None
    captured = {}
    c._captured = captured
    return c


def _emit(ctx, name, arr, **kw):
    ctx._captured.update(kw.get("extra") or {})
    return {"index": name, "arr": arr}


def test_l1_label_is_brightness_temperature(monkeypatch):
    monkeypatch.setattr(lst, "emit", _emit)
    ctx = _ctx("L1")
    lst.run_lst(ctx, save=False)
    note = ctx._captured["note"]
    assert "L1" in note
    assert "亮温" in note
    assert "非地表温度" in note
    assert "发射率校正" in note


def test_l2_label_keeps_surface_temperature(monkeypatch):
    monkeypatch.setattr(lst, "emit", _emit)
    ctx = _ctx("L2")
    lst.run_lst(ctx, save=False)
    note = ctx._captured["note"]
    assert "L2" in note
    assert "地表温度" in note
    assert "已含发射率校正" in note


def test_registry_formula_covers_both_levels():
    spec = registry.SPECS["LST"]
    assert "L1" in spec["formula"] and "L2" in spec["formula"]
    assert "亮温" in spec["formula"] or "亮温" in spec["desc"]
