"""单文件多波段影像导入的测试。

重点不是「能导入」，而是三件容易出错的事：
1. 波段顺序是否被如实执行（猜错会红蓝互换，比报错更危险）；
2. alpha 波段是否被丢弃（否则第 4 波段被当成近红外，NDVI 全错）；
3. 注册场景时是否绕过了文件名推断（拆出的文件名形如 xxx_red.tif，
   但 scan_bands 的通用规则会把 _B3 之类识别成 red，靠命名不可靠）。
"""
from __future__ import annotations

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from backend import indexer, importer


def _write_tif(path, n_bands: int, h: int = 64, w: int = 64):
    """造一个多波段 GeoTIFF：第 k 波段整体填 1000*(k+1)，便于核对映射"""
    data = np.zeros((n_bands, h, w), dtype=np.uint16)
    for k in range(n_bands):
        data[k] = 1000 * (k + 1)
    data[0, 10:30, 10:30] = 9000          # 一块高亮区，供预览拉伸
    profile = {
        "driver": "GTiff", "height": h, "width": w, "count": n_bands,
        "dtype": "uint16", "crs": "EPSG:32649",
        "transform": from_origin(500000, 4200000, 0.8, 0.8),
    }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(data)
    return data


@pytest.fixture()
def no_scene_write(monkeypatch):
    """注册场景时只收集参数，不落到真实场景索引"""
    captured = {}

    def _fake_upsert(scene):
        captured.update(scene)

    monkeypatch.setattr(indexer, "upsert_scene", _fake_upsert)
    return captured


def test_probe_reports_band_count_and_suggest(tmp_path):
    src = tmp_path / "a.tif"
    _write_tif(src, 4)
    info = importer.probe(str(src))
    assert info["count"] == 4
    assert info["crs"] == "EPSG:32649"
    # 4 波段默认按 GF 系（蓝绿红近红）
    assert info["suggest_order"] == "bgrn"
    assert len(info["bands"]) == 4
    assert info["bands"][0]["min"] == 1000.0
    assert "bgrn" in info["orders"]


def test_probe_suggests_rgb_for_three_bands(tmp_path):
    src = tmp_path / "b.tif"
    _write_tif(src, 3)
    assert importer.probe(str(src))["suggest_order"] == "rgb"


def test_import_bgrn_maps_bands_by_order(tmp_path, no_scene_write):
    src = tmp_path / "c.tif"
    data = _write_tif(src, 4)
    res = importer.import_tif(str(src), name="c.tif", band_order="bgrn",
                              root_base=str(tmp_path / "scene"))
    assert set(res["bands"]) == {"blue", "green", "red", "nir"}
    # 第 1 波段（DN 1000）应落到 blue，且按反射率×10000 → 0.1
    with rasterio.open(tmp_path / "scene" / f"{res['scene_id']}_blue.tif") as ds:
        assert ds.read(1)[0, 0] == pytest.approx(data[0, 0, 0] / 10000.0, rel=1e-5)
    # 第 3 波段（DN 3000）落到 red
    with rasterio.open(tmp_path / "scene" / f"{res['scene_id']}_red.tif") as ds:
        assert ds.read(1)[0, 0] == pytest.approx(data[2, 0, 0] / 10000.0, rel=1e-5)
    # 拆出的文件是单波段、float32、保留 CRS/transform
    with rasterio.open(tmp_path / "scene" / f"{res['scene_id']}_nir.tif") as ds:
        assert ds.count == 1
        assert ds.dtypes[0] == "float32"
        assert ds.crs is not None
        assert abs(ds.transform.a - 0.8) < 1e-9


def test_import_rgb_order_differs_from_bgrn(tmp_path, no_scene_write):
    """同一文件换顺序导入，red 应取到不同波段 —— 证明顺序是真被执行的"""
    src = tmp_path / "d.tif"
    data = _write_tif(src, 3)
    res = importer.import_tif(str(src), name="d.tif", band_order="rgb",
                              root_base=str(tmp_path / "s1"))
    with rasterio.open(tmp_path / "s1" / f"{res['scene_id']}_red.tif") as ds:
        assert ds.read(1)[0, 0] == pytest.approx(data[0, 0, 0] / 10000.0, rel=1e-5)


def test_import_without_nir_warns(tmp_path, no_scene_write):
    src = tmp_path / "e.tif"
    _write_tif(src, 3)
    res = importer.import_tif(str(src), name="e.tif", band_order="rgb",
                              root_base=str(tmp_path / "scene"))
    assert "nir" not in res["bands"]
    assert any("近红外" in w for w in res["warnings"])
    # 没有 nir 也必须注册成功：建筑提取能靠亮度兜底
    assert res["scene"]["bands"].keys() == res["bands"].keys()


def test_import_rgba_drops_alpha(tmp_path, no_scene_write):
    src = tmp_path / "f.tif"
    _write_tif(src, 4)
    res = importer.import_tif(str(src), name="f.tif", band_order="rgba",
                              root_base=str(tmp_path / "scene"))
    assert set(res["bands"]) == {"red", "green", "blue"}
    assert not (tmp_path / "scene" / f"{res['scene_id']}_nir.tif").exists()


def test_import_rejects_missing_red(tmp_path, no_scene_write):
    """2 波段影像只够蓝-绿，没有红光就合成不了真彩色，应明确报错"""
    src = tmp_path / "g.tif"
    _write_tif(src, 2)
    with pytest.raises(RuntimeError) as e:
        importer.import_tif(str(src), name="g.tif", band_order="rgb",
                            root_base=str(tmp_path / "scene"))
    assert "red" in str(e.value) or "缺少" in str(e.value)


def test_import_generates_preview(tmp_path, no_scene_write):
    src = tmp_path / "h.tif"
    _write_tif(src, 3)
    res = importer.import_tif(str(src), name="h.tif", band_order="rgb",
                              root_base=str(tmp_path / "scene"))
    assert res["preview"] and (tmp_path / "scene" / "preview_rgb.png").exists()


def test_default_order_used_when_not_given(tmp_path, no_scene_write):
    src = tmp_path / "i.tif"
    _write_tif(src, 4)
    res = importer.import_tif(str(src), name="i.tif",
                              root_base=str(tmp_path / "scene"))
    assert res["band_order"] == "bgrn"
    assert "nir" in res["bands"]


def test_imported_bands_survive_calibration(tmp_path, no_scene_write):
    """回归测试：这是导入功能最容易踩的坑。

    未知来源（upload）在 calibrate 里走「按原值」分支，随后 reflectance_invalid
    会把 >1 的值判为超物理范围并置 NaN。所以 uint16 的 DN（几百~几千）若原样
    落盘，整幅影像会变成全 NaN —— 表现为提取任务成功但 0 个多边形，且不报错。
    """
    src = tmp_path / "j.tif"
    _write_tif(src, 4)
    res = importer.import_tif(str(src), name="j.tif", band_order="bgrn",
                              root_base=str(tmp_path / "scene"))
    from backend.indices import preprocess

    with rasterio.open(tmp_path / "scene" / f"{res['scene_id']}_red.tif") as ds:
        arr = ds.read(1)
    out, _rec = preprocess.calibrate(arr, "red", "upload", "L2", {})
    assert np.isfinite(out).mean() > 0.95, "导入的 DN 未换算到反射率，calibrate 后全 NaN"
    assert 0.0 <= float(np.nanmax(out)) <= 1.0


def test_uint8_image_normalized_by_255(tmp_path, no_scene_write):
    """无人机正射常见 8 位 RGB：应 /255 而不是 /10000"""
    src = tmp_path / "k.tif"
    h = w = 32
    data = np.full((3, h, w), 200, dtype=np.uint8)
    with rasterio.open(src, "w", driver="GTiff", height=h, width=w, count=3,
                       dtype="uint8", crs="EPSG:32649",
                       transform=from_origin(500000, 4200000, 0.8, 0.8)) as ds:
        ds.write(data)
    res = importer.import_tif(str(src), name="k.tif", band_order="rgb",
                              root_base=str(tmp_path / "scene"))
    assert res["scale"] == pytest.approx(1 / 255.0)
    with rasterio.open(tmp_path / "scene" / f"{res['scene_id']}_red.tif") as ds:
        assert ds.read(1)[0, 0] == pytest.approx(200 / 255.0, rel=1e-4)
