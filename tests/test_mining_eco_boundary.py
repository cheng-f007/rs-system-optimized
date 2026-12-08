"""矿山专题 / 生态监测「上传边界裁剪」回归测试

固化本轮改造：两页各建独立临时边界（miningClipAoi / ecoClipAoi），
经 uploadClipFile 上传到 /api/aoi 拿 aoi_id，逐场景请求体挂 clip 走
后端 _resolve_clip → _mining_scope 逐像元裁剪；phase3/4 跨期接口
消费已落盘 codes，不应携带 clip。

同时校验后端相关路由确实接受 clip 参数（防止误删）。
"""
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
HTML = os.path.join(ROOT, "frontend", "index.html")
APP_JS = os.path.join(ROOT, "frontend", "app.js")
ECO_JS = os.path.join(ROOT, "frontend", "eco.js")
CSS = os.path.join(ROOT, "frontend", "style.css")


def _read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


@pytest.mark.parametrize("model_name", [
    "MiningSeriesIn", "MiningBareIn", "MiningChangeIn",
    "EcoClassifyIn", "EcoGrowthIn", "EcoDegradationIn", "EcoMlPredictIn",
])
def test_backend_request_models_accept_clip(model_name):
    """后端相关请求模型必须保留 clip 字段（前端依赖它做逐像元裁剪）"""
    from backend import app as app_mod
    model = getattr(app_mod, model_name)
    assert "clip" in model.model_fields, f"{model_name} 缺少 clip 字段"


@pytest.mark.parametrize("prefix", ["mt", "ec"])
def test_boundary_controls_present(prefix):
    html = _read(HTML)
    for eid in (f"{prefix}-boundary", f"{prefix}-boundary-file",
                f"{prefix}-boundary-info", f"btn-{prefix}-boundary-preview",
                f"btn-{prefix}-boundary-clear"):
        assert f'id="{eid}"' in html, f"缺少控件 {eid}"


def test_boundary_controls_in_shared_scope_not_subtab():
    """生态边界控件必须在共用范围区，不得落在 4 个 eco-sub-ctrl 子面板内"""
    html = _read(HTML)
    eco_sec = html.split('<h3>范围与场景（共用）</h3>', 1)[1].split("</aside>", 1)[0]
    assert 'id="ec-boundary"' in eco_sec, "生态边界控件应在共用范围区"


def test_independent_aoi_variables():
    app = _read(APP_JS)
    eco = _read(ECO_JS)
    assert re.search(r"let\s+miningClipAoi\s*=", app)
    assert re.search(r"let\s+ecoClipAoi\s*=", eco)
    # 不得复用彼此/其它页的变量作为边界状态
    assert "miningClipAoi = clipAoi" not in app
    assert "ecoClipAoi = clipAoi" not in eco


def test_upload_uses_upload_clip_file_and_releases_old():
    app, eco = _read(APP_JS), _read(ECO_JS)
    assert "uploadClipFile(f)" in app and "uploadClipFile(f)" in eco
    # 成功后才释放旧边界（失败时保留，避免状态悬空 / aoi_id 泄漏）
    assert re.search(r"if\s*\(oldAoi\)\s*releaseAoi\(oldAoi\)", app)
    assert re.search(r"if\s*\(oldAoi\)\s*releaseAoi\(oldAoi\)", eco)


def test_mining_requests_carry_clip():
    app = _read(APP_JS)
    for route in ("/api/mining/tailings-series", "/api/mining/bare-grade",
                  "/api/mining/dump-change"):
        idx = app.index(route)
        chunk = app[idx:idx + 320]
        assert "clip" in chunk, f"{route} 请求体未携带 clip"


def test_eco_requests_carry_clip():
    eco = _read(ECO_JS)
    for route in ("/api/eco/classify", "/api/eco/growth",
                  "/api/eco/degradation", "/api/eco/ml/predict"):
        idx = eco.index(route)
        chunk = eco[idx:idx + 360]
        assert "clip" in chunk, f"{route} 请求体未携带 clip"


def test_phase34_series_not_given_clip():
    """phase3/4 跨期接口走 ecoSeriesPost，请求体不应带 clip（消费已落盘 codes）"""
    eco = _read(ECO_JS)
    fn = eco.split("function ecoSeriesPost", 1)[1].split("\n}", 1)[0]
    assert "clip" not in fn, "ecoSeriesPost 不应注入 clip"


def test_pagehide_releases_both_new_aois():
    app = _read(APP_JS)
    tail = app.split('window.addEventListener("pagehide"', 1)[1].split("});", 1)[0]
    assert "releaseAoi(miningClipAoi)" in tail
    assert "ecoClipAoi" in tail


def test_no_new_scroll_or_focus_listeners():
    """新增边界控件不得引入 focus/wheel 监听（沿用全局加固）"""
    for path in (APP_JS, ECO_JS):
        js = _read(path)
        # 允许的 wheel 只有 app.js 顶部那一处全局委托
        assert len(re.findall(r'addEventListener\("wheel"', js)) <= (1 if path == APP_JS else 0)


def test_boundary_box_no_inner_scroll():
    css = _read(CSS)
    m = re.search(r"\.boundary-box\s*\{([^}]*)\}", css)
    assert m, "缺少 .boundary-box 样式"
    body = m.group(1)
    assert "max-height" not in body and "overflow" not in body, (
        "边界框不得形成嵌套滚动容器")
