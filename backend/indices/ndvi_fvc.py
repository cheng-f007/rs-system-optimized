"""植被类指数：NDVI / FVC / SAVI / EVI"""
import numpy as np

from .common import emit
from .utils import ndvi_arr, normalized_diff


def run_ndvi(ctx, save: bool = True) -> dict:
    # 严格约束在物理定义域 [-1, 1]：ndvi_arr 内部已 clip，这里再显式兜底，
    # 保证任何上游数值异常都不会让 NDVI 越过 [-1, 1]（配色/分级按固定域映射）。
    arr = np.clip(ndvi_arr(ctx.refl("red"), ctx.refl("nir")), -1.0, 1.0).astype(np.float32)
    return emit(ctx, "NDVI", arr, save=save)


def fvc_array(ndvi: np.ndarray, p: dict) -> tuple:
    """像元二分法：端元自动取分位并做物理约束，支持手动指定"""
    valid = np.isfinite(ndvi)
    if not valid.any():
        raise RuntimeError("无有效像元，无法计算 FVC")
    v = ndvi[valid]
    mode = p.get("endmember", "auto")
    if mode == "fixed":
        soil, veg = float(p.get("soil", 0.05)), float(p.get("veg", 0.85))
    elif mode == "percentile":
        soil = float(np.percentile(v, 5))
        veg = float(np.percentile(v, 95))
    else:
        # 软约束：裸土用 P5，植被用 P98（而非硬夹到固定物理阈值），
        # 这样稀疏植被/高覆盖场景都能由数据自身决定端元。
        soil = float(np.percentile(v, 5))
        p95 = float(np.percentile(v, 95))
        veg = float(np.percentile(v, 98))
        if p95 < 0.55:
            # 场景没有纯植被端元：P98 仍是混合像元，改用更靠上的 P99，
            # 并在结果里提示人工指定端元，避免给出虚假的满覆盖度。
            veg = float(np.percentile(v, 99))
            p["_endmember_warning"] = (
                "场景缺乏纯植被端元（NDVI P95<0.55），植被端元估计不可靠，建议改用手动指定")
        # 下限保护：端元间隔至少 0.15，避免均一场景的除零放大
        veg = max(veg, soil + 0.15)
        # 裸土端元物理下限：P5 若为负/近零，多为阴影或水体残留像元，
        # 会让 FVC 整体高估；抬到 0.03 并提示
        if soil < 0.03:
            soil = 0.03
            p["_endmember_warning"] = (
                "裸土端元 P5 过低（<0.03，可能混入阴影/水体残留），已抬升到 0.03；"
                "如场景确无裸土建议手动指定端元")
    if veg - soil < 1e-3:
        raise RuntimeError(
            f"NDVI 动态范围过小（{soil:.3f}~{veg:.3f}），无法确定植被/裸土端元；"
            "可改用「手动指定」端元")
    fvc = np.clip((ndvi - soil) / (veg - soil), 0, 1).astype(np.float32)
    fvc[~valid] = np.nan
    return fvc, soil, veg


def run_fvc(ctx, save: bool = True) -> dict:
    p = ctx.p("FVC")
    ndvi = ndvi_arr(ctx.refl("red"), ctx.refl("nir"))
    fvc, soil, veg = fvc_array(ndvi, p)
    extra = {"ndvi_soil": round(soil, 4), "ndvi_veg": round(veg, 4),
             "endmember_mode": p.get("endmember", "auto")}
    warn = p.get("_endmember_warning")
    if warn:
        extra["warning"] = warn
        extra["notes"] = [warn]
    return emit(ctx, "FVC", fvc, extra=extra, save=save)


def run_savi(ctx, save: bool = True) -> dict:
    p = ctx.p("SAVI")
    L = float(p.get("l", 0.5))
    red, nir = ctx.refl("red"), ctx.refl("nir")
    arr = ((nir - red) / (nir + red + L)) * (1 + L)
    arr = np.clip(arr, -1.5, 1.5).astype(np.float32)
    arr[~np.isfinite(arr)] = np.nan
    return emit(ctx, "SAVI", arr, extra={"l": L}, save=save)


def run_evi(ctx, save: bool = True) -> dict:
    p = ctx.p("EVI")
    L = float(p.get("l", 1.0))
    red, nir = ctx.refl("red"), ctx.refl("nir")
    if p.get("formula", "evi") == "evi2":
        # EVI2（Gitelson 2007）：免蓝波段两波段式。S2 蓝波段原生 20m 且对
        # 气溶胶敏感，升采样后蓝项引入误差；EVI2 与 EVI 相关系数 >0.98。
        den = nir + 2.4 * red + L
        with np.errstate(invalid="ignore", divide="ignore"):
            arr = 2.5 * (nir - red) / den
        formula_note = "EVI2（两波段，免蓝波段，Gitelson 2007）"
    else:
        blue = ctx.refl("blue")
        den = nir + 6.0 * red - 7.5 * blue + L
        with np.errstate(invalid="ignore", divide="ignore"):
            arr = 2.5 * (nir - red) / den
        formula_note = "EVI（三波段标准式）"
    arr = np.where(np.abs(den) < 1e-6, np.nan, arr)
    arr = np.clip(arr, -1.5, 1.5).astype(np.float32)
    arr[~np.isfinite(arr)] = np.nan
    return emit(ctx, "EVI", arr, extra={"l": L, "formula": formula_note}, save=save)
