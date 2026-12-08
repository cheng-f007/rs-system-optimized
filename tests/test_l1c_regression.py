"""Sentinel-2 L1C 波段识别与 BOA 偏移回归测试。

背景：L1C 波段文件无分辨率后缀（_B04.jp2），且平铺在 IMG_DATA；
L2A 带 _10m/_20m 后缀且在 R10m/R20m 子目录。此前正则只认 L2A，
导致 L1C 下载全部失败（scan_bands 返回空）。
"""
import pytest

from backend.indexer import _match, scan_bands
from backend.downloader.sentinel import (
    band_suffixes_for, BAND_SUFFIXES_L1C, BAND_SUFFIXES_L2A,
)
from backend.indices.utils import s2_boa_offset


# ---------- 波段识别 ----------
@pytest.mark.parametrize("fn,band", [
    ("T49QCC_20210502T032249_B02.jp2", "blue"),
    ("T49QCC_20210502T032249_B03.jp2", "green"),
    ("T49QCC_20210502T032249_B04.jp2", "red"),
    ("T49QCC_20210502T032249_B08.jp2", "nir"),
    ("T49QCC_20210502T032249_B11.jp2", "swir1"),
    ("T49QCC_20210502T032249_B12.jp2", "swir2"),
])
def test_match_l1c_jp2(fn, band):
    """L1C 无后缀 JP2 必须识别"""
    assert _match(fn) == band


@pytest.mark.parametrize("fn,band", [
    ("T49SCC_20261103T032911_B02_10m.jp2", "blue"),
    ("T49SCC_20261103T032911_B04_10m.jp2", "red"),
    ("T49SCC_20261103T032911_B08_10m.jp2", "nir"),
    ("T49SCC_20261103T032911_B11_20m.jp2", "swir1"),
    ("T49SCC_20261103T032911_B12_20m.jp2", "swir2"),
    ("T49SCC_20261103T032911_SCL_20m.jp2", "scl"),
])
def test_match_l2a_suffix(fn, band):
    """L2A 带后缀不受影响（回归）"""
    assert _match(fn) == band


@pytest.mark.parametrize("fn,band", [
    ("T49QCC_20210502T032249_B04.tif", "red"),
    ("T49SCC_20261103T032911_B04_10m.tif", "red"),
])
def test_match_tif(fn, band):
    """tif 下载格式（bands/tif 模式）同样兼容"""
    assert _match(fn) == band


@pytest.mark.parametrize("fn,band", [
    ("LC08_L1TP_127034_20210502_B4.TIF", "red"),
    ("LC08_L2SP_127034_20210502_SR_B4.TIF", "red"),
    ("LC08_L1TP_127034_20210502_B6.TIF", "swir1"),
])
def test_match_landsat(fn, band):
    """Landsat C2 L1/L2 不受 lookbehind 影响"""
    assert _match(fn) == band


def test_match_gf_priority():
    """GF B4=近红，必须先于通用规则，不能被判成 red"""
    assert _match("GF2_PMS1_E116.3_N39.9_20210502_L1A0001_B4.tif") == "nir"


@pytest.mark.parametrize("fn", [
    "T49QCC_20210502T032249_B8A_20m.jp2",  # B8A 窄近红不应判为 nir
    "T49QCC_20210502T032249_B05_20m.jp2",  # B05 不识别
    "T49QCC_20210502T032249_B06_20m.jp2",
    "T49QCC_20210502T032249_B09_60m.jp2",
])
def test_not_overmatch(fn):
    """非目标波段不得误匹配"""
    assert _match(fn) is None


# ---------- 下载后缀选择 ----------
def test_band_suffixes_by_level():
    l1c = "S2B_MSIL1C_20210502T032249_N0509_R018_T49QCC_20210502T104545.SAFE"
    l2a = "S2B_MSIL2A_20220228T102849_N0400_R108_T31UGR_20220228T134712.SAFE"
    assert band_suffixes_for(l1c) == BAND_SUFFIXES_L1C
    assert band_suffixes_for(l2a) == BAND_SUFFIXES_L2A
    assert "SCL_20m.jp2" not in BAND_SUFFIXES_L1C  # L1C 无 SCL
    assert "SCL_20m.jp2" in BAND_SUFFIXES_L2A


# ---------- BOA 偏移 ----------
def test_offset_l1c_no_shift():
    """L1C 是 TOA，任何基线都不得减 1000"""
    for n in ("N0204", "N0400", "N0509"):
        sid = f"S2B_MSIL1C_20210502T032249_{n}_R018_T49QCC.SAFE"
        assert s2_boa_offset({"scene_id": sid}) == 0.0


def test_offset_l2a_baseline():
    """L2A 基线 ≥04.00 减 1000，否则不减（回归）"""
    hi = "S2B_MSIL2A_20220228T102849_N0509_R108_T31UGR.SAFE"
    lo = "S2A_MSIL2A_20170105T013442_N0204_R031_T53NMJ.SAFE"
    assert s2_boa_offset({"scene_id": hi}) == -1000.0
    assert s2_boa_offset({"scene_id": lo}) == 0.0


# ---------- 端到端：L1C 平铺目录扫描 ----------
def test_scan_bands_l1c_flat(tmp_path):
    """模拟 L1C 解压后平铺目录，确认能识别全部核心波段"""
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin

    imgdir = tmp_path / "IMG_DATA"
    imgdir.mkdir()
    tf = from_origin(500000, 4200000, 10, 10)
    for b in ("B02", "B03", "B04", "B08", "B11", "B12"):
        p = imgdir / f"T49QCC_20210502T032249_{b}.jp2"
        with rasterio.open(p, "w", driver="GTiff", width=16, height=16,
                           count=1, dtype="uint16", transform=tf,
                           crs="EPSG:32649") as ds:
            ds.write(np.full((16, 16), 2000, np.uint16), 1)
    bands = scan_bands(str(tmp_path))
    assert {"blue", "green", "red", "nir", "swir1", "swir2"} <= set(bands)
    assert bands["red"].endswith("B04.jp2")


def test_scan_bands_l2a_resolution_priority(tmp_path):
    """L2A 中同一波段多分辨率副本应选期望分辨率（R10m 优先）"""
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin

    tf = from_origin(500000, 4200000, 10, 10)
    for sub, res in (("R10m", 10), ("R20m", 20), ("R60m", 60)):
        d = tmp_path / sub
        d.mkdir()
        p = d / f"T49SCC_20261103T032911_B04_{res}m.jp2"
        with rasterio.open(p, "w", driver="GTiff", width=16, height=16,
                           count=1, dtype="uint16", transform=tf,
                           crs="EPSG:32649") as ds:
            ds.write(np.full((16, 16), 2000, np.uint16), 1)
    bands = scan_bands(str(tmp_path))
    assert "R10m" in bands["red"]  # 期望分辨率胜出


# ---------- OData 节点遍历（CDSE 下载器） ----------
def test_collect_band_files_l1c_flat_img_data(monkeypatch):
    """L1C 的 IMG_DATA 是平铺 JP2，不能被当成子目录遍历"""
    from backend.downloader import sentinel as s2

    root = "https://download.example/Nodes('root')"
    granule = "https://download.example/Nodes('granule')"
    img = "https://download.example/Nodes('img')"

    def fake_ls(headers, uri):
        if uri.endswith("/Products(p)/Nodes"):
            return [{"Name": "S2B_MSIL1C_x.SAFE", "Nodes": {"uri": root}}]
        if uri == root:
            return [{"Name": "GRANULE", "Nodes": {"uri": granule}}]
        if uri == granule:
            return [{"Name": "L1C_T49SCC_A0", "Nodes": {"uri": "g1"}}]
        if uri == "g1":
            return [{"Name": "IMG_DATA", "Nodes": {"uri": img}}]
        if uri == img:
            return [{"Name": f"T49SCC_20210826T032539_{b}.jp2",
                     "ContentLength": 1000} for b in ("B02", "B03", "B04", "B08", "B11", "B12")]
        return []

    monkeypatch.setattr(s2, "_ls", fake_ls)
    files = s2._collect_band_files({}, "p")
    assert len(files) == 6
    assert all(n.endswith(".jp2") for n, _, _ in files)
    assert all(u.startswith(img) for _, u, _ in files)


def test_collect_band_files_l2a_subdirs(monkeypatch):
    """L2A 的 R10m/R20m 子目录遍历仍正常（回归）"""
    from backend.downloader import sentinel as s2

    root, granule, img = "root", "granule", "img"
    r10, r20 = "r10", "r20"

    def fake_ls(headers, uri):
        if uri.endswith("/Products(p)/Nodes"):
            return [{"Name": "S2B_MSIL2A_x.SAFE", "Nodes": {"uri": root}}]
        if uri == root:
            return [{"Name": "GRANULE", "Nodes": {"uri": granule}}]
        if uri == granule:
            return [{"Name": "L2A_T49SCC_A0", "Nodes": {"uri": "g1"}}]
        if uri == "g1":
            return [{"Name": "IMG_DATA", "Nodes": {"uri": img}}]
        if uri == img:
            return [{"Name": "R10m", "Nodes": {"uri": r10}},
                    {"Name": "R20m", "Nodes": {"uri": r20}}]
        if uri == r10:
            return [{"Name": "T49SCC_B04_10m.jp2", "ContentLength": 100}]
        if uri == r20:
            return [{"Name": "T49SCC_B11_20m.jp2", "ContentLength": 100}]
        return []

    monkeypatch.setattr(s2, "_ls", fake_ls)
    files = s2._collect_band_files({}, "p")
    assert {n for n, _, _ in files} == {"T49SCC_B04_10m.jp2", "T49SCC_B11_20m.jp2"}
