"""进阶优化回归测试。

固化本轮多专家裁决并实施的 6 项确定性优化：
1. 差值「变好/变差」极性按指数语义区分（LST/TVDI/BSI 升高=退化）
2. /api/aoi 增加 WGS84 经纬度校验（拒绝米制投影坐标）
3. credsda_url -> cresda_url 拼写修正
4. InSAR 已下线下载文案清理
5. syncSarFields -> syncSourceFields 函数更名
6. README 章节编号严格递增
"""
import json
import os
import re
import sys

import numpy as np
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402
from backend.app import app, _change_stats, _LOWER_IS_BETTER  # noqa: E402

client = TestClient(app)


# ---------------- 1. 差值极性语义 ----------------
def test_lower_better_set():
    """确认极性表包含 LST/TVDI/BSI，且不含植被/水体指数"""
    assert {"LST", "TVDI", "BSI"} <= _LOWER_IS_BETTER
    for name in ("NDVI", "EVI", "SAVI", "FVC", "NDWI", "RSEI"):
        assert name not in _LOWER_IS_BETTER


def test_change_stats_lst_inverted():
    """LST：升温(+)=变差、降温(-)=变好，与 higher-better 相反"""
    vals = np.array([-2.0, -1.5, 0.0, 1.5, 2.0])
    c = _change_stats(vals, th=1.0, index="LST", nv_full=5, pxkm2=1.0)
    assert c["polarity"] == "lower_is_better"
    assert c["improved_pct"] == 40.0   # 两个 <-1 的值
    assert c["degraded_pct"] == 40.0   # 两个 >+1 的值
    assert c["stable_pct"] == 20.0


def test_change_stats_tvdi_bsi_inverted():
    """TVDI/BSI 同为 lower-better，极性一致"""
    vals = np.array([-0.1, 0.1])
    for name in ("TVDI", "BSI"):
        c = _change_stats(vals, th=0.05, index=name, nv_full=2, pxkm2=1.0)
        assert c["improved_pct"] == 50.0
        assert c["degraded_pct"] == 50.0
        assert c["polarity"] == "lower_is_better"


def test_change_stats_ndvi_normal():
    """NDVI：升高=变好（历史口径保持不变）"""
    vals = np.array([-2.0, -1.5, 0.0, 1.5, 2.0])
    c = _change_stats(vals, th=0.02, index="NDVI", nv_full=5, pxkm2=1.0)
    assert c["polarity"] == "higher_is_better"
    assert c["improved_pct"] == 40.0   # >+th
    assert c["degraded_pct"] == 40.0   # <-th


def test_change_stats_fvc_normal():
    """FVC 保持 higher-better，且面积换算正确"""
    vals = np.array([0.1, -0.1, 0.0, 0.0])
    c = _change_stats(vals, th=0.05, index="FVC", nv_full=100, pxkm2=0.5)
    assert c["improved_pct"] == 25.0
    assert c["degraded_pct"] == 25.0
    assert c["improved_km2"] == round(100 * 0.5 * 0.25, 2)
    assert c["polarity"] == "higher_is_better"


# ---------------- 2. AOI CRS 校验 ----------------
def test_aoi_reject_projected_coords():
    """米制投影坐标（UTM）须被 400 拒绝，提示重投影"""
    proj = {"type": "Polygon", "coordinates": [[
        [500000, 4000000], [600000, 4000000],
        [600000, 4100000], [500000, 4100000], [500000, 4000000]]]}
    r = client.post("/api/aoi", files={
        "file": ("proj.geojson", json.dumps(proj).encode(), "application/geo+json")})
    assert r.status_code == 400
    assert "经纬度" in r.json()["detail"]


@pytest.mark.parametrize("lon,lat,ok", [
    (180.2, 90.2, True),    # 容差内通过
    (180.6, 45.0, False),   # 超限拒绝
    (109.0, 38.0, True),    # 正常值
])
def test_aoi_bounds_tolerance(lon, lat, ok):
    """经纬度容差边界行为（0.5° 容差，与 spatial_match 一致）"""
    gj = {"type": "Polygon", "coordinates": [[
        [lon - 0.01, lat - 0.01], [lon, lat - 0.01],
        [lon, lat], [lon - 0.01, lat], [lon - 0.01, lat - 0.01]]]}
    r = client.post("/api/aoi", files={
        "file": ("b.geojson", json.dumps(gj).encode(), "application/geo+json")})
    if ok:
        assert r.status_code == 200
    else:
        assert r.status_code == 400


# ---------------- 3. credsda -> cresda 契约 ----------------
def test_lutan_url_key_spelling():
    """陆探检索引导返回 cresda_url（正确拼写），旧键不再出现"""
    r = client.post("/api/lutan/assist", json={
        "bbox": [109.0, 38.0, 110.0, 39.0],
        "start": "2024-01-01", "end": "2024-12-31"})
    assert r.status_code == 200
    d = r.json()
    assert "cresda_url" in d
    assert "credsda_url" not in d


# ---------------- 4/5. 前端文案与函数更名（静态契约） ----------------
def test_insar_download_text_removed():
    """InSAR 已下线下载文案从前后端彻底移除"""
    app_js = open(os.path.join(ROOT, "frontend", "app.js"), encoding="utf-8").read()
    readme = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    assert "粘贴 CRESDA 订单下载链接" not in app_js
    assert "粘贴 CRESDA 订单审核后的下载链接" not in readme


def test_sync_source_fields_renamed():
    """遗留函数名 syncSarFields 不得残留"""
    app_js = open(os.path.join(ROOT, "frontend", "app.js"), encoding="utf-8").read()
    assert "syncSarFields" not in app_js
    assert "function syncSourceFields()" in app_js


# ---------------- 6. README 章节编号 ----------------
def test_readme_section_numbers_monotonic():
    """README 第 8 章子节编号须严格递增 8.1..8.7"""
    readme = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    nums = [int(m) for m in re.findall(r"^### 8\.(\d+)", readme, re.M)]
    assert nums == sorted(nums), f"章节编号乱序: {nums}"
    assert nums == list(range(1, len(nums) + 1)), f"章节编号不连续: {nums}"
