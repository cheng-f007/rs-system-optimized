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


def _benefit_matrix(norm: list, names: list) -> list:
    """把分量统一成「越大生态越好」：干度/热度取 1-x。

    PCA 路径靠统一载荷符号实现同样的极性对齐；非 PCA 路径没有载荷可翻，
    必须在求权重之前先把逆向指标翻过来，否则加权和会自相抵消。
    """
    return [(1.0 - c) if n in ("dryness", "heat") else c
            for c, n in zip(norm, names)]


def _entropy_weights(X: np.ndarray) -> np.ndarray:
    """熵权法：指标离散程度越大、信息量越大，权重越高。

    X 为 (样本, 指标) 且已归一到 0-1。熵值 e_j 越接近 1 说明该指标
    在各像元间差异越小、区分能力越弱，权重应越低。
    """
    n, m = X.shape
    P = X.astype(np.float64) + 1e-12
    P = P / P.sum(axis=0, keepdims=True)
    e = -(P * np.log(P)).sum(axis=0) / np.log(max(n, 2))
    d = np.clip(1.0 - e, 0.0, None)
    if not np.isfinite(d).all() or d.sum() <= 1e-12:
        return np.full(m, 1.0 / m)
    return d / d.sum()


def _critic_weights(X: np.ndarray) -> np.ndarray:
    """CRITIC 法：权重 = 对比强度（标准差）× 冲突性（1-相关系数之和）。

    同时考虑离散度与指标间冗余：与其它指标高度相关的分量会被降权，
    这正是 PCA 只取 PC1 时容易忽略的信息。
    """
    n, m = X.shape
    if n < 3 or m < 2:
        return np.full(m, 1.0 / m)
    sd = X.astype(np.float64).std(axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        corr = np.corrcoef(X.astype(np.float64), rowvar=False)
    corr = np.nan_to_num(corr, nan=0.0, posinf=0.0, neginf=0.0)
    conflict = (1.0 - corr).sum(axis=0)
    c = sd * conflict
    if not np.isfinite(c).all() or c.sum() <= 1e-12:
        return np.full(m, 1.0 / m)
    return c / c.sum()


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

    # ---- 归一化模式：per_scene（逐景拉伸）或 fixed（锁定基准景区间）----
    # 逐景拉伸会把每一景都拉满 0-1：退化年与健康年的均值都趋近 0.5，
    # 跨期差异被系统性抹平，时序对比因此失效。fixed 模式用基准景算出的
    # component_norm_range / score_norm_range 固定区间，保证不同期同值同义。
    norm_mode = str(p.get("norm_mode", "per_scene") or "per_scene").lower()
    if norm_mode not in ("per_scene", "fixed"):
        notes.append(f"未知归一化模式 {norm_mode}，已回退逐景归一化")
        norm_mode = "per_scene"
    comp_fixed = p.get("norm_comp_range") or None
    score_fixed = p.get("norm_score_range") or None

    norm, comp_ranges = [], []
    if norm_mode == "fixed":
        if not comp_fixed or len(comp_fixed) != len(comps):
            raise RuntimeError(
                f"固定区间模式需要 norm_comp_range 给出 {len(comps)} 组 [lo, hi]"
                f"（与本景分量顺序一致：{labels}）。可从基准景 stats.json 的 "
                "component_norm_range 复制。")
        for c, rng2 in zip(comps, comp_fixed):
            lo, hi = float(rng2[0]), float(rng2[1])
            if not (hi > lo):
                raise RuntimeError(f"固定区间上界必须大于下界，收到 [{lo}, {hi}]")
            scaled = np.clip((np.where(valid, c, np.nan) - lo) / (hi - lo), 0.0, 1.0)
            norm.append(scaled.astype(np.float32))
            comp_ranges.append([round(lo, 4), round(hi, 4)])
    else:
        # 归一化必须在水体剔除**之后**：否则水体的极端值会占据 0.5/99.5 分位端点，
        # 把陆地分量整体压扁。invalid/水体先置 NaN，normalize01 只在有效陆地像元上定标。
        for c in comps:
            nc, lo, hi = normalize01(np.where(valid, c, np.nan), return_range=True)
            norm.append(nc)
            comp_ranges.append([round(float(lo), 4), round(float(hi), 4)])

    # ---- 抽样：PCA 与其它赋权法共用（≤100 万行）----
    vi = np.flatnonzero(valid.ravel())
    n_valid = vi.size
    rng = np.random.default_rng(0)          # 固定种子：同输入必得同权重，结果可复现
    sample_n = min(n_valid, 1_000_000)
    sidx = rng.choice(n_valid, size=sample_n, replace=False) if sample_n < n_valid \
        else np.arange(n_valid)

    weight_method = str(p.get("weight_method", "pca") or "pca").lower()
    if weight_method not in ("pca", "entropy", "critic", "equal"):
        notes.append(f"未知赋权法 {weight_method}，已回退 PCA")
        weight_method = "pca"

    if weight_method == "pca":
        # ---- PCA：抽样估计载荷，得分对全量分块投影 ----
        # 全量 stack 成 float64 会到 2GB+ 且 eigh 前还要复制，大影像内存峰值爆炸；
        # 协方差只需抽样即可稳定估计，得分用逐分量加权和（无需 stack）。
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
        explained = round(ratio * 100, 1)
        weights = {k: round(float(v), 3) for k, v in zip(names, vec)}
    else:
        # ---- 熵权 / CRITIC / 等权：先效益化，再算权重，最后加权和 ----
        benefit = _benefit_matrix(norm, names)
        Xs = np.stack([benefit[j].ravel()[vi[sidx]] for j in range(len(comps))],
                      axis=1).astype(np.float64)
        if weight_method == "entropy":
            w = _entropy_weights(Xs)
        elif weight_method == "critic":
            w = _critic_weights(Xs)
        else:
            w = np.full(len(comps), 1.0 / len(comps))
        del Xs
        score = np.zeros(ndvi.shape, np.float64)
        for j in range(len(comps)):
            contrib = benefit[j].astype(np.float64) * float(w[j])
            score[valid] += contrib[valid]
        score[~valid] = np.nan
        explained = None
        weights = {k: round(float(v), 4) for k, v in zip(names, w)}
        notes.append(f"赋权法 {weight_method}：权重由本景数据实时算出，"
                     "与 PCA 载荷不是同一概念，不同赋权法的 RSEI 不具可比性")

    if norm_mode == "fixed" and score_fixed:
        # 得分也锁定到基准景区间：超出部分截断，不做逐景拉伸
        pc_lo, pc_hi = float(score_fixed[0]), float(score_fixed[1])
        if not (pc_hi > pc_lo):
            raise RuntimeError(f"得分区间上界必须大于下界，收到 [{pc_lo}, {pc_hi}]")
        rsei = np.clip((score[valid] - pc_lo) / (pc_hi - pc_lo),
                       0.0, 1.0).astype(np.float32)
    else:
        if norm_mode == "fixed":
            notes.append("固定区间模式未给 score_norm_range，得分仍按本景拉伸；"
                         "跨期可比性只锁定在分量层面")
        rsei = normalize01(score[valid].astype(np.float32)).astype(np.float32)
        pc_lo, pc_hi = comp_range_of(score, valid)
    out = np.full(ndvi.shape, np.nan, np.float32)
    out[valid] = rsei

    extra = {
        "weight_method": weight_method,
        "weights": weights,
        "norm_mode": norm_mode,
        "components": labels,
        "note": "值域 0-1，越大生态环境越好",
        "wetness_coeffs": TC_WETNESS_REF.get(ctx.source, TC_WETNESS_REF["landsat"]),
        "dryness_formula": "NDBSI = (SI + IBI)/2，IBI 按 Xu 2008 比值式",
        "component_norm_range": {k: v for k, v in zip(names, comp_ranges)},
        "score_norm_range": [round(pc_lo, 4), round(pc_hi, 4)],
        "sample_px": int(sample_n),
        "water_th": water_th,
    }
    if weight_method == "pca":
        # 保留原有字段名，历史结果与前端解读不受影响
        extra["pca_variance_pct"] = explained
        extra["loadings"] = {k: round(float(v), 3) for k, v in zip(names, vec)}
        extra["standardize"] = standardize
        extra["pca_sample_px"] = int(sample_n)
        extra["pc1_norm_range"] = extra["score_norm_range"]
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
