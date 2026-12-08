"""五期机器学习分类单元测试：精度评价 / 样本 / 模型持久化 / API 降级

不依赖真实影像的部分全部用合成数组；端到端训练用合成 GF 场景（若已注册）。
"""
import numpy as np
import pytest

from backend.eco import (
    ml_accuracy as acc, ml_samples as smp, ml_features as feat,
    LGB_AVAILABLE, ml_status, ml_list_models,
)


# ---------------- 精度评价 ----------------
def test_confusion_matrix():
    yt = np.array([0, 1, 1, 2, 2])
    yp = np.array([0, 1, 2, 2, 1])
    M = acc.confusion_matrix(yt, yp, 3)
    assert M.sum() == 5
    assert M[0, 0] == 1 and M[1, 1] == 1 and M[2, 2] == 1
    assert M[1, 2] == 1 and M[2, 1] == 1


def test_accuracy_report_perfect():
    M = np.array([[5, 0, 0], [0, 6, 0], [0, 0, 7]])
    r = acc.accuracy_report(M)
    assert r["OA"] == 1.0
    assert r["Kappa"] == 1.0
    assert r["mF1"] == 1.0
    assert all(p["F1"] == 1.0 for p in r["per_class"])


def test_accuracy_report_known():
    M = np.array([[5, 1, 0], [2, 6, 1], [0, 1, 7]])
    r = acc.accuracy_report(M, {0: "a", 1: "b", 2: "c"})
    assert r["N"] == 23
    assert r["OA"] == pytest.approx(0.7826, abs=1e-3)
    assert r["Kappa"] == pytest.approx(0.6724, abs=1e-3)
    assert r["per_class"][0]["name"] == "a"


def test_mcnemar_significant():
    # A 全对；B 错 20 个 → b=20, c=0 → 差异显著，A 更优
    yt = np.ones(30, bool)
    a = np.ones(30, bool)
    b = np.ones(30, bool)
    b[:20] = False
    r = acc.mcnemar(a, b)
    assert r["b"] == 20 and r["c"] == 0
    assert r["significant"] is True
    assert r["better"] == "A(tree)"


def test_mcnemar_identical():
    r = acc.mcnemar([1, 0, 1], [1, 0, 1])
    assert r["p"] == 1.0 and r["significant"] is False


def test_area_adjusted_sum():
    M = np.array([[5, 1, 0], [2, 6, 1], [0, 1, 7]])
    r = acc.area_adjusted_estimate(M, 100.0)
    assert len(r["areas_km2"]) == 3
    assert sum(r["areas_km2"]) == pytest.approx(100.0, abs=1e-2)


def test_spatial_holdout_disjoint():
    rows = np.arange(100)
    cols = np.arange(100)
    tr, va, nblk = acc.spatial_holdout(rows, cols, 0.2, 8)
    assert set(tr.tolist()).isdisjoint(set(va.tolist()))
    assert len(tr) + len(va) == 100
    assert nblk > 1


# ---------------- 样本 ----------------
def test_remap_worldcover():
    raw = np.array([[10, 20, 30], [40, 50, 80], [60, 70, 95]], np.uint8)
    m = smp._remap_labels(raw, smp.WC_MAP)
    assert m[0, 0] == 1 and m[0, 1] == 2 and m[0, 2] == 3
    assert m[1, 0] == 5 and m[1, 1] == 6 and m[1, 2] == 4
    assert m[2, 0] == 0 and m[2, 1] == 0 and m[2, 2] == 1


def test_erode_boundaries():
    codes = np.zeros((5, 5), np.uint8)
    codes[1:4, 1:4] = 1        # 3x3 块
    er = smp._erode_boundaries(codes, 1)
    assert er[2, 2] == 1        # 中心保留
    assert er[1, 1] == 0        # 边界被侵蚀


def test_worldcover_tile():
    assert smp.worldcover_tile(38.2, 109.4) == "N36E108"
    assert smp.worldcover_tile(-1.5, -5.0) == "S03W006"


def test_stratified_sample_cap():
    rng = np.random.default_rng(0)
    n = 500
    rows = rng.integers(0, 40, n)
    cols = rng.integers(0, 40, n)
    labels = rng.integers(1, 7, n).astype(np.uint8)
    out = smp.stratified_sample(rows, cols, labels, max_per_class=20,
                                max_total=60, block_size=1, seed=1)
    assert out["rows"].size <= 60
    assert all(v <= 20 for v in out["per_class"].values())
    assert set(np.unique(out["y"])).issubset(set(range(1, 7)))


# ---------------- 状态 ----------------
def test_status_shape():
    st = ml_status()
    assert set(["available", "model_count", "feature_order", "classes"]) <= set(st)
    assert st["available"] == LGB_AVAILABLE
    assert len(st["feature_order"]) == 14


# ---------------- API 降级 ----------------
def test_api_routes_and_status():
    from fastapi.testclient import TestClient
    from backend.app import app
    c = TestClient(app)
    paths = [r.path for r in app.routes]
    for p in ("/api/eco/ml/status", "/api/eco/ml/train", "/api/eco/ml/models",
              "/api/eco/ml/activate", "/api/eco/ml/predict", "/api/eco/ml/compare"):
        assert p in paths
    r = c.get("/api/eco/ml/status")
    assert r.status_code == 200
    assert "available" in r.json()
    r = c.post("/api/eco/ml/train", json={"scene_ids": []})
    assert r.status_code == 400
