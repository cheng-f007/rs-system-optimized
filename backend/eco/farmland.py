"""四期：耕地范围变化、季相质量控制与碎片化分布特征

基于 codes 栅格 class 5（农田）。季相不一致（doy 差>30）会产生假变化，
strict 模式拒绝出数。碎片化指标为相对量，30m 下会合并小田块。
"""
import numpy as np

from .rules import ECO_CLASSES
from .stats import pixel_km2
from .codes import _doy

FI_WEIGHTS = {"PD": 0.25, "ED": 0.20, "DIV": 0.20, "AI_INV": 0.20, "LSI": 0.15}


def fragmentation_metrics(codes: np.ndarray, profile: dict,
                          connectivity: int = 4, valid_mask: np.ndarray | None = None) -> dict:
    """单期耕地碎片化：NP/MPA/PD/ED/DIV/AI/LSI + 综合指数 FI

    FI 越大越碎；各分项用首期基线归一裁剪[0,2]后加权。
    """
    from scipy import ndimage
    m = codes == 5
    if valid_mask is not None:
        m = m & valid_mask
    n_px = int(m.sum())
    px = pixel_km2(profile)
    res_m = np.sqrt(px) * 1000
    valid_px = int(valid_mask.sum()) if valid_mask is not None else int((codes > 0).sum())
    valid_km2 = valid_px * px
    if not n_px:
        return {"np": 0, "mpa_km2": None, "pd": None, "ed": None,
                "div": None, "ai": None, "lsi": None,
                "note": "无耕地像元"}
    struct = ndimage.generate_binary_structure(2, 1) if connectivity == 4 else np.ones((3, 3), bool)
    lab, n = ndimage.label(m, structure=struct)
    sizes = np.bincount(lab.ravel())[1:].astype(float)
    mpa = sizes.mean() * px
    pd = n / valid_km2 if valid_km2 else None
    boundary = m & ~ndimage.binary_erosion(m, structure=struct)
    ed = int(boundary.sum()) * res_m / valid_km2 if valid_km2 else None
    div = 1 - float(np.sum((sizes / sizes.sum()) ** 2))
    gff = ((m[:, :-1] & m[:, 1:]).sum() + (m[:-1, :] & m[1:, :]).sum())
    denom = 2 * n_px - 2 * np.sqrt(n_px)
    ai = 100 * gff / denom if denom > 0 else None
    # 各斑块形状指数（边界像元按斑块归属）
    pcount = np.bincount(lab.ravel(), weights=boundary.ravel().astype(float))
    lsi_vals = []
    for i, s in enumerate(sizes, start=1):
        if s > 0 and pcount[i] > 0:
            lsi_vals.append(pcount[i] / (4 * np.sqrt(s)))
    lsi = float(np.mean(lsi_vals)) if lsi_vals else None
    return {
        "np": int(n), "farmland_pixels": n_px, "farmland_km2": round(n_px * px, 4),
        "mpa_km2": round(mpa, 4), "pd": round(pd, 3) if pd else None,
        "ed": round(ed, 3) if ed else None, "div": round(div, 4),
        "ai": round(ai, 2) if ai is not None else None,
        "lsi": round(lsi, 3) if lsi else None,
        "connectivity": connectivity,
    }


def _phenology_check(dates: list, strict: bool) -> tuple[bool, list]:
    doys = [_doy(d) for d in dates]
    warnings = []
    valid = [d for d in doys if d is not None]
    mismatch = bool(valid) and (max(valid) - min(valid)) > 30
    if mismatch:
        warnings.append(f"季相差 {max(valid) - min(valid)} 天（>30），耕地变化可能含物候伪变化")
        if strict:
            warnings.append("strict 模式：季相不一致，已拒绝出数")
    return mismatch, warnings


def farmland_dynamics(stack: np.ndarray, profiles: list[dict], quality: dict,
                      *, strict: bool = True) -> dict:
    """两期耕地范围变化：稳定/转入/转出/净变化/动态度 + 转移方向"""
    if stack.shape[0] < 2:
        from .codes import EcoAlignmentError
        raise EcoAlignmentError("耕地变化至少需要 2 期")
    a, b = stack[0], stack[-1]
    dates = quality.get("dates") or []
    mismatch, warnings = _phenology_check(dates, strict)
    if mismatch and strict:
        return {"summary": {"consistency": quality["level"], "rejected": True},
                "quality": {"level": "BLOCK", "reasons": warnings,
                            "warnings": warnings, "missing": quality.get("missing", [])},
                "records": [], "transitions": None}
    px = quality.get("pixel_km2") or pixel_km2(profiles[0])
    years = max(1, (int(str(dates[-1])[:4]) - int(str(dates[0])[:4])) if len(dates) >= 2 else 1)
    V = (a > 0) & (b > 0)
    A, B = a == 5, b == 5
    stable = A & B & V
    gain = B & ~A & V
    loss = A & ~B & V
    a_area, b_area = int((A & V).sum()) * px, int((B & V).sum()) * px
    gain_area, loss_area = int(gain.sum()) * px, int(loss.sum()) * px
    k_net = ((b_area - a_area) / a_area / years * 100) if a_area > 0 else None
    k_exchange = ((gain_area + loss_area) / a_area / years * 100) if a_area > 0 else None
    # 转移方向（限制在 V 内）
    M = np.zeros((7, 7), np.int64)
    np.add.at(M, (a[V].astype(int), b[V].astype(int)), 1)
    warnings.extend(quality.get("warnings") or [])
    warnings.append("30m 分辨率下碎片化为相对量；耕地与草地/撂荒地光谱混淆")
    return {
        "summary": {"periods": stack.shape[0], "dates": dates,
                    "consistency": quality["level"], "rejected": False,
                    "years": years},
        "transitions": {
            "stable_km2": round(int(stable.sum()) * px, 4),
            "gain_km2": round(gain_area, 4), "loss_km2": round(loss_area, 4),
            "net_km2": round(b_area - a_area, 4),
            "k_net_pct_per_year": round(k_net, 3) if k_net is not None else None,
            "k_exchange_pct_per_year": round(k_exchange, 3) if k_exchange is not None else None,
            "afforest_km2": round(int(M[5, 1]) * px, 4),     # 耕地→森林（退耕还林）
            "grass_km2": round(int(M[5, 3]) * px, 4),       # 耕地→草地
            "urban_occupy_km2": round(int(M[5, 6]) * px, 4),# 耕地→城镇（建设占用）
            "from_forest_km2": round(int(M[1, 5]) * px, 4), # 森林→耕地（开垦）
        },
        "quality": {"level": quality["level"], "reasons": quality["reasons"],
                    "warnings": warnings, "missing": quality.get("missing", [])},
    }


def fragmentation_series(stack: np.ndarray, profiles: list[dict], quality: dict,
                         *, connectivity: int = 4, weights: dict | None = None) -> dict:
    """多期碎片化序列 + FI 综合指数（首期基线归一，裁剪[0,2]）"""
    if stack.shape[0] < 1:
        from .codes import EcoAlignmentError
        raise EcoAlignmentError("请提供已分类场景")
    w = weights or FI_WEIGHTS
    periods = []
    for i in range(stack.shape[0]):
        vmask = stack[i] > 0
        periods.append(fragmentation_metrics(stack[i], profiles[i], connectivity, vmask))
    # FI：以首期为基线归一（首期各分项=1），裁剪[0,2]
    base = periods[0]
    def _norm(key, inv=False):
        bv = base.get(key)
        if bv is None or bv == 0:
            return [1.0] * len(periods)
        vals = []
        for p in periods:
            v = p.get(key)
            if v is None:
                vals.append(1.0)
            else:
                ratio = v / bv
                vals.append(float(np.clip(1 / ratio if inv else ratio, 0, 2)) if ratio > 0 else 1.0)
        return vals
    components = {
        "PD": _norm("pd"), "ED": _norm("ed"), "DIV": _norm("div"),
        "AI_INV": _norm("ai", inv=True), "LSI": _norm("lsi"),
    }
    fi = []
    for i in range(len(periods)):
        s = 0.0
        tw = 0.0
        for k, vals in components.items():
            ww = float(w.get(k, 0))
            s += ww * vals[i]
            tw += ww
        fi.append(round(s / tw, 4) if tw else None)
    return {"periods": periods, "index": {"FI": fi, "weights": w,
            "note": "FI 以首期为基线(=1)，越大越碎；各分项裁剪[0,2]防极值"},
            "quality": {"level": quality["level"], "warnings": quality.get("warnings", []),
                        "missing": quality.get("missing", [])}}
