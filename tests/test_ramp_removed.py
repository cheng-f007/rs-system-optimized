"""色带切换功能下线回归测试（战略重心转向专题应用）

固化本轮决策：
- 剔除「用户可切换色带层」：前端色带下拉框、/api/ramps、/api/recolor、前端切换状态与函数。
- 保留「底层固定配色渲染基础」：colorize / save_result / 符号化，确保指数与专题应用正常出图。
- 专题应用模块（矿山/生态）本不依赖色带切换，保持零改动。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402
from backend.app import app  # noqa: E402
from backend.indices import registry, utils  # noqa: E402

client = TestClient(app)


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


# ---------- 后端：对外切换接口下线 ----------

def test_ramps_route_removed():
    assert client.get("/api/ramps").status_code == 404


def test_recolor_route_removed():
    assert client.get("/api/recolor/FAKE/NDVI?ramp=veg").status_code == 404


def test_paths_not_in_openapi():
    paths = client.get("/openapi.json").json()["paths"]
    assert not any(p.startswith("/api/recolor") for p in paths)
    assert "/api/ramps" not in paths


# ---------- 后端：底层固定配色保留（出图必需） ----------

def test_underlying_palette_preserved():
    # 固定色带常量仍在，save_result 等渲染链路依赖它们
    assert registry.RAMP_DEFS
    assert utils.RAMPS
    assert set(utils.RAMPS) == set(registry.RAMP_DEFS)
    assert callable(utils.colorize)
    assert callable(utils.save_result)
    assert callable(utils.recolor_preview)  # 底层能力保留，仅不再对外暴露


def test_colorize_still_works():
    import numpy as np
    arr = np.linspace(0, 1, 100, dtype=np.float32).reshape(10, 10)
    out = utils.colorize(arr, 0, 1, ramp=utils.RAMPS["veg"])
    assert out.shape == (10, 10, 3)


# ---------- 前端：色带切换 UI 与状态清除 ----------

def test_frontend_ramp_ui_removed():
    html = _read("frontend/index.html")
    assert 'id="result-ramp"' not in html
    assert "ramp-pick" not in html


def test_frontend_ramp_logic_removed():
    js = _read("frontend/app.js")
    assert "activeRamp" not in js
    assert 'apiFetch("/api/ramps")' not in js
    assert "/api/recolor/" not in js
    assert "rampMeta" not in js


def test_css_ramp_pick_removed():
    css = _read("frontend/style.css")
    assert ".ramp-pick" not in css


# ---------- 专题应用：零改动，核心 API 仍在 ----------

def test_thematic_apps_untouched():
    paths = client.get("/openapi.json").json()["paths"]
    thematic = [p for p in paths if p.startswith("/api/mining") or p.startswith("/api/eco")]
    assert thematic, "专题应用（矿山/生态）API 应保留"
