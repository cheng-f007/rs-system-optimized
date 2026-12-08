"""TVDI 温度植被干旱指数：NDVI-LST 特征空间干/湿边双拟合"""
import numpy as np

from .common import emit
from .utils import ndvi_arr


def _fit_edge(x: np.ndarray, y: np.ndarray, robust: bool = True):
    """线性拟合 y = a + b·x，可选 2 轮 MAD 2σ 剔除离群；返回 (a, b, r2)

    离群点会同时抬高 std 与回归斜率，使 2σ 阈值被自身污染；
    改用 MAD（1.4826×median|r−median|）作为稳健尺度，R² 只在保留样本上算。
    """
    x, y = np.asarray(x, float), np.asarray(y, float)
    if len(x) < 3:
        raise RuntimeError("可用分组不足 3 个，无法拟合边线")
    b, a = np.polyfit(x, y, 1)
    keep = np.ones(len(x), bool)
    if robust:
        for _ in range(2):
            resid = y - (a + b * x)
            rk = resid[keep]
            if rk.size < 3:
                break
            med = float(np.median(rk))
            mad = 1.4826 * float(np.median(np.abs(rk - med)))
            if mad <= 1e-9:
                break
            cand = np.abs(resid - med) <= 2.0 * mad
            if int(cand.sum()) < 3:
                break
            if np.array_equal(cand, keep):
                break
            keep = cand
            b, a = np.polyfit(x[keep], y[keep], 1)
    xx, yy = x[keep], y[keep]
    pred = a + b * xx
    ss_res = float(((yy - pred) ** 2).sum())
    ss_tot = float(((yy - yy.mean()) ** 2).sum())
    r2 = 1 - ss_res / ss_tot if ss_tot > 1e-12 else 0.0
    return float(a), float(b), float(r2)


def _bin_percentiles(nv: np.ndarray, lv: np.ndarray, n_bins: int, min_px: int,
                     dry_pct: float = 95.0, wet_pct: float = 5.0):
    """按 NDVI 分箱，取每箱 LST 的高分位（干边）与低分位（湿边）"""
    lo, hi = float(np.percentile(nv, 2)), float(np.percentile(nv, 98))
    if hi - lo < 0.05:
        raise RuntimeError("NDVI 动态范围过小（<0.05），无法构建特征空间")
    edges = np.linspace(lo, hi, n_bins + 1)
    # np.digitize 默认会把最大值 nv==hi 分到不存在的第 n_bins 箱而丢弃；
    # 用内部断点并 clip 到 [0, n_bins-1]，把上边界像元纳入最后一个箱。
    groups = np.clip(np.digitize(nv, edges[1:-1]), 0, n_bins - 1)
    centers, dry, wet = [], [], []
    for i in range(n_bins):
        m = groups == i
        if int(m.sum()) < min_px:
            continue
        centers.append((edges[i] + edges[i + 1]) / 2)
        dry.append(float(np.percentile(lv[m], dry_pct)))
        wet.append(float(np.percentile(lv[m], wet_pct)))
    return np.array(centers), np.array(dry), np.array(wet), (lo, hi)


def run_tvdi(ctx, save: bool = True) -> dict:
    p = ctx.p("TVDI")
    n_bins = int(p.get("bins", 20))
    robust = p.get("fit", "robust") == "robust"
    dry_pct = float(p.get("dry_pct", 95))
    wet_pct = float(p.get("wet_pct", 5))
    if wet_pct >= dry_pct:
        raise RuntimeError(f"湿边分位（{wet_pct}%）必须小于干边分位（{dry_pct}%）")

    ndvi = ndvi_arr(ctx.refl("red"), ctx.refl("nir"))
    lst = ctx.st()
    if not np.isfinite(lst).any():
        raise ctx.st_nodata_error()
    valid = np.isfinite(ndvi) & np.isfinite(lst)
    if int(valid.sum()) < 1000:
        # NDVI 全无效与 LST 全无效是两类不同根因，分别提示便于自助排查
        if not np.isfinite(ndvi).any():
            raise RuntimeError(
                "可见光/近红外波段定标后无有效像元，无法计算 NDVI 与 TVDI。"
                "请确认上传影像的 B4/B5（红/近红外）波段齐全且非全云覆盖。")
        raise RuntimeError(f"有效像元仅 {int(valid.sum())} 个，无法拟合 TVDI 干湿边")
    nv, lv = ndvi[valid], lst[valid]

    min_px = max(30, int(nv.size / 800))
    centers, dry, wet, (lo, hi) = _bin_percentiles(nv, lv, n_bins, min_px,
                                                   dry_pct, wet_pct)
    if len(centers) < 5:
        raise RuntimeError(
            f"可用于拟合的 NDVI 分组仅 {len(centers)} 个（需 ≥5），"
            "请减少分组数或扩大处理范围")

    a_d, b_d, r2_d = _fit_edge(centers, dry, robust)
    retry_note = None
    if b_d >= 0:
        # 干边斜率应为负（LST 随 NDVI 升高、蒸散增强而下降）。斜率为正多为
        # 分箱过细 / 边缘箱样本偏斜，先自适应合并箱体重试，仍失败才报错。
        for nb in (max(5, n_bins // 2), max(5, n_bins // 3), 8, 6):
            if nb >= n_bins or nb < 5:
                continue
            c2, d2, w2, rng2 = _bin_percentiles(
                nv, lv, nb, min_px, dry_pct, wet_pct)
            if len(c2) < 5:
                continue
            A2, B2, R2 = _fit_edge(c2, d2, robust)
            if B2 < 0:
                centers, dry, wet, (lo, hi) = c2, d2, w2, rng2
                a_d, b_d, r2_d = A2, B2, R2
                n_bins = nb
                retry_note = (
                    f"干边初拟合斜率为正，自适应将 NDVI 分组数调整为 {nb} 后恢复")
                break
        else:
            raise RuntimeError("干边斜率为正，特征空间异常（可能受云污染或地表覆盖单一），"
                               "可尝试更严格的云掩膜或扩大处理范围")
    try:
        a_w, b_w, r2_w = _fit_edge(centers, wet, robust)
        if b_w > 0.5:
            raise RuntimeError("湿边斜率异常")
        wet_fallback = False
    except RuntimeError:
        a_w, b_w, r2_w = float(np.percentile(lv, 2)), 0.0, 0.0
        wet_fallback = True

    # 边线评价时把 NDVI 限制在观测范围内，避免外推
    nd = np.clip(ndvi, lo, hi)
    dry_lst = a_d + b_d * nd
    wet_lst = a_w + b_w * nd
    denom = dry_lst - wet_lst
    with np.errstate(invalid="ignore", divide="ignore"):
        tvdi = (lst - wet_lst) / denom
    tvdi[~valid | (denom <= 0.5)] = np.nan
    tvdi = np.clip(tvdi, 0, 1.2).astype(np.float32)

    extra = {
        "dry_edge": f"LSTmax = {a_d:.2f} + {b_d:.2f} × NDVI  (R²={r2_d:.2f})",
        "wet_edge": f"LSTmin = {a_w:.2f} + {b_w:.2f} × NDVI  (R²={r2_w:.2f})",
        "fit_r2": round(r2_d, 3), "n_bins": n_bins,
        "edge_pct": [wet_pct, dry_pct],
        "ndvi_range": [round(lo, 3), round(hi, 3)],
        "note": "值越大越干旱（0 湿润 ~ 1 重旱）",
    }
    if r2_d < 0.5:
        warn = (f"干边拟合优度偏低（R²={r2_d:.2f} < 0.5）：特征空间散点离散，"
                "TVDI 绝对值仅供参考，建议结合分级目视判读或加大处理范围")
        extra["warning"] = warn
        extra["notes"] = [warn]
    if wet_fallback:
        warn_w = ("湿边拟合失败，已退化为常数 LSTmin：低 NDVI 区 TVDI 会系统性偏高，"
                  "结果偏保守")
        extra.setdefault("notes", []).append(warn_w)
        extra["warning"] = extra.get("warning") or warn_w
    if retry_note:
        # 用 append 而非覆盖，避免抹掉前面 wet_fallback / 低 R² 的告警
        notes = extra.setdefault("notes", [])
        if retry_note not in notes:
            notes.append(retry_note)
        extra["warning"] = extra.get("warning") or retry_note
    return emit(ctx, "TVDI", tvdi, extra=extra, save=save)
