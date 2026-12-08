"""RSEI 遥感生态指数：绿度/湿度/干度/热度 四分量主成分合成"""
import numpy as np

from .common import emit
from .utils import ndvi_arr, normalize01, normalized_diff, _safe_div

# 缨帽变换湿度分量系数（B, G, R, NIR, SWIR1, SWIR2），按传感器自适应：
# - Landsat OLI：Baig et al. 2014（地表反射率）
# - Sentinel-2 MSI：Shi & Xu 2019（IEEE JSTARS，PCP 法；系数针对大气顶
#   反射率推导，业务上普遍直接用于地表反射率，分量极性一致）
TC_WETNESS = {
    "landsat": (0.1509, 0.1973, 0.3279, 0.3406, -0.7117, -0.4572),
    "sentinel": (0.2578, 0.2305, 0.0883, 0.1071, -0.7611, -0.5308),
}
TC_WETNESS_REF = {
    "landsat": "Baig et al. 2014 (OLI)",
    "sentinel": "Shi & Xu 2019 (S2 MSI)",
}


def _wetness(ctx) -> np.ndarray:
    """缨帽变换湿度分量，系数按场景数据源选择"""
    b, g, r = ctx.refl("blue"), ctx.refl("green"), ctx.refl("red")
    n, s1, s2 = ctx.refl("nir"), ctx.refl("swir1"), ctx.refl("swir2")
    c = TC_WETNESS.get(ctx.source, TC_WETNESS["landsat"])
    return (c[0] * b + c[1] * g + c[2] * r +
            c[3] * n - abs(c[4]) * s1 - abs(c[5]) * s2).astype(np.float32)


def _ndbsi(ctx) -> np.ndarray:
    """干度 NDBSI = (SI + IBI) / 2

    SI  = (SWIR1+RED-NIR-BLUE) / (SWIR1+RED+NIR+BLUE)
    IBI 按 Xu (2008) 原始比值式（此前用归一化差近似 (a1-a2-a3)/(a1+a2+a3)，
    会压低建筑/裸土的干度对比度）：
    IBI = [2·SWIR1/(SWIR1+NIR)] / [NIR/(NIR+RED) + GREEN/(GREEN+SWIR1)]
    """
    b, g, r = ctx.refl("blue"), ctx.refl("green"), ctx.refl("red")
    n, s1 = ctx.refl("nir"), ctx.refl("swir1")
    si = normalized_diff(s1 + r, n + b)
    with np.errstate(invalid="ignore", divide="ignore"):
        a1 = 2 * s1 / (s1 + n)
        a2 = n / (n + r)
        a3 = g / (g + s1)
    ibi = _safe_div(a1, a2 + a3, (a2 + a3) < 1e-6)
    out = ((si + ibi) / 2).astype(np.float32)
    out[~np.isfinite(out)] = np.nan
    return out


def _pc1_from_sample(Xs: np.ndarray, standardize: str):
    """对抽样矩阵做 PCA，返回 (载荷, 第一主成分方差占比)

    只需协方差/相关矩阵（4×4），抽样 ≤100 万行即可稳定估计载荷；
    全量得分由 run_rsei 分块投影，避免 8000²×4 的 float64 矩阵（峰值 2-4GB）。
    """
    mu = Xs.mean(axis=0, keepdims=True)
    Xc = Xs - mu
    if standardize == "corr":
        sd = Xc.std(axis=0, keepdims=True)
        sd[sd < 1e-9] = 1.0
        Xc = Xc / sd
    cov = np.cov(Xc, rowvar=False)
    eigvals, eigvecs = np.linalg.eigh(cov)
    k = int(np.argmax(eigvals))
    vec = eigvecs[:, k]
    ratio = float(eigvals[k] / eigvals.sum()) if eigvals.sum() > 1e-12 else 0.0
    return vec, ratio, mu.ravel(), (sd.ravel() if standardize == "corr"
                                    else np.ones(Xs.shape[1]))


def _pc1_typical(vec: np.ndarray, names: list) -> bool:
    """徐涵秋 2013 合格 RSEI 的 PC1 方向：绿度/湿度为正、干度/热度为负"""
    ok = True
    for i, n in enumerate(names):
        if n in ("greenness", "wetness") and vec[i] <= 0:
            ok = False
        if n in ("dryness", "heat") and vec[i] >= 0:
            ok = False
    return ok


def run_rsei(ctx, save: bool = True) -> dict:
    p = ctx.p("RSEI")
    ndvi = ndvi_arr(ctx.refl("red"), ctx.refl("nir"))
    wet = _wetness(ctx)
    dry = _ndbsi(ctx)

    has_st = "st" in ctx.paths
    allow_no_heat = p.get("allow_no_heat", True)
    heat_drop_note = None
    if has_st:
        heat = ctx.st()
        if not np.isfinite(heat).any():
            # ST 波段存在但整幅无效时降级：RSEI 本就允许无热红外 3 分量，
            # 不该让热度分量把其余三分量的有效结果一起拖成失败。
            if allow_no_heat:
                heat_drop_note = (
                    "地表温度波段整幅无有效像元，已按「无热红外 3 分量」计算 RSEI；"
                    "如需热度分量请检查 ST_B10 波段与云掩膜设置")
                heat = None
            else:
                raise ctx.st_nodata_error()
    elif allow_no_heat:
        heat = None
    else:
        raise RuntimeError("RSEI 需要地表温度波段（ST_B10），请使用 Landsat C2 L2，"
                           "或在参数中允许「无热红外按 3 分量计算」")

    names = ["greenness", "wetness", "dryness"]
    comps = [ndvi, wet, dry]
    labels = ["绿度", "湿度", "干度"]
    if heat is not None:
        names.append("heat")
        comps.append(heat)
        labels.append("热度")

    valid = np.ones(ndvi.shape, bool)
    for c in comps:
        valid &= np.isfinite(c)
    notes = []
    if heat_drop_note:
        notes.append(heat_drop_note)

    water_th = float(p.get("water_th", 0.1))
    if p.get("water_mask") and "swir1" in ctx.paths:
        mndwi = normalized_diff(ctx.refl("green"), ctx.refl("swir1"))
        water = np.isfinite(mndwi) & (mndwi > water_th)
        valid &= ~water
        notes.append(f"已剔除水体 {round(float(water.mean() * 100), 1)}%"
                     f"（MNDWI > {water_th}）")

    if int(valid.sum()) < 1000:
        raise RuntimeError(f"有效像元仅 {int(valid.sum())} 个，无法进行 PCA")

    # 归一化必须在水体剔除**之后**：否则水体的极端值会占据 0.5/99.5 分位端点，
    # 把陆地分量整体压扁。invalid/水体先置 NaN，normalize01 只在有效陆地像元上定标。
    norm, comp_ranges = [], []
    for c in comps:
        nc, lo, hi = normalize01(np.where(valid, c, np.nan), return_range=True)
        norm.append(nc)
        comp_ranges.append([round(float(lo), 4), round(float(hi), 4)])

    # ---- PCA：抽样估计载荷（≤100 万行），得分对全量分块投影 ----
    # 全量 stack 成 float64 会到 2GB+ 且 eigh 前还要复制，大影像内存峰值爆炸；
    # 协方差只需抽样即可稳定估计，得分用逐分量加权和（无需 stack）。
    vi = np.flatnonzero(valid.ravel())
    n_valid = vi.size
    rng = np.random.default_rng(0)
    sample_n = min(n_valid, 1_000_000)
    sidx = rng.choice(n_valid, size=sample_n, replace=False) if sample_n < n_valid \
        else np.arange(n_valid)
    Xs = np.stack([norm[j].ravel()[vi[sidx]] for j in range(len(comps))],
                  axis=1).astype(np.float64)
    standardize = p.get("standardize", "corr")
    try:
        vec, ratio, mu, sd = _pc1_from_sample(Xs, standardize)
    except np.linalg.LinAlgError as e:
        raise RuntimeError(f"主成分分解失败：{e}")
    del Xs
    # 统一符号：让绿度载荷为正（若绿度载荷近 0，则按湿度）
    key_idx = 0 if abs(vec[0]) > 0.05 else 1
    if vec[key_idx] < 0:
        vec = -vec
    # 得分：score = Σ (comp_j - mu_j) / sd_j * w_j，逐分量累加避免大矩阵
    w = vec / np.where(sd < 1e-9, 1.0, sd)
    score = np.zeros(ndvi.shape, np.float64)
    for j in range(len(comps)):
        contrib = (norm[j].astype(np.float64) - float(mu[j])) * float(w[j])
        score[valid] += contrib[valid]
    score[~valid] = np.nan

    typical = _pc1_typical(vec, names)
    if not typical:
        notes.append("PC1 载荷不符合典型生态梯度（绿/湿应为正、干/热应为负），"
                     "本景 RSEI 可能与常规不可比，建议检查云掩膜或扩大范围")

    rsei = normalize01(score[valid].astype(np.float32)).astype(np.float32)
    pc_lo, pc_hi = comp_range_of(score, valid)
    out = np.full(ndvi.shape, np.nan, np.float32)
    out[valid] = rsei

    extra = {
        "pca_variance_pct": round(ratio * 100, 1),
        "loadings": {k: round(float(v), 3) for k, v in zip(names, vec)},
        "components": labels,
        "note": "值域 0-1，越大生态环境越好",
        "standardize": standardize,
        "wetness_coeffs": TC_WETNESS_REF.get(ctx.source, TC_WETNESS_REF["landsat"]),
        "dryness_formula": "NDBSI = (SI + IBI)/2，IBI 按 Xu 2008 比值式",
        "component_norm_range": {k: v for k, v in zip(names, comp_ranges)},
        "pc1_norm_range": [round(pc_lo, 4), round(pc_hi, 4)],
        "pca_sample_px": int(sample_n),
        "water_th": water_th,
    }
    if heat is None:
        if has_st:
            # ST 波段存在但整幅无效而降级：不能再误标为「Sentinel-2 无热红外」
            extra["note"] = "地表温度波段无效，按绿度/湿度/干度 3 分量合成（RSEI-3）"
        else:
            extra["note"] = "无热红外波段，按绿度/湿度/干度 3 分量合成（RSEI-3）"
            notes.append("Sentinel-2 无热红外，热度分量缺失")
    if notes:
        extra["notes"] = notes
    return emit(ctx, "RSEI", out, extra=extra, save=save)


def comp_range_of(score: np.ndarray, valid: np.ndarray) -> tuple:
    v = score[valid]
    return float(np.percentile(v, 0.5)), float(np.percentile(v, 99.5))
