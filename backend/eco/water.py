"""三期：全域水域湿地面积动态、水系空间格局、永久/季节水体频次

复用二期 class 4（湿地水体）掩膜；与矿山尾矿库专题区别：全域、含格局、
可频次分析。跨传感器 MNDWI/NDWI 不可直接比，自动告警。
"""
import numpy as np

from .rules import ECO_CLASSES
from .stats import pixel_km2


def water_pattern(mask: np.ndarray, profile: dict) -> dict:
    """水系格局：斑块数、连通性、LPI、岸线长度、LSI、分割度、河网密度近似"""
    from scipy import ndimage
    w = mask > 0
    px = pixel_km2(profile)
    res_km = np.sqrt(px)
    n_px = int(w.sum())
    if not n_px:
        return {"n": 0, "connectivity": None, "lpi": None,
                "shoreline_km": 0.0, "lsi": None, "note": "无水体像元"}
    struct = ndimage.generate_binary_structure(2, 1)
    lab, n = ndimage.label(w, structure=struct)
    sizes = np.bincount(lab.ravel())[1:].astype(float)
    # 连通性 C = Σsᵢ(sᵢ−1)/(N(N−1))：单斑块=1，全碎裂→0（景观生态专家定义）
    connectivity = float(np.sum(sizes * (sizes - 1))) / (n_px * (n_px - 1)) if n_px > 1 else 1.0
    lpi = float(sizes.max()) / n_px
    boundary = w & ~ndimage.binary_erosion(w, structure=struct)
    shoreline = int(boundary.sum()) * res_km
    area = n_px * px
    lsi = shoreline / (2 * np.sqrt(np.pi * area)) if area > 0 else None
    split = n / area if area > 0 else None
    return {
        "n": int(n), "water_pixels": n_px, "area_km2": round(area, 4),
        "connectivity": round(connectivity, 4), "lpi": round(lpi, 4),
        "shoreline_km": round(shoreline, 3),
        "lsi": round(lsi, 3) if lsi else None,
        "split": round(split, 3) if split else None,
        "note": "岸线/河网密度受分辨率限制，30m 漏提窄河；4邻域",
    }


def water_dynamics(stack: np.ndarray, profiles: list[dict], quality: dict, *,
                   permanent_th: float = 0.75, seasonal_th: float = 0.25,
                   include_pattern: bool = True) -> dict:
    """多期水域动态：面积变化率 + 频次法永久/季节/偶发水体 + 逐期格局

    stack: uint8[T,H,W] codes；水体为 class 4。频次分母仅计有效分类像元。
    """
    from scipy.stats import kendalltau
    T = stack.shape[0]
    if T < 2:
        from .codes import EcoAlignmentError
        raise EcoAlignmentError("水域动态至少需要 2 期")
    px = quality.get("pixel_km2") or pixel_km2(profiles[0])
    water = stack == 4
    valid = stack > 0
    records = []
    areas = []
    for i in range(T):
        w = water[i]
        a = int(w.sum()) * px
        areas.append(a)
        rec = {"date": quality["dates"][i] if i < len(quality["dates"]) else None,
               "area_km2": round(a, 4),
               "valid_pct": round(valid[i].sum() / max(stack[i].size, 1) * 100, 1)}
        if include_pattern:
            rec["pattern"] = water_pattern(w, profiles[i])
        records.append(rec)
    delta_pct = ((areas[-1] - areas[0]) / areas[0] * 100) if areas[0] > 0 else None
    trend = {}
    if T >= 3:
        tau, p = kendalltau(np.arange(T), areas)
        if np.isfinite(tau) and np.isfinite(p):
            trend = {"tau": round(float(tau), 4), "p": round(float(p), 4),
                     "direction": "上升" if tau > 0 else "下降" if tau < 0 else "平稳"}
    # 频次法：Σ水体次数 / Σ有效次数
    water_count = water.sum(axis=0)
    valid_count = valid.sum(axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        freq = np.where(valid_count > 0, water_count / valid_count, 0.0)
    perm = freq >= permanent_th
    seas = (freq >= seasonal_th) & (freq < permanent_th)
    occ = (freq > 0) & (freq < seasonal_th)
    warnings = list(quality.get("warnings") or [])
    if quality.get("level") == "BLOCK":
        warnings.insert(0, "跨期网格/规则不一致，水域变化仅供参照")
    warnings.append("水位季节涨落易误判为面积变化；建议同期对比或结合水文数据")
    warnings.append("MNDWI(Landsat/S2) 与 NDWI(GF/SV1) 数值不可直接比，跨传感器序列需归一化")
    return {
        "summary": {"periods": T, "dates": quality["dates"],
                    "consistency": quality["level"],
                    "area_change": {"delta_pct": round(delta_pct, 2) if delta_pct is not None else None,
                                    "direction": ("扩张" if delta_pct and delta_pct > 0 else
                                                  "收缩" if delta_pct and delta_pct < 0 else "稳定")},
                    "trend": trend,
                    "frequency": {"permanent_px": int(perm.sum()),
                                  "seasonal_px": int(seas.sum()),
                                  "occasional_px": int(occ.sum()),
                                  "permanent_km2": round(int(perm.sum()) * px, 4),
                                  "seasonal_km2": round(int(seas.sum()) * px, 4),
                                  "permanent_th": permanent_th, "seasonal_th": seasonal_th}},
        "records": records,
        "quality": {"level": quality["level"], "reasons": quality["reasons"],
                    "warnings": warnings, "missing": quality.get("missing", [])},
    }
