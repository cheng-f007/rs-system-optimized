"""网格对齐 / 旋转投影裁剪广播错误回归测试。

背景：用户批量处理旋转投影影像并启用边界裁剪时失败：
`RuntimeError: Could not broadcast input array from shape (667,1372) to shape (607,1372)`
根因：_repeat_align 用 np.repeat(round 倍)+切片，目标比源大不足 2 倍时不放大，
返回源形状，与 mask 形状不符；且 _bilinear_align 的 1D 边界掩码直接 & 广播失败。
修复：_repeat_align 改用 reproject；_bilinear_align 边界升维广播；align_to_grid 形状守卫。
"""
import numpy as np
import pytest
from rasterio.transform import Affine

from backend.indices.utils import align_to_grid, _repeat_align, _bilinear_align

ROT = Affine(10, 2, 500000, 1, -10, 4200000)   # b,d 非 0：旋转网格
FLAT = Affine(10, 0, 500000, 0, -10, 4200000)  # 无旋转


# ---------- 旋转网格：原 bug 复现 ----------
def test_rotated_float_upscale_607_to_667():
    """原报错场景：旋转网格 607→667，必须返回目标形状（回归核心）"""
    src = np.ones((607, 1372), np.float32)
    out = align_to_grid(src, ROT, ROT, (667, 1372), fill=np.nan,
                        resampling="bilinear")
    assert out.shape == (667, 1372)


def test_rotated_mask_assignment_no_broadcast_error():
    """对齐结果可直接与同形状 mask 做布尔赋值，不再广播失败"""
    src = np.ones((607, 1372), np.float32)
    out = align_to_grid(src, ROT, ROT, (667, 1372), fill=np.nan,
                        resampling="bilinear")
    mask = np.ones((667, 1372), bool)
    out[mask] = np.nan  # 不应抛异常
    assert out.shape == (667, 1372)


def test_rotated_downscale():
    src = np.ones((1334, 1372), np.float32)
    out = align_to_grid(src, ROT, ROT, (667, 1372), fill=np.nan,
                        resampling="bilinear")
    assert out.shape == (667, 1372)


def test_rotated_bool_mask():
    """bool 掩膜 reproject 需转 uint8，dtype 必须还原为 bool"""
    src = np.ones((607, 1372), bool)
    out = align_to_grid(src, ROT, ROT, (667, 1372), fill=False,
                        resampling="nearest")
    assert out.shape == (667, 1372)
    assert out.dtype == bool


def test_rotated_int_mask():
    src = np.ones((607, 1372), np.int32)
    out = align_to_grid(src, ROT, ROT, (667, 1372), fill=0,
                        resampling="nearest")
    assert out.shape == (667, 1372)
    assert out.dtype == np.int32


# ---------- 无旋转回归 ----------
def test_flat_bilinear_upscale():
    """无旋转 bilinear 放大（此前 _bilinear_align 1D 广播 bug）"""
    src = np.ones((607, 1372), np.float32)
    out = align_to_grid(src, FLAT, FLAT, (667, 1372), fill=np.nan,
                        resampling="bilinear")
    assert out.shape == (667, 1372)


def test_flat_bilinear_2x():
    src = np.arange(100, dtype=np.float32).reshape(10, 10)
    twice = Affine(5, 0, FLAT.c, 0, -5, FLAT.f)
    out = align_to_grid(src, FLAT, twice, (20, 20), fill=np.nan,
                        resampling="bilinear")
    assert out.shape == (20, 20)
    # 累加器若以 NaN 初始化，所有值都会被污染成 NaN（20m→10m SWIR 全无效的实 bug）
    assert np.isfinite(out).mean() > 0.95
    assert abs(float(np.nanmean(out)) - float(src.mean())) < 0.5


def test_flat_nearest_bool():
    src = np.ones((607, 1372), bool)
    out = align_to_grid(src, FLAT, FLAT, (667, 1372), fill=False,
                        resampling="nearest")
    assert out.shape == (667, 1372)
    assert out.dtype == bool


def test_same_grid_early_return():
    """同网格早退：返回同一对象，零拷贝"""
    src = np.ones((100, 100), np.float32)
    out = align_to_grid(src, FLAT, FLAT, (100, 100), fill=np.nan,
                        resampling="bilinear")
    assert out is src


# ---------- _bilinear_align 边界广播 ----------
def test_bilinear_align_edge_mask():
    """_bilinear_align 的 1D 行/列边界必须能广播成 2D（原 bug）"""
    src = np.arange(100, dtype=np.float32).reshape(10, 10)
    tr = Affine(1, 0, 0, 0, -1, 10)
    out = _bilinear_align(src, tr, Affine(0.5, 0, 0, 0, -0.5, 10),
                          (20, 20), np.nan)
    assert out.shape == (20, 20)


# ---------- 形状守卫 ----------
def test_shape_guard_via_monkeypatch(monkeypatch):
    """对齐路径产出错误形状时必须抛 ValueError 而非静默返回"""
    import backend.indices.utils as u

    def bad_align(*a, **k):
        return np.zeros((10, 10), np.float32)

    monkeypatch.setattr(u, "_bilinear_align", bad_align)
    with pytest.raises(ValueError, match="网格对齐失败"):
        align_to_grid(np.ones((10, 10), np.float32), FLAT, FLAT,
                      (20, 20), fill=np.nan, resampling="bilinear")
