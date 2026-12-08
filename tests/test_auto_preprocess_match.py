"""上传后自动识别 L1/L2 并自匹配预处理（保留人工自选）回归测试。

固化四件事：
1. 推荐规则：L1→atcorr（6S/RT/DOS 按传感器与引擎可用性门控），L2→product；
2. 逐景自动：批次可混合 L1/L2，SceneCtx 不修改共享 gopts；
3. 手动优先：pp_auto=0 时严格使用界面设置；pp_auto 默认 0 兼容历史回放；
4. 前后端契约：/api/scenes 返回 pp_recommend，前端有自动开关与手动切换。
"""
import os
import re
import sys
import tempfile

import rasterio
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import config as cfg  # noqa: E402
from backend.indices import preprocess, registry  # noqa: E402

APP_JS = os.path.join(ROOT, "frontend", "app.js")
INDEX_HTML = os.path.join(ROOT, "frontend", "index.html")


def _read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


# ---------------- 1. 推荐规则 ----------------
def test_recommend_landsat_l1_with_6s():
    rec = preprocess.recommend_preprocess(
        {"source": "landsat", "name": "LC09_L1TP_127033_20260418"},
        {"level_hint": "L1TP"}, sixs_available=True)
    assert rec["level"] == "L1"
    assert rec["mode"] == "atcorr" and rec["method"] == "6s"
    assert "6S" in rec["basis"]


def test_recommend_landsat_l1_without_6s_falls_back_rt():
    rec = preprocess.recommend_preprocess(
        {"source": "landsat", "name": "LC09_L1TP_127033_20260418"},
        {"level_hint": "L1TP"}, sixs_available=False)
    assert rec["mode"] == "atcorr" and rec["method"] == "rt"
    assert "不可用" in rec["basis"]


def test_recommend_gf_l1_never_picks_6s():
    """GF 无 6S SRF：即使引擎可用，也不能推荐 6S（否则会静默回退）。"""
    rec = preprocess.recommend_preprocess(
        {"source": "gf", "gf_level": "L1A"}, {}, sixs_available=True)
    assert rec["mode"] == "atcorr" and rec["method"] == "dos"
    assert "无 6S" in rec["basis"]


def test_recommend_l2_keeps_product():
    for src in ("landsat", "sentinel"):
        rec = preprocess.recommend_preprocess(
            {"source": src, "name": "LC09_L2SP_X" if src == "landsat" else "S2A_MSIL2A_X"},
            {"level_hint": "L2SP" if src == "landsat" else "L2A"},
            sixs_available=True)
        assert rec["mode"] == "product"
        assert "官方" in rec["reason"]


def test_detect_level_prefers_mtl_hint_for_bare_l1_names():
    """只有 _B4.TIF 时也能靠 MTL 的 PROCESSING_LEVEL 判 L1。"""
    scene = {"source": "landsat", "name": "UPLOADED",
             "bands": {"red": "/x/LC09_B4.TIF"}}
    assert preprocess.detect_level(scene, {"level_hint": "L1TP"}) == "L1"
    assert preprocess.detect_level(scene, {"level_hint": "L2SP"}) == "L2"


def test_pp_auto_default_is_manual_for_history():
    assert registry.GLOBAL_PARAMS["pp_auto"]["default"] == "0"
    got = registry.clean_global({"preprocess": "atcorr", "pp_method": "dos"})
    assert got["pp_auto"] == "0"
    assert got["preprocess"] == "atcorr" and got["pp_method"] == "dos"


# ---------------- 2. SceneCtx 逐景自动 / 手动优先 ----------------
def _write_tif(path, value):
    data = np.full((8, 8), value, np.float32)
    with rasterio.open(path, "w", driver="GTiff", width=8, height=8,
                       count=1, dtype="float32", crs="EPSG:4326",
                       transform=rasterio.transform.from_origin(0, 8, 1, 1)) as ds:
        ds.write(data, 1)


def _scene(tmp, sid, level):
    root = tmp / sid
    root.mkdir(exist_ok=True)
    pre = "" if level == "L1" else "SR_"
    band4 = f"{sid}_{pre}B4.TIF"
    band5 = f"{sid}_{pre}B5.TIF"
    _write_tif(root / band4, 0.2)
    _write_tif(root / band5, 0.4)
    (root / f"{sid}_MTL.txt").write_text(
        'GROUP = IMAGE_ATTRIBUTES\n'
        f'PROCESSING_LEVEL = "{"L1TP" if level == "L1" else "L2SP"}"\n'
        'SUN_ELEVATION = 55.0\nEND_GROUP\n', encoding="utf-8")
    return {"scene_id": sid, "name": sid, "source": "landsat",
            "date": "2026-04-18", "root": str(root),
            "bands": {"red": str(root / band4), "nir": str(root / band5)},
            "has_thermal": False}


def test_scene_ctx_auto_and_manual(tmp_path, monkeypatch):
    from backend.indices import pipeline
    monkeypatch.setattr(cfg, "SCENES_PATH", str(tmp_path / "scenes.json"))
    l1 = _scene(tmp_path, "LC09_L1TP_AUTO", "L1")
    l2 = _scene(tmp_path, "LC09_L2SP_AUTO", "L2")
    cfg.save_scenes([l1, l2])

    gopts = registry.clean_global({"pp_auto": "1"})
    before = dict(gopts)
    c1 = pipeline._prepare(l1, gopts=gopts)
    c2 = pipeline._prepare(l2, gopts=gopts)
    assert gopts == before, "自动匹配不得改写批次共享的 gopts"
    assert c1.pp_auto and c1.pp["mode"] == c1.pp_recommend["mode"]
    assert c1.pp["mode"] == "atcorr"
    assert c2.pp["mode"] == "product"
    assert c1.pp_summary()["selection_source"] == "auto"
    assert c2.pp_summary()["level_basis"].startswith("产品级别 L2")

    manual = registry.clean_global({"pp_auto": "0", "preprocess": "calib",
                                    "pp_method": "dos"})
    c3 = pipeline._prepare(l1, gopts=manual)
    assert not c3.pp_auto
    assert c3.pp["mode"] == "calib" and c3.pp["method"] == "dos"
    assert c3.pp_summary()["selection_source"] == "manual"


# ---------------- 3. API 契约 ----------------
def test_scenes_api_returns_recommendation(tmp_path, monkeypatch):
    from backend import app as appmod
    from fastapi.testclient import TestClient
    monkeypatch.setattr(cfg, "SCENES_PATH", str(tmp_path / "scenes.json"))
    scene = _scene(tmp_path, "LC09_L1TP_API", "L1")
    cfg.save_scenes([scene])
    appmod._meta_cache.clear()
    appmod._sixs_available_cache = False
    client = TestClient(appmod.app)
    got = {s["scene_id"]: s for s in client.get("/api/scenes").json()}
    rec = got["LC09_L1TP_API"]["pp_recommend"]
    assert rec["level"] == "L1" and rec["mode"] == "atcorr"
    assert rec["method"] in ("6s", "rt")


# ---------------- 4. 前端契约 ----------------
def test_html_has_auto_switch():
    html = _read(INDEX_HTML)
    m = re.search(r'<input[^>]*id="pp-auto"[^>]*>', html)
    assert m and "checked" in m.group(0), "自动匹配默认应勾选"
    assert "自动匹配" in html


def test_js_wires_auto_and_manual():
    js = _read(APP_JS)
    assert 'options.pp_auto = ppAuto.checked ? "1" : "0"' in js
    assert "s.pp_recommend" in js
    assert "function markPpManual()" in js
    assert 'autoBox && autoBox.checked) autoBox.checked = false' in js
    assert "selection_note" in js
    assert "逐景自动匹配" in js


if __name__ == "__main__":
    import pytest as _pytest
    raise SystemExit(_pytest.main([__file__, "-q"]))
