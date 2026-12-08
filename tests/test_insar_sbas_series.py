# -*- coding: utf-8 -*-
"""SBAS 逐像元形变时序接口测试（优化报告 P1-1）。

用合成的多波段位移 TIFF 验证坐标换算、nodata 处理与越界拒绝，
不依赖真实 SBAS 任务。
"""
import json

import numpy as np
import pytest
import rasterio
from fastapi.testclient import TestClient

from backend import app as app_mod

client = TestClient(app_mod.app)

DATES = ["2026-01-10", "2026-02-15", "2026-03-22", "2026-04-27"]


@pytest.fixture()
def sbas_run(tmp_path, monkeypatch):
    """在临时 results 根下造一个 run：4 期位移，第 (2,3) 像元为 nodata"""
    root = tmp_path / "results"
    run_dir = root / "sbasrun01"
    run_dir.mkdir(parents=True)

    h, w, n = 5, 6, len(DATES)
    data = np.zeros((n, h, w), np.float32)
    for i in range(n):
        data[i] = -3.0 * i                    # 每期沉降 3 mm
    data[:, 2, 3] = -9999.0                   # nodata 像元

    tif = run_dir / "displacement_timeseries.tif"
    with rasterio.open(tif, "w", driver="GTiff", height=h, width=w, count=n,
                       dtype="float32", nodata=-9999.0) as dst:
        dst.write(data)
    (run_dir / "report.json").write_text(
        json.dumps({"run_id": "sbasrun01", "dates": DATES}), encoding="utf-8")

    monkeypatch.setattr(app_mod, "get_results_root", lambda: str(root))
    return root


def test_series_by_row_col(sbas_run):
    r = client.get("/api/insar/sbas/series/sbasrun01", params={"row": 1, "col": 1})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["row"] == 1 and d["col"] == 1
    assert d["dates"] == DATES
    assert d["disp_mm"] == [0.0, -3.0, -6.0, -9.0]
    assert d["valid_periods"] == 4
    assert d["range_mm"] == [-9.0, 0.0]


def test_series_by_normalised_uv(sbas_run):
    """u/v 归一化坐标要换算到正确像元（预览 PNG 与栅格尺寸不同也用这个）"""
    r = client.get("/api/insar/sbas/series/sbasrun01",
                   params={"u": 0.5, "v": 0.5})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["row"] == 2 and d["col"] == 3      # 5×6 的一半
    assert d["width"] == 6 and d["height"] == 5


def test_series_nodata_becomes_null(sbas_run):
    """nodata 必须转成 JSON null，不能输出 NaN（NaN 是非法 JSON）"""
    r = client.get("/api/insar/sbas/series/sbasrun01", params={"row": 2, "col": 3})
    d = r.json()
    assert all(v is None for v in d["disp_mm"])
    assert d["valid_periods"] == 0
    assert d["range_mm"] is None
    assert "NaN" not in r.text


def test_series_out_of_range_rejected(sbas_run):
    r = client.get("/api/insar/sbas/series/sbasrun01", params={"row": 99, "col": 0})
    assert r.status_code == 400
    assert "超出范围" in r.json()["detail"]


def test_series_bad_uv_rejected(sbas_run):
    r = client.get("/api/insar/sbas/series/sbasrun01", params={"u": 1.5, "v": 0.5})
    assert r.status_code == 400
    assert "0–1" in r.json()["detail"] or "0-1" in r.json()["detail"]


def test_series_missing_run_404(sbas_run):
    r = client.get("/api/insar/sbas/series/nosuchrun", params={"row": 0, "col": 0})
    assert r.status_code == 404


def test_series_rejects_path_traversal(sbas_run):
    """run_id 会被拼进路径，必须拦住路径穿越"""
    r = client.get("/api/insar/sbas/series/..%2F..%2Fetc", params={"row": 0, "col": 0})
    assert r.status_code in (400, 404)
