"""三期：跨期格局演变、土地利用转移矩阵、生态边界变迁

输入为二期分类落盘的 codes 栅格（0..6），依赖 codes.py 底座做跨期校验。
所有指标为经验/表观度量，阈值未标定，仅供筛查。
"""
import numpy as np

from .rules import ECO_CLASSES
from .stats import pixel_km2
from .codes import check_consistency, EcoAlignmentError, load_codes_stack, _doy


def _struct(connectivity: int):
    from scipy import ndimage
    return ndimage.generate_binary_structure(2, 1) if connectivity == 4 else np.ones((3, 3), bool)


def landscape_metrics(codes: np.ndarray, profile: dict, connectivity: int = 4) -> dict:
    """扩展 landscape_baseline：NP/PD/LPI/ED/SPLIT/AI/SIDI/SHDI（4或8邻域）

    定义来源：景观生态学专家；g_ij 为相邻像元对（计一次）。
    """
    from scipy import ndimage
    valid = codes > 0
    total = int(valid.sum())
    px = pixel_km2(profile)
    area_km2 = total * px
    res_km = np.sqrt(px)
    if not total:
        return {"np": 0, "pd": 0.0, "lpi": 0.0, "ed": 0.0, "split": 0.0,
                "ai": 0.0, "sidi": 0.0, "shdi": 0.0, "note": "无有效像元"}
    struct = _struct(connectivity)
    present = sorted(set(codes[valid].tolist()))
    patch_sizes = []
    np_count = 0
    largest = 0
    # 相邻对计数 g[i,j]（i<j 或 i==j 均计一次）
    g = np.zeros((7, 7), np.int64)
    for c in present:
        lab, n = ndimage.label(codes == c, structure=struct)
        np_count += n
        if n:
            sizes = np.bincount(lab.ravel())[1:]
            patch_sizes.append(sizes.astype(np.float64))
            largest = max(largest, int(sizes.max()))
    # 逐像元扫描相邻对（4邻域：右、下；8邻域再加右下、左下）
    H, W = codes.shape
    shifts = [(0, 1), (1, 0)] + ([(1, 1), (1, -1)] if connectivity == 8 else [])
    for dr, dc in shifts:
        r1 = slice(0, H - dr)
        r2 = slice(dr, H)
        c1 = slice(0, W - dc) if dc >= 0 else slice(-dc, W)
        c2 = slice(dc, W) if dc >= 0 else slice(0, W + dc)
        a = codes[r1, c1]
        b = codes[r2, c2]
        va = valid[r1, c1]
        vb = valid[r2, c2]
        both = va & vb
        aa, bb = a[both].astype(int), b[both].astype(int)
        np.add.at(g, (aa, bb), 1)   # 4邻域每对计一次（右/下方向）
    g_edge = int(g.sum() - np.trace(g))          # 异类相邻对
    all_sizes = np.concatenate(patch_sizes) if patch_sizes else np.array([total], float)
    split = float(total ** 2 / np.sum(all_sizes ** 2))
    ed = g_edge * res_km / area_km2 if area_km2 > 0 else 0.0   # km/km²
    p = np.array([(codes == c).sum() for c in present], float) / total
    shdi = float(-np.sum(p * np.log(p))) if p.size else 0.0
    sidi = float(1 - np.sum(p ** 2))
    # AI（聚集度）：g_ii / (2n_i - ceil(2√n_i)) × 100，g_ii 为同类相邻对（扫描每对计一次）
    ai_vals = []
    for c in present:
        n_i = int((codes == c).sum())
        denom = 2 * n_i - np.ceil(2 * np.sqrt(n_i))
        if denom > 0:
            ai_vals.append(min(100.0, g[c, c] / denom * 100))
    ai = float(np.mean(ai_vals)) if ai_vals else 0.0
    return {
        "np": int(np_count), "pd": round(float(np_count / area_km2), 3) if area_km2 else 0.0,
        "lpi": round(float(largest / total * 100), 2), "ed": round(float(ed), 3),
        "split": round(float(split), 3), "ai": round(float(ai), 2),
        "sidi": round(float(sidi), 4), "shdi": round(float(shdi), 4),
        "connectivity": connectivity,
        "note": "PD个/km², ED km/km²；尺度敏感，仅同分辨率同网格可比；4邻域默认",
    }


def transition_matrix(a: np.ndarray, b: np.ndarray, pixel_km2_val: float,
                      top_n: int = 6, code_names: dict | None = None) -> dict:
    """6类×6类转移矩阵（mask=(a>0)&(b>0)），含行列和一致性校验与TOP转移方向"""
    mask = (a > 0) & (b > 0)
    if not mask.any():
        raise EcoAlignmentError("两期无有效重叠像元，无法计算转移矩阵")
    M = np.zeros((7, 7), np.int64)
    np.add.at(M, (a[mask].astype(int), b[mask].astype(int)), 1)
    area = (M * pixel_km2_val).round(4)
    row_sum = M.sum(axis=1)
    col_sum = M.sum(axis=0)
    # 一致性：ΣM == 交集有效像元
    total = int(mask.sum())
    check = {"sum_match": bool(M.sum() == total), "total_valid": total,
             "tolerance_px": 0}
    # TOP 转移方向（i≠j）
    pairs = []
    for i in range(1, 7):
        for j in range(1, 7):
            if i != j and M[i, j] > 0:
                nm = code_names or ECO_CLASSES
                pairs.append({"from": nm.get(i, str(i)), "to": nm.get(j, str(j)),
                              "pixels": int(M[i, j]),
                              "area_km2": round(M[i, j] * pixel_km2_val, 4)})
    pairs.sort(key=lambda x: x["pixels"], reverse=True)
    # 各类净变化（列-行）
    net = {}
    for c in range(1, 7):
        nm = code_names or ECO_CLASSES
        net[nm.get(c, str(c))] = round((int(col_sum[c]) - int(row_sum[c])) * pixel_km2_val, 4)
    return {
        "matrix": M.tolist(), "matrix_area_km2": area.tolist(),
        "top": pairs[:top_n], "net_change_km2": net, "check": check,
    }


def boundary_change(a: np.ndarray, b: np.ndarray, profile: dict,
                    class_code: int, buf_px: int = 1) -> dict:
    """单一类别的边界变迁：面积增减、边界长度、边界位移中位数/P90（cKDTree）

    局限：<1像元位移不可见；边界宽度受分类阈值影响；跨传感器边界不可直接比。
    """
    from scipy import ndimage
    from scipy.spatial import cKDTree
    px = pixel_km2(profile)
    res_km = np.sqrt(px)
    ma, mb = a == class_code, b == class_code
    gain = mb & ~ma
    loss = ma & ~mb
    stable = ma & mb
    bstruct = _struct(4)
    ba = ma & ~ndimage.binary_erosion(ma, structure=bstruct)
    bb = mb & ~ndimage.binary_erosion(mb, structure=bstruct)
    len_a = int(ba.sum()) * res_km
    len_b = int(bb.sum()) * res_km
    disp_median = disp_p90 = None
    if ba.any() and bb.any():
        pa = np.argwhere(ba)
        pb = np.argwhere(bb)
        tree = cKDTree(pb)
        dist, _ = tree.query(pa)
        d_km = dist * res_km
        disp_median = round(float(np.median(d_km)), 4)
        disp_p90 = round(float(np.percentile(d_km, 90)), 4)
    return {
        "class": ECO_CLASSES.get(class_code, str(class_code)),
        "area_a_km2": round(int(ma.sum()) * px, 4),
        "area_b_km2": round(int(mb.sum()) * px, 4),
        "gain_km2": round(int(gain.sum()) * px, 4),
        "loss_km2": round(int(loss.sum()) * px, 4),
        "stable_km2": round(int(stable.sum()) * px, 4),
        "boundary_a_km": round(len_a, 3), "boundary_b_km": round(len_b, 3),
        "disp_median_km": disp_median, "disp_p90_km": disp_p90,
        "note": "位移<1像元不可见；4邻域边界；跨传感器不可直接比",
    }


def landscape_evolution(stack: np.ndarray, profiles: list[dict],
                        quality: dict, *, classes: list[int] | None = None,
                        connectivity: int = 4, top_n: int = 6) -> dict:
    """跨期格局演变汇总：一致性 + 逐期指标 + 首末期转移矩阵 + 逐类边界变迁"""
    T = stack.shape[0]
    if T < 2:
        raise EcoAlignmentError("格局演变至少需要 2 期已分类场景")
    prof = profiles[0]
    px = quality.get("pixel_km2") or pixel_km2(prof)
    metrics = [landscape_metrics(stack[i], profiles[i], connectivity) for i in range(T)]
    a, b = stack[0], stack[-1]
    trans = transition_matrix(a, b, px, top_n)
    classes = classes or list(range(1, 7))
    boundary = {}
    for c in classes:
        try:
            boundary[ECO_CLASSES.get(c, str(c))] = boundary_change(a, b, prof, c)
        except Exception as e:
            boundary[ECO_CLASSES.get(c, str(c))] = {"error": str(e)}
    delta = {k: round(metrics[-1][k] - metrics[0][k], 4)
             for k in ("np", "pd", "lpi", "ed", "split", "ai", "sidi", "shdi")
             if isinstance(metrics[0].get(k), (int, float))}
    return {
        "summary": {"periods": T, "dates": quality.get("dates"),
                    "consistency": quality["level"],
                    "rules_version": quality.get("rules_version")},
        "metrics": metrics, "delta": delta,
        "transition": trans, "boundary": boundary,
        "quality": {"level": quality["level"], "reasons": quality["reasons"],
                    "warnings": quality["warnings"],
                    "missing": quality.get("missing", [])},
    }
