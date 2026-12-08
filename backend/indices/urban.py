"""城市/热环境指数：NDBI 不透水面、IBI 建筑用地、UTFVI 城市热岛强度

补的是矿区复垦区常被问到的一类问题：植被恢复了，但地表温度与硬化面积
是否同步改善。三者都与已有 NDBI/NDVI/LST 共用同一批波段，不需要新数据源。

参考：
- NDBI  Zha et al. 2003
- IBI   Xu H. 2008（比值式，非归一化差；归一化差会压低建筑/裸土对比度）
- UTFVI Guha et al. 2020（按景均温归一，无量纲）
"""
import numpy as np

from .common import emit
from .utils import _safe_div, normalized_diff


def run_ndbi(ctx, save: bool = True) -> dict:
    """NDBI = (SWIR1 - NIR) / (SWIR1 + NIR)：值越高硬化/建成区越强"""
    nir, swir1 = ctx.refl("nir"), ctx.refl("swir1")
    arr = np.clip(normalized_diff(swir1, nir), -1, 1).astype(np.float32)
    return emit(ctx, "NDBI", arr, save=save,
                extra={"note": "值越大不透水面/建成区越强；-1~1，0 附近为过渡带"})


def run_ibi(ctx, save: bool = True) -> dict:
    """IBI 建筑用地指数（Xu 2008 原始比值式）

    IBI = [2·SWIR1/(SWIR1+NIR)] / [NIR/(NIR+RED) + GREEN/(GREEN+SWIR1)]

    分母两项分别刻画植被与土壤-水体过渡，相除后建筑用地被突出。
    比值式无固定上界，实务中建筑密集区可到 1.5 以上，故按 [0, 2] 截断；
    截断比例会写进结果，便于判断是否需要调整取值范围。
    """
    g, r = ctx.refl("green"), ctx.refl("red")
    n, s1 = ctx.refl("nir"), ctx.refl("swir1")
    with np.errstate(invalid="ignore", divide="ignore"):
        a1 = 2 * s1 / (s1 + n)
        a2 = n / (n + r)
        a3 = g / (g + s1)
    ibi = _safe_div(a1, a2 + a3, (a2 + a3) < 1e-6)
    ibi = ibi.astype(np.float32)
    ibi[~np.isfinite(ibi)] = np.nan

    v = ibi[np.isfinite(ibi)]
    clipped = float((v > 2.0).mean() * 100) if v.size else 0.0
    out = np.clip(ibi, 0.0, 2.0)
    out[~np.isfinite(ibi)] = np.nan
    extra = {"note": "值越大建筑用地越集中；0 附近为植被/水体"}
    if clipped > 0.5:
        extra["warning"] = (f"{clipped:.1f}% 的像元超过 2.0 被截断，"
                            "该区域建筑极密集，建议结合 NDBI 判读")
    return emit(ctx, "IBI", out, save=save, extra=extra)


def run_utfvi(ctx, save: bool = True) -> dict:
    """UTFVI = (LST - LST_mean) / LST：城市热岛强度（无量纲）

    LST 用开尔文。按本景有效像元均温归一，因此**不同景的 UTFVI 不能直接比大小**
    （各自的 LST_mean 不同）——跨期对比应改用 LST 距平或固定基准均温。
    """
    lst = ctx.st()
    if not np.isfinite(lst).any():
        raise ctx.st_nodata_error()
    v = lst[np.isfinite(lst)]
    mean_k = float(v.mean())
    if mean_k <= 0:
        raise RuntimeError(f"地表温度均值异常（{mean_k:.2f} K），无法计算 UTFVI")
    arr = ((lst - mean_k) / lst).astype(np.float32)
    extra = {
        "lst_mean_k": round(mean_k, 2),
        "note": "值越大热岛效应越强；经验分级：<0 优 / 0–0.005 良 / "
                "0.005–0.01 中 / 0.01–0.015 较差 / 0.015–0.02 差 / >0.02 极差",
        "cross_scene_caveat": "按本景均温归一，跨景数值不可直接比较",
    }
    return emit(ctx, "UTFVI", arr, save=save, extra=extra)
