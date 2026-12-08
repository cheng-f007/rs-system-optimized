"""三期：城镇建设用地扩张、布局形态与全域绿化覆盖

基于 codes 栅格 class 6（城镇）+ compute_array 的 FVC/NDVI 派生。
干旱矿区低 NDVI 易把裸土/排土场误判为城镇，所有输出带 warnings 提示标定。
"""
import numpy as np

from .rules import ECO_CLASSES
from .stats import pixel_km2


def _annual_gap(dates: list) -> float:
    """首末期年份差（按 date 字符串前4位），最少 1 年"""
    years = []
    for d in dates:
        try:
            years.append(int(str(d)[:4]))
        except (ValueError, TypeError):
            pass
    return max(1, max(years) - min(years)) if len(years) >= 2 else 1


def urban_transition(a: np.ndarray, b: np.ndarray, profile: dict,
                     years: float = 1.0) -> dict:
    """两期城镇扩张：新增/稳定/收缩面积、UEII 年扩张强度、重心迁移"""
    px = pixel_km2(profile)
    t = profile["transform"]
    m0, m1 = a == 6, b == 6
    a0, a1 = int(m0.sum()) * px, int(m1.sum()) * px
    gain = (~m0) & m1
    loss = m0 & (~m1)
    stable = m0 & m1
    ueii = ((a1 - a0) / a0 / years * 100) if a0 > 0 else None

    def _centroid(mask):
        if not mask.any():
            return None
        r, c = np.nonzero(mask)
        # 像元中心地理坐标（仿射变换）
        xs = t[0] * (c + 0.5) + t[1] * (r + 0.5) + t[2]
        ys = t[3] * (c + 0.5) + t[4] * (r + 0.5) + t[5]
        return float(xs.mean()), float(ys.mean())

    c0, c1 = _centroid(m0), _centroid(m1)
    shift = None
    if c0 and c1:
        dx, dy = c1[0] - c0[0], c1[1] - c0[1]
        shift = {"distance_km": round(float(np.hypot(dx, dy)), 4),
                 "bearing": round(float(np.degrees(np.arctan2(dy, dx))), 1)}
    return {
        "area_a_km2": round(a0, 4), "area_b_km2": round(a1, 4),
        "net_km2": round(a1 - a0, 4),
        "gain_km2": round(int(gain.sum()) * px, 4),
        "loss_km2": round(int(loss.sum()) * px, 4),
        "stable_km2": round(int(stable.sum()) * px, 4),
        "ueii_pct_per_year": round(ueii, 3) if ueii is not None else None,
        "centroid_a": [round(v, 4) for v in c0] if c0 else None,
        "centroid_b": [round(v, 4) for v in c1] if c1 else None,
        "centroid_shift": shift,
        "years": years,
    }


def urban_form(codes: np.ndarray, profile: dict, cls: int = 6) -> dict:
    """城镇形态：紧凑度 C、形状指数 LS、边缘密度 ED（复用景观定义）"""
    from scipy import ndimage
    from scipy.spatial import ConvexHull
    m = codes == cls
    if not m.any():
        return {"np": 0, "compactness": None, "shape_index": None,
                "edge_density": None, "fractal_dim": None, "note": "无城镇像元"}
    px = pixel_km2(profile)
    res_km = np.sqrt(px)
    struct = ndimage.generate_binary_structure(2, 1)
    lab, n = ndimage.label(m, structure=struct)
    boundary = m & ~ndimage.binary_erosion(m, structure=struct)
    perimeter = int(boundary.sum()) * res_km
    area = int(m.sum()) * px
    compact = 2 * np.sqrt(np.pi * area) / perimeter if perimeter > 0 else None
    ls = 0.25 * perimeter / np.sqrt(area) if area > 0 else None
    frac = 2 * np.log(perimeter / 4) / np.log(area) if area > 1 and perimeter > 4 else None
    # 凸包紧凑度（像元中心）
    pts = np.argwhere(m)
    hull_ratio = None
    if len(pts) >= 3:
        try:
            hull = ConvexHull(pts)
            hull_area = hull.volume * px  # 2D 时 volume=面积（像元数）
            hull_ratio = round(area / hull_area, 4) if hull_area > 0 else None
        except Exception:
            pass
    return {
        "np": int(n), "area_km2": round(area, 4),
        "perimeter_km": round(perimeter, 4),
        "compactness": round(compact, 4) if compact else None,
        "shape_index": round(ls, 4) if ls else None,
        "fractal_dim": round(frac, 4) if frac else None,
        "convex_hull_ratio": hull_ratio,
        "note": "紧凑度=1 近圆；越小越离散。凸包比需≥3像元",
    }


def green_coverage(codes: np.ndarray, fvc: np.ndarray, ndvi: np.ndarray,
                   profile: dict, *, k: int = 1, fvc_th: float = 0.5,
                   ndvi_th: float = 0.55) -> dict:
    """全域植被覆盖度分级 + 城镇内部绿化覆盖率 UGC

    UGC = 城镇内 (FVC≥fvc_th & NDVI≥ndvi_th) 或邻近植被绿地的像元占比。
    """
    from scipy import ndimage
    valid = codes > 0
    urban = codes == 6
    veg = np.isin(codes, [1, 3, 5])   # 森林/草地/农田作为绿地邻域
    near = ndimage.binary_dilation(veg, iterations=k) & urban
    urban_ok = urban & np.isfinite(fvc) & np.isfinite(ndvi)
    green_int = urban_ok & (fvc >= fvc_th) & (ndvi >= ndvi_th)
    ugc_mask = green_int | near
    n_urban = int(urban_ok.sum())
    # 全域 FVC 分级
    fv = fvc[valid & np.isfinite(fvc)]
    grades = {"<0.2": 0, "0.2-0.4": 0, "0.4-0.6": 0, ">=0.6": 0}
    if fv.size:
        grades["<0.2"] = int((fv < 0.2).sum())
        grades["0.2-0.4"] = int(((fv >= 0.2) & (fv < 0.4)).sum())
        grades["0.4-0.6"] = int(((fv >= 0.4) & (fv < 0.6)).sum())
        grades[">=0.6"] = int((fv >= 0.6).sum())
    total = max(fv.size, 1)
    return {
        "urban_pixels": n_urban,
        "urban_green_pixels": int(ugc_mask.sum()),
        "ugc_pct": round(int(ugc_mask.sum()) / max(n_urban, 1) * 100, 2),
        "fvc_grades_pct": {k2: round(v / total * 100, 2) for k2, v in grades.items()},
        "params": {"k": k, "fvc_th": fvc_th, "ndvi_th": ndvi_th},
        "note": "UGC 为表观绿化覆盖；城镇边界内低 NDVI 含裸土/排土场，需标定",
    }


def analyze_urban(*, codes_a: np.ndarray, codes_b: np.ndarray,
                  profiles: list[dict], quality: dict,
                  fvc: np.ndarray | None = None, ndvi: np.ndarray | None = None,
                  green_params: dict | None = None) -> dict:
    """统一入口：扩张 + 首末期形态 + 绿化（可选）"""
    n_periods = len(quality.get("ok_ids") or quality.get("dates") or profiles)
    if n_periods < 2:
        from .codes import EcoAlignmentError
        raise EcoAlignmentError("城镇扩张至少需要 2 期")
    prof = profiles[0]
    years = _annual_gap(quality.get("dates") or [])
    trans = urban_transition(codes_a, codes_b, prof, years)
    form_a = urban_form(codes_a, prof, 6)
    form_b = urban_form(codes_b, prof, 6)
    green = None
    if fvc is not None and ndvi is not None:
        green = green_coverage(codes_b, fvc, ndvi, prof, **(green_params or {}))
    warnings = list(quality.get("warnings") or [])
    warnings.append("城镇判据 NDVI<0.30 在干旱矿区易把裸土/排土场误判为城镇；阈值待实地标定")
    if quality.get("level") == "BLOCK":
        warnings.insert(0, "跨期网格/规则不一致，结果仅供参照")
    return {
        "summary": {"periods": n_periods, "dates": quality.get("dates"),
                    "consistency": quality["level"], **trans},
        "form": {"a": form_a, "b": form_b},
        "green": green,
        "quality": {"level": quality["level"], "reasons": quality["reasons"],
                    "warnings": warnings, "missing": quality.get("missing", [])},
    }
