"""通用工具：波段读取与网格对齐、反射率定标、掩膜对齐、分级统计、配色与输出"""
import json
import math
import os
import re
import uuid
import warnings
from urllib.parse import quote

import numpy as np
import rasterio
from rasterio import windows
from rasterio.enums import Resampling
from rasterio.errors import NotGeoreferencedWarning
from rasterio.transform import Affine
from rasterio.warp import transform as _warp_transform

from ..config import get_results_root

# ---------------- 云/无效像元类别 ----------------
# Sentinel-2 SCL：3=云阴影 8=中概率云 9=高概率云 10=薄卷云
SCL_CLOUD = (3, 8, 9, 10)
# 严格模式追加：1=饱和/缺陷 11=雪
SCL_STRICT = (1, 11)
SCL_NODATA = (0,)
# Landsat QA_PIXEL 位（USGS LSDS-1330）：1=膨胀云 2=卷云 3=云 4=云阴影
# 云像元没有可恢复的地表信号，必须剔除；云影只是照度下降，比值型指数
# （NDVI/NDBSI/缨帽湿度）与亮温仍可用。低太阳高度角时 QA 云影算法会把
# 地形阴影/暗地表大量误判为云影（本景 36.16°：云影 3.08% vs 实云 0.73%），
# 且云影置信度位(bits 10-11)对本景全为高置信度(3)，分级无法保留任何像元。
# 因此常规模式只剔除云，云影交由「严格」模式，避免把成片有效地表挖成空洞。
QA_CLOUD_BITS = (1, 2, 3)
# 严格模式追加：0=填充 4=云影 5=雪
QA_STRICT_BITS = (0, 4, 5)

REFL_MAX = 1.6      # 反射率合理上限（Landsat C2 SR 可达 ~1.6）
REFL_MIN = -0.05    # 低于此值视为无效（定标/大气校正残差）


# ---------------- 波段时间窗读取 ----------------
def _aoi_window(src, bbox):
    """将 EPSG:4326 bbox 转换到影像坐标系并求窗口"""
    x1, y1, x2, y2 = bbox
    if src.crs is not None and src.crs.to_epsg() != 4326:
        tx, ty = _warp_transform("EPSG:4326", src.crs, [x1, x2], [y1, y2])
        x1, x2, y1, y2 = tx[0], tx[1], ty[0], ty[1]
        if x1 > x2:
            x1, x2 = x2, x1
        if y1 > y2:
            y1, y2 = y2, y1
    win = windows.from_bounds(x1, y1, x2, y2, transform=src.transform)
    try:
        win = win.round_offsets().round_lengths().intersection(
            windows.Window(0, 0, src.width, src.height))
    except Exception:
        # rasterio 1.5 对完全不相交的窗口直接抛 WindowError
        raise ValueError("AOI 超出影像范围")
    if win.width <= 0 or win.height <= 0:
        raise ValueError("AOI 超出影像范围")
    return win


def _sampled_grid(win, src_transform, max_px):
    """按最大像元数计算降采样网格，返回 (out_shape, transform)

    不需要降采样时返回 (None, None)。反射率用平均重采样保留光谱均值，
    分类波段（raw=True）在读取处改用最近邻，避免类别被插值出来。
    """
    if not max_px:
        return None, None
    npx = float(win.width) * float(win.height)
    if npx <= float(max_px):
        return None, None
    f = math.sqrt(float(max_px) / npx)
    oh = max(1, int(round(win.height * f)))
    ow = max(1, int(round(win.width * f)))
    tr = windows.transform(win, src_transform)
    tr = tr * Affine.scale(win.width / ow, win.height / oh)
    return (oh, ow), tr


def read_band_grid(path: str, bbox=None, raw: bool = False, max_px=None):
    """读取波段窗口，返回 (数组 float32, 窗口仿射变换)

    raw=True 时不处理 nodata（用于 SCL/QA 等整型分类波段）
    max_px 给定时，若窗口像元数超过该值则降采样读取（控制内存峰值）
    """
    with rasterio.open(path) as src:
        win = windows.Window(0, 0, src.width, src.height)
        if bbox is not None:
            try:
                win = _aoi_window(src, bbox)
            except ValueError as e:
                raise RuntimeError(f"AOI 裁剪失败: {e}")
        out_shape, otr = _sampled_grid(win, src.transform, max_px)
        if out_shape:
            if raw:
                # 分类波段（SCL/QA）：必须最近邻，避免插值出类别
                arr = src.read(1, window=win, out_shape=out_shape,
                               resampling=Resampling.nearest).astype(np.float32)
            else:
                # 反射率降采样：GDAL average 会忽略声明的 nodata（等价于在有效
                # 像元上做 nanmean）；masked+filled 再确保整块无效时为 NaN。
                ma = src.read(1, window=win, out_shape=out_shape,
                              resampling=Resampling.average, masked=True)
                arr = ma.filled(np.nan).astype(np.float32)
            tr = otr
        else:
            arr = src.read(1, window=win).astype(np.float32)
            tr = windows.transform(win, src.transform)
        nodata = src.nodata
    if not raw:
        if nodata is not None and np.isfinite(nodata):
            arr[np.isclose(arr, nodata)] = np.nan
        arr[arr <= -3.4e38] = np.nan
        arr[~np.isfinite(arr)] = np.nan
    return arr, tr


def read_band(path: str, bbox=None) -> np.ndarray:
    return read_band_grid(path, bbox)[0]


def read_profile(path: str, bbox=None, max_px=None) -> dict:
    """返回精简 profile（仅保留写出与网格对齐所需字段）"""
    with rasterio.open(path) as src:
        win = windows.Window(0, 0, src.width, src.height)
        if bbox is not None:
            try:
                win = _aoi_window(src, bbox)
            except ValueError as e:
                raise RuntimeError(f"AOI 裁剪失败: {e}")
        out_shape, otr = _sampled_grid(win, src.transform, max_px)
        if out_shape:
            width, height, tr = out_shape[1], out_shape[0], otr
        else:
            width, height = int(win.width), int(win.height)
            tr = windows.transform(win, src.transform)
        return {"driver": "GTiff", "width": width, "height": height,
                "count": 1, "dtype": "float32", "crs": src.crs,
                "transform": tr, "nodata": src.nodata}


# ---------------- 网格对齐 ----------------
def _repeat_align(arr, src_transform, dst_transform, dst_shape, fill):
    """旋转网格兜底对齐：用 reproject 做真正的仿射重映射。

    旧实现用 np.repeat(round 倍)+切片，存在两处致命缺陷：
      1. 目标比源大不足 2 倍时 round=1 → 不放大，返回形状仍是源形状，
         与 dst_shape 不符，导致下游 `arr[mask]=...` 广播失败
         （实测源 607×1372、目标 667×1372 即返回 607×1372）。
      2. fill 参数从未使用，源外边缘无无效语义。
    reproject 同时解决形状、fill 与旋转网格的地理配准正确性。
    分类掩膜（bool/整型）用 nearest 保持类别值，连续波段用 bilinear。
    """
    from rasterio.warp import reproject as _reproject

    th, tw = int(dst_shape[0]), int(dst_shape[1])
    if arr.shape[:2] == (th, tw) and np.allclose(
            np.array(tuple(src_transform)[:6]),
            np.array(tuple(dst_transform)[:6]), atol=1e-9):
        return arr
    is_bool = (arr.dtype == bool)
    categorical = (is_bool or arr.dtype.kind in "iu")
    rs = Resampling.nearest if categorical else Resampling.bilinear
    # rasterio 不接受 bool 数组：转 uint8 做最近邻，再转回 bool。
    arr_in = np.asarray(arr, dtype=np.uint8) if is_bool else np.asarray(arr)
    out_dtype = np.uint8 if is_bool else arr.dtype
    out = np.full((th, tw), int(fill) if is_bool else fill, dtype=out_dtype)
    # reproject 要求非空 CRS；本函数是同坐标系下的仿射重映射（旋转/缩放兜底），
    # src/dst transform 已含绝对坐标，给相同的占位 CRS 即可按仿射对应关系映射。
    placeholder = rasterio.crs.CRS.from_epsg(3857)
    # bool/分类掩膜不做 nodata 排除（fill 值是合法类别）；有限数值波段才用
    # fill 作为 nodata，把源端无效值排除在重采样之外。
    if categorical:
        src_nodata = None
    else:
        try:
            src_nodata = float(fill) if np.isfinite(fill) else None
        except (TypeError, ValueError):
            src_nodata = None
    _reproject(
        arr_in,
        out,
        src_transform=src_transform,
        src_crs=placeholder,
        dst_transform=dst_transform,
        dst_crs=placeholder,
        resampling=rs,
        src_nodata=src_nodata,
        dst_nodata=(int(fill) if is_bool else fill),
        init_dest_nodata=True,
    )
    return out.astype(bool) if is_bool else out


def _bilinear_align(arr: np.ndarray, src_transform, dst_transform, dst_shape,
                    fill):
    """双线性重采样连续波段：目标像元中心落在 4 个源像元之间按面积加权

    对源端 NaN/nodata 采用权重 renormalization（只用有效邻点），避免无效值
    向有效区扩散；4 邻点全无效时置 fill。相比最近邻，20m→10m 升级时
    SWIR 等连续反射率不再出现 2×2 块状台阶。
    """
    th, tw = int(dst_shape[0]), int(dst_shape[1])
    xs = dst_transform.c + (np.arange(tw) + 0.5) * dst_transform.a
    ys = dst_transform.f + (np.arange(th) + 0.5) * dst_transform.e
    sx = (xs - src_transform.c) / src_transform.a - 0.5
    sy = (ys - src_transform.f) / src_transform.e - 0.5
    x0 = np.floor(sx).astype(np.int64)
    y0 = np.floor(sy).astype(np.int64)
    dx, dy = sx - x0, sy - y0
    sh, sw = arr.shape[:2]

    # 累加器必须零初始化：若用 fill（通常 NaN）起步，NaN + 0 仍是 NaN，
    # 会导致所有依赖 20m→10m 双线性重采样的波段（如 Sentinel SWIR）全无效。
    out = np.zeros((th, tw), dtype=np.float32)
    wsum = np.zeros((th, tw), np.float32)
    for oy, ox, ww in ((0, 0, (1 - dx)[None, :] * (1 - dy)[:, None]),
                       (0, 1, dx[None, :] * (1 - dy)[:, None]),
                       (1, 0, (1 - dx)[None, :] * dy[:, None]),
                       (1, 1, dx[None, :] * dy[:, None])):
        iy, ix = y0 + oy, x0 + ox
        # iy 长 th、ix 长 tw，均为 1D：分别升维成 (th,1)/(1,tw) 再广播，
        # 否则 (iy<sh)&(ix>=0) 两个不同长度的 1D 数组直接 & 会抛形状错误。
        ok = ((iy >= 0)[:, None] & (iy < sh)[:, None]
              & (ix >= 0)[None, :] & (ix < sw)[None, :])
        iy_c, ix_c = np.clip(iy, 0, sh - 1), np.clip(ix, 0, sw - 1)
        val = np.asarray(arr, np.float32)[np.ix_(iy_c, ix_c)]
        good = ok & np.isfinite(val) & (ww > 1e-12)
        np.add(out, np.where(good, val * ww, 0.0), out=out)
        np.add(wsum, np.where(good, ww, 0.0), out=wsum)
    # 边缘守卫：有效权重和过低（源边缘只剩 1 个弱邻点，<0.2）时视为
    # 不可靠插值，置 fill，避免边缘噪声被弱权重放大
    # （内部像元 wsum≈1.0，边缘一格出界≈0.5，角落≈0.25）
    okw = wsum > 0.2
    out[okw] /= wsum[okw]
    out[~okw] = fill
    return out.astype(np.float32)


def align_to_grid(arr: np.ndarray, src_transform, dst_transform, dst_shape,
                  fill=None, resampling: str = "nearest"):
    """按地理坐标把数组重采样到目标网格（避免整数倍缩放的错位）

    resampling="nearest"（默认）用于 SCL/QA 等分类掩膜；
    resampling="bilinear" 用于连续反射率波段，消除 20m→10m 的块状台阶。
    函数的位置参数与旧版一致，新增关键字有默认值，不破坏既有调用。
    """
    th, tw = int(dst_shape[0]), int(dst_shape[1])
    if arr.shape[:2] == (th, tw) and np.allclose(
            np.array(tuple(src_transform)[:6]),
            np.array(tuple(dst_transform)[:6]), atol=1e-9):
        return arr
    if fill is None:
        fill = False if arr.dtype == bool else np.nan
    rot = (abs(src_transform.b) > 1e-9 or abs(src_transform.d) > 1e-9 or
           abs(dst_transform.b) > 1e-9 or abs(dst_transform.d) > 1e-9)
    bilinear = (str(resampling).lower() == "bilinear"
                and arr.dtype.kind == "f" and arr.dtype != bool)
    if bilinear and not rot:
        out = _bilinear_align(arr, src_transform, dst_transform,
                              (th, tw), fill)
    elif rot:
        out = _repeat_align(arr, src_transform, dst_transform,
                            (th, tw), fill)
    else:
        xs = dst_transform.c + (np.arange(tw) + 0.5) * dst_transform.a
        ys = dst_transform.f + (np.arange(th) + 0.5) * dst_transform.e
        sx = (xs - src_transform.c) / src_transform.a
        sy = (ys - src_transform.f) / src_transform.e
        ix = np.floor(sx).astype(np.int64)
        iy = np.floor(sy).astype(np.int64)
        okx = (ix >= 0) & (ix < arr.shape[1])
        oky = (iy >= 0) & (iy < arr.shape[0])
        ix = np.clip(ix, 0, arr.shape[1] - 1)
        iy = np.clip(iy, 0, arr.shape[0] - 1)
        out = arr[np.ix_(iy, ix)]
        bad = ~(oky[:, None] & okx[None, :])
        if bad.any():
            out = np.array(out, copy=True)
            out[bad] = fill
    # 形状守卫：任何对齐路径都必须产出精确的目标形状。
    # 否则下游 arr[mask]=... 的广播错误难定位，这里尽早抛出明确信息。
    if out.shape[:2] != (th, tw):
        raise ValueError(
            f"网格对齐失败：{arr.shape[:2]} -> {(th, tw)}，实际 {out.shape[:2]}")
    return out


def dilate(mask: np.ndarray, r: int = 0) -> np.ndarray:
    """二值掩膜膨胀 r 个像元（去云后边缘残余云）"""
    if r <= 0:
        return mask
    out = mask.copy()
    for _ in range(int(r)):
        m = out
        n = m.copy()
        # 四邻域 + 四对角，单次膨胀得到 3x3 方形邻域
        n[1:, :] |= m[:-1, :]
        n[:-1, :] |= m[1:, :]
        n[:, 1:] |= m[:, :-1]
        n[:, :-1] |= m[:, 1:]
        n[1:, 1:] |= m[:-1, :-1]
        n[:-1, :-1] |= m[1:, 1:]
        n[1:, :-1] |= m[:-1, 1:]
        n[:-1, 1:] |= m[1:, :-1]
        out = n
    return out


def build_cloud_mask(source: str, raw: np.ndarray, strategy: str = "cloud") -> np.ndarray:
    """由 SCL / QA_PIXEL 原始值生成布尔掩膜（True=需剔除）

    Landsat 常规模式只剔除云/卷云/膨胀云；云影在严格模式下才剔除。
    低太阳角场景的云影多为地形阴影误判，逐像元置信度全部为 3，
    按置信度分级与一刀切等效，故直接按策略分级（见 QA_CLOUD_BITS 注释）。
    """
    if source == "landsat":
        qa = np.nan_to_num(raw, nan=0.0).astype(np.int64)
        bits = QA_CLOUD_BITS + (QA_STRICT_BITS if strategy == "strict" else ())
        bad = ~np.isfinite(raw)   # 非有限 QA 视为填充/无效，不当成干净像元
        for b in bits:
            bad |= ((qa >> b) & 1) == 1
        return bad
    cls = np.nan_to_num(raw, nan=0.0).astype(np.int32)
    bad = np.isin(cls, SCL_NODATA) | np.isin(cls, SCL_CLOUD)
    if strategy == "strict":
        bad |= np.isin(cls, SCL_STRICT)
    return bad


# ---------------- 定标 ----------------
def s2_boa_offset(scene: dict) -> float:
    """S2 L2A BOA 反射率偏移：基线 ≥04.00（2022-01-25 起）DN 需减 1000。

    L1C 是 TOA 产品，不存在该 BOA 偏移，必须返回 0：
    否则基线 ≥04.00 的 L1C（如 N0509）会被错减 1000，导致红光/暗像元
    DN<1000 在偏移后为负，被 reflectance_invalid 大面积判为无效，指数失真。
    产品名是判断级别的唯一可靠来源（name 即 scene_id）。
    """
    name = (scene.get("scene_id") or "").upper()
    # L1C（TOA）：无 BOA 偏移。产品名含 MSIL1C 即判定。
    if "_MSIL1C_" in name:
        return 0.0
    m = re.search(r"_N(\d{4})_", name)
    if m:
        return -1000.0 if int(m.group(1)) >= 400 else 0.0
    date = scene.get("date") or ""
    return -1000.0 if date >= "2022-01-25" else 0.0


def reflectance_invalid(out: np.ndarray, dn=None, shifted=None) -> np.ndarray:
    """定标后无效的反射率像元：非有限 / 负反射率 / 超物理范围 / 产品填充。

    dn<=0 是产品填充值；shifted 是 S2 偏移后的 DN（baseline≥04.00 时
    DN<1000 在偏移后为负，必须判为无效）。判断一律在偏移**之后**做，
    preprocess.calibrate 复用本函数，保证两处判定完全一致。
    注：反射率恰为 0 是暗目标的合法物理下界，予以保留（与现有定标校验一致）。
    """
    out = np.asarray(out)
    bad = (~np.isfinite(out) | (out < 0.0) | (out < REFL_MIN)
           | (out > REFL_MAX))
    if dn is not None:
        bad |= np.asarray(dn) <= 0
    if shifted is not None:
        bad |= np.asarray(shifted) < 0
    return bad


def scale_reflectance(arr: np.ndarray, source: str, offset: float = 0.0) -> np.ndarray:
    """定标到地表反射率（0-1 量级），在偏移之后剔除无效值"""
    a = arr.astype(np.float32)
    shifted = None
    if source == "sentinel":
        # S2 L2A：reflectance = (DN + BOA_ADD_OFFSET) / 10000
        shifted = a + np.float32(offset)
        out = shifted / 10000.0
    elif source == "landsat":
        # Landsat C2 L2 SR：refl = DN * 2.75e-5 - 0.2
        out = a * 0.0000275 - 0.2
    else:
        out = a
    invalid = reflectance_invalid(out, dn=a, shifted=shifted)
    out = out.astype(np.float32, copy=True)
    out[invalid] = np.nan
    return out


def scale_st(arr: np.ndarray) -> np.ndarray:
    """Landsat C2 L2 ST：开尔文 = DN * 0.00341802 + 149.0"""
    out = arr.astype(np.float32) * 0.00341802 + 149.0
    out[(arr <= 0) | (out < 180) | (out > 400)] = np.nan
    return out


# ---------------- 指数基础运算 ----------------
def _safe_div(num: np.ndarray, den: np.ndarray, invalid_den=None) -> np.ndarray:
    with np.errstate(invalid="ignore", divide="ignore"):
        out = num / den
    # 分母非有限即使商碰巧有限（如 1/inf=0）也必须判无效
    bad = ~np.isfinite(out) | ~np.isfinite(den)
    if invalid_den is not None:
        bad |= invalid_den
    out[bad] = np.nan
    return out.astype(np.float32)


def normalized_diff(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """归一化差值 (a - b) / (a + b)"""
    den = a + b
    return _safe_div(a - b, den, np.abs(den) < 1e-6)


def ndvi_arr(red: np.ndarray, nir: np.ndarray) -> np.ndarray:
    return np.clip(normalized_diff(nir, red), -1, 1).astype(np.float32)


def normalize01(arr: np.ndarray, lo_pct: float = 0.5, hi_pct: float = 99.5,
                return_range: bool = False):
    """按分位端点拉伸到 [0,1]；return_range=True 时返回 (arr, lo, hi)

    lo/hi 是动态分位端点：跨期对比 RSEI 等结果时需要它还原物理量纲，
    调用方（rsei）会把范围写进结果元信息。
    """
    valid = np.isfinite(arr)
    if not valid.any():
        out = np.full(arr.shape, np.nan, np.float32)
        return (out, 0.0, 1.0) if return_range else out
    lo = np.percentile(arr[valid], lo_pct)
    hi = np.percentile(arr[valid], hi_pct)
    if hi - lo < 1e-9:
        out = np.zeros(arr.shape, np.float32)
        out[~valid] = np.nan      # 常量影像也要保持无效像元为 NaN
        return (out, float(lo), float(lo)) if return_range else out
    out = np.clip((arr - lo) / (hi - lo), 0, 1).astype(np.float32)
    out[~valid] = np.nan
    return (out, float(lo), float(hi)) if return_range else out


# ---------------- 统计 / 分级 / 直方图 ----------------
def pixel_area_km2(profile: dict) -> float:
    """单像元面积（km²）：投影坐标用仿射行列式，地理坐标按中心纬度换算"""
    tr = profile.get("transform")
    if tr is None:
        return 0.0
    det = abs(float(tr.a) * float(tr.e) - float(tr.b) * float(tr.d))
    crs = profile.get("crs")
    is_geo = False
    if crs is not None:
        try:
            is_geo = bool(crs.is_geographic)
        except Exception:
            is_geo = False
    if is_geo:
        lat = float(tr.f) + float(tr.e) * float(profile.get("height", 1)) / 2.0
        return det * 110.574 * 111.320 * math.cos(math.radians(lat))
    return det / 1e6


def stats(arr: np.ndarray, total: int | None = None) -> dict:
    """统计量。total 给定时用它作为分母（如边界内像元数），
    这样裁剪后 valid_pct 仍表示「边界内有效比例」而不是整幅影像比例。"""
    valid = np.isfinite(arr)
    n_valid = int(valid.sum())
    denom = int(total) if total else int(valid.size)
    denom = max(denom, n_valid, 1)
    if not n_valid:
        return {"valid_pct": 0.0}
    v = arr[valid]
    return {
        "min": round(float(v.min()), 4), "max": round(float(v.max()), 4),
        "mean": round(float(v.mean()), 4), "std": round(float(v.std()), 4),
        "p2": round(float(np.percentile(v, 2)), 4),
        "p50": round(float(np.percentile(v, 50)), 4),
        "p98": round(float(np.percentile(v, 98)), 4),
        "valid_pct": round(n_valid / denom * 100, 1),
        "valid_px": n_valid,
    }


def histogram(arr: np.ndarray, bins: int = 24, vmin=None, vmax=None) -> dict:
    valid = np.isfinite(arr)
    if not valid.any():
        return {"edges": [], "counts": []}
    v = arr[valid]
    if vmin is None:
        vmin = float(np.percentile(v, 0.5))
    if vmax is None:
        vmax = float(np.percentile(v, 99.5))
    if vmax - vmin < 1e-9:
        vmax = vmin + 1e-6
    counts, edges = np.histogram(v, bins=bins, range=(vmin, vmax))
    return {"edges": [round(float(e), 4) for e in edges],
            "counts": [int(c) for c in counts]}


def classify(arr: np.ndarray, breaks: list, labels: list,
             total: int | None = None) -> tuple:
    """按阈值分级，返回 (分级数组 int16(-1=无效), 各级统计)

    total 给定时以其为占比分母（边界裁剪后按边界内像元计）
    """
    valid = np.isfinite(arr)
    cls = np.full(arr.shape, -1, np.int16)
    if not valid.any():
        return cls, [{"label": l, "count": 0, "pct": 0.0} for l in labels]
    # 左闭右开：第 i 类 = [breaks[i-1], breaks[i])，首类 (-inf, breaks[0])。
    # 与预览分级图及 .lyrx/.qml 符号化保持一致（边界值归入较高一级）。
    idx = np.digitize(arr[valid], breaks, right=False).astype(np.int16)
    cls[valid] = idx
    counts = np.bincount(idx, minlength=len(labels))
    n = int(counts.sum())
    denom = max(int(total), n, 1) if total else max(n, 1)
    items = [{"label": lab, "count": int(c),
              "pct": round(c / denom * 100, 1)}
             for lab, c in zip(labels, counts)]
    return cls, items


def class_preview(cls: np.ndarray, colors: list) -> np.ndarray:
    """分级结果转 RGB（无效像元浅灰）"""
    rgb = np.full((*cls.shape, 3), 205, np.uint8)
    for i, c in enumerate(colors):
        rgb[cls == i] = c
    return rgb


# ---------------- 配色 ----------------
# 色带唯一数据源在 registry.RAMP_DEFS；此处派生连续色带，保持旧符号名兼容。
# 历史上此处与 registry.CLASS_COLORS 双源，RSEI 的 eco 在 RAMPS 缺失而静默
# 回退 veg；统一后 eco 显式存在。
from . import registry as _registry  # noqa: E402  （此处导入避免与下方函数循环）

RAMP_VEG = _registry.RAMP_DEFS["veg"]["continuous"]
RAMP_TEMP = _registry.RAMP_DEFS["temp"]["continuous"]
RAMP_WATER = _registry.RAMP_DEFS["water"]["continuous"]
RAMP_DRY = _registry.RAMP_DEFS["dry"]["continuous"]
DIVERGE_RAMP = _registry.RAMP_DEFS["diverge"]["continuous"]
# 兼容旧引用
RAMP = RAMP_VEG

RAMPS = {k: v["continuous"] for k, v in _registry.RAMP_DEFS.items()}


def colorize(gray: np.ndarray, vmin=None, vmax=None, ramp=None,
             symmetric: bool = False) -> np.ndarray:
    valid = np.isfinite(gray)
    colors = ramp or RAMP_VEG
    if symmetric:
        m = float(np.nanpercentile(np.abs(gray[valid]), 98)) if valid.any() else 1.0
        m = m if m > 1e-9 else 1.0
        vmin, vmax = -m, m
    if vmin is None:
        vmin = float(np.nanpercentile(gray[valid], 2)) if valid.any() else 0.0
    if vmax is None:
        vmax = float(np.nanpercentile(gray[valid], 98)) if valid.any() else 1.0
    if vmax - vmin < 1e-9:
        vmax = vmin + 1
    t = np.clip((gray - vmin) / (vmax - vmin), 0, 1)
    t[~valid] = 0
    n = len(colors) - 1
    idx = t * n
    i0 = np.floor(idx).astype(int)
    frac = idx - i0
    rgb = np.zeros((*gray.shape, 3), np.uint8)
    for c in range(3):
        ramp_c = np.array([r[c] for r in colors], np.float32)
        vals = ramp_c[i0] * (1 - frac) + ramp_c[np.minimum(i0 + 1, n)] * frac
        rgb[..., c] = vals.astype(np.uint8)
    rgb[~valid] = (205, 205, 205)
    return rgb


def downsample_rgb(rgb: np.ndarray, max_px: int = 1024) -> np.ndarray:
    h, w = rgb.shape[:2]
    if max(h, w) <= max_px:
        return rgb
    step = int(np.ceil(max(h, w) / max_px))
    return rgb[::step, ::step]


# ---------------- 输出 ----------------
def save_geotiff(arr: np.ndarray, profile: dict, path: str) -> None:
    """按精简 profile 写出 Float32 GeoTIFF（避免源 JP2 的创建参数干扰 GTiff）

    tiled + predictor=3（浮点差分预测）+ deflate：大影像体积降 30-60%，
    Windows 本机写盘明显加快。
    """
    prof = dict(driver="GTiff", width=int(profile["width"]),
                height=int(profile["height"]), count=1, dtype="float32",
                crs=profile.get("crs"), transform=profile["transform"],
                nodata=float("nan"), compress="deflate",
                tiled=True, blockxsize=512, blockysize=512, predictor=3)
    with rasterio.open(path, "w", **prof) as dst:
        dst.write(arr.astype(np.float32), 1)


def save_png(rgb: np.ndarray, path: str) -> None:
    h, w = rgb.shape[:2]
    # rasterio 写 PNG 必然发 NotGeoreferencedWarning（PNG 无地理参考，本就如此）。
    # 这里显式抑制，否则每次出图都会在调用方（含测试）堆一条无意义告警。
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=NotGeoreferencedWarning)
        with rasterio.open(path, "w", driver="PNG", height=h, width=w, count=3,
                           dtype="uint8") as dst:
            for c in range(3):
                dst.write(rgb[..., c], c + 1)


def result_url(scene_id: str, index_name: str, kind: str) -> str:
    return (f"/api/result-image/{quote(str(scene_id), safe='')}/"
            f"{quote(str(index_name), safe='')}/{kind}")


def result_file_url(scene_id: str, index_name: str, fname: str) -> str:
    return (f"/api/result-file/{quote(str(scene_id), safe='')}/"
            f"{quote(str(index_name), safe='')}/{quote(str(fname), safe='')}")


def recolored_preview_fs(scene, index_name: str, ramp_name: str) -> str:
    """按色带重着色的预览 PNG 落盘路径（与原 _preview.png 分离，不覆盖）"""
    out_dir = os.path.join(results_base(scene), index_name)
    safe_ramp = re.sub(r"[^A-Za-z0-9_-]", "_", str(ramp_name))[:32]
    return os.path.join(out_dir, f"{index_name}_preview_{safe_ramp}.png")


def recolor_preview(scene, index_name: str, ramp_name: str) -> dict:
    """基于已存指数 TIF + stats.json 的 vmin/vmax，用指定色带重新着色预览。

    不重算指数、不改写原 _preview.png / stats.json / 分级图 / 符号化文件。
    返回 {path, vmin, vmax, ramp}；色带名未知时回退 veg。
    """
    ramp_name = ramp_name if ramp_name in RAMPS else "veg"
    out_dir = os.path.join(results_base(scene), index_name)
    tif = os.path.join(out_dir, f"{index_name}.tif")
    if not os.path.exists(tif):
        raise FileNotFoundError(f"未找到指数结果：{index_name}.tif")
    with rasterio.open(tif) as src:
        arr = src.read(1).astype(np.float32)
    vmin = vmax = None
    stats_path = os.path.join(out_dir, "stats.json")
    if os.path.exists(stats_path):
        try:
            with open(stats_path, encoding="utf-8") as f:
                legend = (json.load(f) or {}).get("legend") or {}
            vmin, vmax = legend.get("vmin"), legend.get("vmax")
        except Exception:
            vmin = vmax = None
    colors = RAMPS[ramp_name]
    rgb = colorize(arr, vmin, vmax, ramp=colors)
    out = recolored_preview_fs(scene, index_name, ramp_name)
    save_png(downsample_rgb(rgb), out)
    return {"path": out, "vmin": vmin, "vmax": vmax, "ramp": ramp_name}


# ---------------- ArcGIS / QGIS 符号化输出 ----------------
INVALID_RGB = (205, 205, 205)     # 与预览图一致的无效像元灰

QML_HEADER = """<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>
<qgis version="3.28" styleHasColorPickerTime="0">
  <pipe-policy enabled="1" />
"""


def _qml_hex(c: tuple) -> str:
    return "#%02X%02X%02X" % tuple(int(v) for v in c)


def _lyrx_rgb(c: tuple) -> dict:
    return {"type": "CIMRGBColor", "r": int(c[0]), "g": int(c[1]),
            "b": int(c[2]), "alphaValue": 100}


def _lyrx_break(index: str, lo: float, hi: float, label: str,
                color: tuple) -> dict:
    return {
        "type": "CIMRasterClassBreak",
        "lowerBound": float(lo),
        "upperBound": float(hi),
        "label": str(label),
        "classBreakType": "CIMBreakClass",
        "symbol": {
            "type": "CIMPolygonSymbol",
            "symbolLayers": [{
                "type": "CIMSolidFill",
                "enable": True,
                "color": _lyrx_rgb(color),
            }],
        },
    }


# 栅格数据 float32 的极值（真实 .lyrx 用它表示首/末类的开区间边界）
_FLOAT32_MAX = 3.4028234663852886e+38


def _lyrx_classify(index: str, tif_name: str, breaks: list, colors: list,
                   labels: list, invalid: tuple) -> dict:
    """构建 .lyrx（ArcGIS Pro CIM 规范）：栅格图层 + 分类着色器

    关键结构（缺一即无法加载）：
      - 根节点 "type": "CIMLayerDocument"
      - 图层定义 "type": "CIMRasterLayer"
      - 栅格符号系统挂 "colorizer"（CIMRasterClassifyColorizer），非 renderer
    """
    brk = []
    for i, (lab, col) in enumerate(zip(labels, colors)):
        # CIMBreakClass 的 lowerBound 含、upperBound 不含 → 左闭右开
        # 第 i 类 = [breaks[i-1], breaks[i])，首类 (-inf, breaks[0])，末类到 +inf；
        # 与 classify()/预览图的「边界值归入较高一级」一致。
        lo = breaks[i - 1] if i > 0 else -_FLOAT32_MAX
        hi = breaks[i] if i < len(breaks) else _FLOAT32_MAX
        brk.append(_lyrx_break(index, lo, hi, lab, col))
    return {
        "type": "CIMLayerDocument",
        "layerDefinitions": [{
            "id": "{" + str(uuid.uuid4()).upper() + "}",
            "type": "CIMRasterLayer",
            "name": index,
            "layerType": "ArcGISSRasterLayer",
            "dataConnection": {
                "type": "CIMStandardDataConnection",
                "workspaceConnectionString": "",
                "dataset": tif_name,
                "datasetType": "esriDTRasterDataset",
                "workspaceType": "CIMWorkspaceTypeFileSystem",
            },
            "visibility": True,
            "displayCacheType": "Permanent",
            "maxScale": 0,
            "minScale": 0,
            "blendMode": "Normal",
            "colorizer": {
                "type": "CIMRasterClassifyColorizer",
                "classificationField": "",
                "classificationMethod": "CIMClassificationMethodManual",
                "breakCount": len(brk),
                "colorRamp": {
                    "type": "CIMLinearContinuousColorRamp",
                    "colorSpace": {"type": "CIMsRGBColorSpace"},
                    "fromColor": _lyrx_rgb(colors[0]),
                    "toColor": _lyrx_rgb(colors[-1]),
                },
                "breaks": brk,
                "noDataColor": _lyrx_rgb(invalid),
                "resampling": "CIMResamplingNearestNeighbor",
            },
        }],
        "version": "3.0.0",
        "build": 33358,
    }


def _qml_doc(breaks: list, items: list, vmin: float, vmax: float) -> str:
    """QGIS 单波段伪彩色（DISCRETE）文档。items = [(上界, 颜色, 标签)]"""
    body = "\n".join(
        f'      <item alpha="255" value="{up:.6g}" color="{_qml_hex(c)}" '
        f'label="{lab}" />'
        for up, c, lab in items)
    return (QML_HEADER
            + f'<rasterrenderer opacity="1" type="singlebandpseudocolor" '
            f'band="1" classificationMin="{vmin:.6g}" '
            f'classificationMax="{vmax:.6g}">\n'
            + '  <colorrampshader classificationMode="1" clip="0" '
            + 'colorRampType="DISCRETE">\n' + body + "\n"
            + '  </colorrampshader>\n</rasterrenderer>\n'
            + '<rasterresampler maxOversampling="0" />\n</qgis>\n')


def _qml_ramp(index: str, vmin: float, vmax: float, ramp_colors: list) -> str:
    """QGIS 渐变分级（连续指数按 ramp 采样 10 级，逼近预览渐变）"""
    n = min(10, len(ramp_colors) * 2)
    items = []
    for i in range(n):
        t = (i + 1) / n
        pos = t * (len(ramp_colors) - 1)
        j = int(pos)
        frac = pos - j
        j2 = min(j + 1, len(ramp_colors) - 1)
        c = tuple(int(ramp_colors[j][k] * (1 - frac) + ramp_colors[j2][k] * frac)
                  for k in range(3))
        lo = vmin + (vmax - vmin) * i / n
        items.append((vmin + (vmax - vmin) * t, c,
                      f"{lo:.3g} - {vmin + (vmax - vmin) * t:.3g}"))
    return _qml_doc(vmin, items, vmin, vmax)


def _qml_class(breaks: list, labels: list, colors: list,
               vmin: float, vmax: float) -> str:
    """QGIS 分级（离散类，与预览分级图完全一致）

    QGIS 的 item.value 是「含上界」，因此写下一个断点的前驱浮点值，
    把边界值归入较高一级 → [break[i-1], break[i])，与 classify 左闭右开一致。
    """
    items = []
    huge = max(max(breaks or [vmax]), vmax) * 1e6 + 1
    for i, (lab, col) in enumerate(zip(labels, colors)):
        up = (float(np.nextafter(breaks[i], -np.inf))
              if i < len(breaks) else huge)
        items.append((up, col, lab))
    return _qml_doc(min(vmin, breaks[0] if breaks else vmin), items,
                    vmin, max(breaks[-1] if breaks else vmax, vmax))


def _save_class_tif(cls_arr: np.ndarray, profile: dict, path: str,
                    colors: list) -> None:
    """写出带内嵌 colormap 的分级 TIF（uint8）——ArcGIS/QGIS 打开即所见即所得

    注意：GTiff 驱动对 Int16 波段不支持内嵌调色板（写完读回即 NULL），
    必须用 uint8（0..n-1 类值，255=NoData）
    """
    prof = dict(driver="GTiff", width=int(profile["width"]),
                height=int(profile["height"]), count=1, dtype="uint8",
                crs=profile.get("crs"), transform=profile["transform"],
                nodata=255, compress="deflate", tiled=False)
    a8 = np.where(cls_arr < 0, 255, cls_arr).astype(np.uint8)
    with rasterio.open(path, "w", **prof) as dst:
        dst.write(a8, 1)
        cmap = {i: (int(c[0]), int(c[1]), int(c[2]), 255)
                for i, c in enumerate(colors)}
        cmap[255] = (INVALID_RGB[0], INVALID_RGB[1], INVALID_RGB[2], 255)
        dst.write_colormap(1, cmap)


def _save_esri_clr(path: str, colors: list, labels: list) -> None:
    """ESRI .clr 色彩映射表（ArcMap：唯一值 → 导入调色板）"""
    with open(path, "w", encoding="utf-8") as f:
        for i, (c, lab) in enumerate(zip(colors, labels)):
            f.write(f"{i} {int(c[0])} {int(c[1])} {int(c[2])} \"{lab}\"\n")


def _synth_class(ramp: list, vmin, vmax) -> tuple:
    """连续指数的 10 级合成分类：等分 [vmin, vmax]，色带采样配色

    返回 (breaks, labels, colors)，与预览渐变一致
    """
    n = min(10, len(ramp) * 2)
    b0 = float(vmin if vmin is not None else 0.0)
    b1 = float(vmax if vmax is not None else 1.0)
    if not (np.isfinite(b0) and np.isfinite(b1)):
        b0, b1 = 0.0, 1.0
    if b1 <= b0:                      # 常量影像：避免所有断点重合导致除零
        b1 = b0 + 1.0
    breaks = [b0 + (b1 - b0) * (i + 1) / n for i in range(n - 1)]
    labels = [f"{lo:.3g} - {hi:.3g}" for lo, hi in
              zip([b0] + breaks[:-1], breaks)]
    colors = []
    for i in range(n):
        t = (i + 0.5) / n
        pos = t * (len(ramp) - 1)
        j = int(pos)
        frac = pos - j
        j2 = min(j + 1, len(ramp) - 1)
        colors.append(tuple(int(ramp[j][k] * (1 - frac) + ramp[j2][k] * frac)
                            for k in range(3)))
    return breaks, labels, colors


def write_symbology_files(out_dir: str, index: str, profile: dict,
                          vmin=None, vmax=None, ramp_colors: list | None = None,
                          class_arr: np.ndarray | None = None,
                          breaks: list | None = None,
                          labels: list | None = None,
                          colors: list | None = None) -> dict:
    """为指数结果生成 ArcGIS / QGIS 符号化文件，返回文件清单

    - symbology.json      断点/颜色/标签（机器可读，供 make_lyr.py 使用）
    - <INDEX>_class.tif   分级指数：int16 内嵌 colormap（打开即配色）
    - <INDEX>.clr         ESRI 调色板（分级指数）
    - <INDEX>_class.qml   QGIS 分级渲染
    - <INDEX>_class.lyrx  ArcGIS Pro 分级渲染（JSON，逐类显式颜色）
    连续指数（无分级方案）用 10 级等分逼近预览渐变。
    """
    ramp = ramp_colors or RAMP_VEG
    if breaks is None and labels is None:
        breaks, labels, colors = _synth_class(ramp, vmin, vmax)
    sym = {
        "index": index,
        "type": "class",
        "breaks": [float(b) for b in breaks],
        "labels": list(labels),
        "colors": [[int(c) for c in col] for col in colors],
        "vmin": (float(vmin) if vmin is not None else None),
        "vmax": (float(vmax) if vmax is not None else None),
        "invalid_color": list(INVALID_RGB),
        "nodata_value": 255,
        "note": ("断点与颜色和系统预览一致；"
                 "ArcMap 用 tools/make_lyr.py（arcpy 环境）生成 .lyr，"
                 "或直接添加 _class.tif（已内嵌配色）；"
                 "QGIS 加载 _class.qml；ArcGIS Pro 加载 _class.lyrx"),
    }
    sym_path = os.path.join(out_dir, f"{index}_symbology.json")
    with open(sym_path, "w", encoding="utf-8") as f:
        json.dump(sym, f, ensure_ascii=False, indent=2)

    out = {"symbology_json": sym_path}
    if class_arr is not None and profile.get("width"):
        ctif = os.path.join(out_dir, f"{index}_class.tif")
        try:
            _save_class_tif(class_arr, profile, ctif, colors)
            out["class_tif"] = ctif
        except Exception:
            ctif = None
        clr = os.path.join(out_dir, f"{index}.clr")
        try:
            _save_esri_clr(clr, colors, labels)
            out["clr"] = clr
        except Exception:
            clr = None
    qml = os.path.join(out_dir, f"{index}_class.qml")
    try:
        _vmin = float(vmin) if vmin is not None else 0.0
        _vmax = float(vmax) if vmax is not None else 1.0
        with open(qml, "w", encoding="utf-8") as f:
            if breaks is not None:
                f.write(_qml_class(breaks, labels, colors, _vmin, _vmax))
            else:
                f.write(_qml_ramp(index, _vmin, _vmax, ramp))
        out["qml"] = qml
    except Exception:
        pass
    lyrx = os.path.join(out_dir, f"{index}_class.lyrx")
    try:
        ref_tif = (f"{index}_class.tif" if class_arr is not None
                   else f"{index}.tif")
        with open(lyrx, "w", encoding="utf-8") as f:
            json.dump(_lyrx_classify(index, ref_tif, breaks, colors, labels,
                                     INVALID_RGB), f, ensure_ascii=False, indent=2)
        out["lyrx"] = lyrx
    except Exception:
        pass
    return out


def results_base(scene) -> str:
    """场景结果目录：用展示名（与下载目录/产品名一致），兼容旧的场景号目录

    scene 可传场景记录（dict）或场景号（str）。历史结果若仍在旧目录下则沿用，
    避免升级后读不到此前的结果。
    """
    root = get_results_root()
    if isinstance(scene, dict):
        sid = str(scene.get("scene_id") or "")
        label = str(scene.get("name") or "").strip()
    else:
        sid, label = str(scene or ""), ""
    legacy = os.path.join(root, sid)
    if label and label != sid:
        named = os.path.join(root, label)
        if os.path.isdir(legacy) and not os.path.isdir(named):
            return legacy
        return named
    return legacy


def save_result(scene: dict, index_name: str, arr: np.ndarray, profile: dict,
                extra: dict | None = None, ramp=None, symmetric: bool = False,
                vmin=None, vmax=None, ramp_name: str = "veg",
                class_arr=None, class_stats=None, class_colors: list | None = None,
                class_breaks=None, class_labels=None,
                hist_bins: int = 24, total_px: int | None = None,
                discrete_preview: bool = False) -> dict:
    """写出 GeoTIFF + 着色预览（+ 可选分级预览）与统计 JSON

    输出根目录取自设置（可在界面切换），结构：<根>/<场景>/<指数>/…
    total_px 为统计分母（边界裁剪时=边界内像元数）
    """
    out_dir = os.path.join(results_base(scene), index_name)
    os.makedirs(out_dir, exist_ok=True)
    tif = os.path.join(out_dir, f"{index_name}.tif")
    png = os.path.join(out_dir, f"{index_name}_preview.png")
    save_geotiff(arr, profile, tif)

    colors = ramp or RAMPS.get(ramp_name, RAMP_VEG)
    # 离散分级指数（如 NDVI 6 段）：主预览直接用分级纯色，与图例色块一一对应；
    # 其余指数保持连续渐变预览不变。
    if discrete_preview and class_arr is not None and class_colors:
        rgb = class_preview(class_arr, class_colors)
    else:
        rgb = colorize(arr, vmin, vmax, ramp=colors, symmetric=symmetric)
    save_png(downsample_rgb(rgb), png)

    px_km2 = pixel_area_km2(profile)
    s = stats(arr, total_px)
    if px_km2 > 0 and s.get("valid_pct") is not None:
        s["area_km2"] = round(float(np.isfinite(arr).sum()) * px_km2, 3)
    info = {"scene_id": scene["scene_id"], "index": index_name,
            "scene_date": scene.get("date") or "",
            "tif": tif, "out_dir": out_dir, "preview_fs": png,
            "preview": result_url(scene["scene_id"], index_name, "preview"),
            "stats": s, "pixel_area_km2": round(px_km2, 8),
            "legend": {"vmin": vmin, "vmax": vmax, "ramp": ramp_name},
            "hist": histogram(arr, hist_bins, vmin, vmax)}

    if class_arr is None and class_colors is None:
        # 连续指数（NDVI/NDWI 等）无预定义分级：合成 10 级分类，
        # 统一产出 _class.tif（内嵌配色，ArcMap 打开即配色）与 .clr
        if vmin is None or vmax is None:
            finite = np.isfinite(arr)
            vmin = float(np.nanpercentile(arr[finite], 2)) if finite.any() else 0.0
            vmax = float(np.nanpercentile(arr[finite], 98)) if finite.any() else 1.0
        class_breaks, class_labels, class_colors = _synth_class(colors, vmin, vmax)
        class_arr, class_stats = classify(arr, class_breaks, class_labels,
                                          total_px)

    if class_arr is not None and class_colors:
        save_png(downsample_rgb(class_preview(class_arr, class_colors), 1024),
                 os.path.join(out_dir, f"{index_name}_class.png"))
        info["class_preview"] = result_url(scene["scene_id"], index_name, "class")
        cls = [dict(c) for c in (class_stats or [])]
        if px_km2 > 0:
            for c in cls:
                c["area_km2"] = round(int(c.get("count", 0)) * px_km2, 3)
        info["classes"] = cls
        info["class_colors"] = ["#%02X%02X%02X" % tuple(c) for c in class_colors]

    # ---- ArcGIS / QGIS 符号化文件（分级指数用精确断点，连续指数 10 级逼近渐变）----
    try:
        sym_files = write_symbology_files(
            out_dir, index_name, profile, vmin=vmin, vmax=vmax,
            ramp_colors=colors,
            class_arr=(class_arr if (class_arr is not None and class_colors)
                       else None),
            breaks=(list(class_breaks) if class_breaks is not None else None),
            labels=(list(class_labels) if class_labels is not None else None),
            colors=class_colors if class_colors else None)
        for k, p in sym_files.items():
            info["sym_" + k] = p
        info["symbology"] = {
            "lyrx": result_file_url(scene["scene_id"], index_name,
                                    f"{index_name}_class.lyrx"),
            "qml": result_file_url(scene["scene_id"], index_name,
                                   f"{index_name}_class.qml"),
            "clr": (result_file_url(scene["scene_id"], index_name,
                                    f"{index_name}.clr")
                    if sym_files.get("clr") else None),
            "class_tif": (result_file_url(scene["scene_id"], index_name,
                                          f"{index_name}_class.tif")
                          if sym_files.get("class_tif") else None),
            "json": result_file_url(scene["scene_id"], index_name,
                                    f"{index_name}_symbology.json"),
        }
    except Exception as e:
        info["symbology_error"] = f"{type(e).__name__}: {e}"

    if extra:
        info.update(extra)
    with open(os.path.join(out_dir, "stats.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2)
    return info
