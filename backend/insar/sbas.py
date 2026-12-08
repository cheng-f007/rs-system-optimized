"""SBAS-InSAR 时间序列处理路线（小基线集）

与单对 DInSAR（pipeline.run_pair）并列的第二条 SAR 处理路线：
多景 SLC 按时间/空间基线阈值构成连通干涉网 → 逐对复用 pipeline.pair_phase()
生成解缠相位 → 设计矩阵 B 的最小二乘/SVD 反演得到各期累积形变 → 参考约束
→ 线性速率估计 → 输出速率图、累积形变时序、基线网络图、残差图与报告。

算法范式参考开源实现（MintPy smallbaselineApp / LiCSBAS NSBAS）：
  - 观测方程：φ_k = 4π/λ · [d(t_B) − d(t_A)]，未知为各期累积形变 d_j；
  - 设计矩阵 B(M×N)：第 k 对 t_A 列 −1、t_B 列 +1；
  - 去秩亏最小范数解：d = pinv(B) · φ（等价于 BᵀB 加正则）；
  - 参考约束：d(t_ref) = 0（默认最早一景）；
  - 线性速率：v = Σ(t−t̄)(d−d̄) / Σ(t−t̄)²（mm/year）。

快视级定位（务必要在报告 notes 中显式声明）：
  - 无外部 DEM / 精密轨道：地形残差与长波轨道相位仅做一次平面近似去除；
  - 无 GACOS 等外部大气产品：大气相位延迟(APS)未校正；
  - 景数少时冗余低：解缠误差桥接/相位闭合纠偏能力弱化，仅标注不强行修正；
  - 需要生产级毫米精度请对接 SNAPHU 精解缠 + MintPy/StaMPS 全链路。
"""
import json
import math
import os
import time

import numpy as np

from ..config import get_results_root
from . import pipeline
from .pipeline import (_diverge_rgb, _gray_rgb, _hsv_phase_rgb, _mask_invalid,
                       _save_arr)

NODATA = float("nan")


# ---------------- 1. 小基线网络 ----------------
def _date_to_ord(date_str) -> int | None:
    import datetime as dt
    try:
        return dt.date.fromisoformat(str(date_str)[:10]).toordinal()
    except Exception:
        return None


def _bperp_of(scene: dict) -> float | None:
    """尽力从场景元数据取垂直基线（m）；缺失返回 None"""
    from . import slcio
    meta = slcio.scene_meta(scene.get("root"), scene.get("name"))
    return pipeline._find_bperp(meta)


def build_network(scenes: list, t_base_max: int = 365,
                  bperp_max: float | None = None) -> list:
    """按时间基线（必选）与空间基线（可选）阈值构建小基线干涉对网络。

    返回 pairs: [{"a": i, "b": j, "days": d, "bperp": bp或None}]
    保证连通性：若阈值过严导致不连通，自动按最短时间基线补 MST 边。
    """
    n = len(scenes)
    if n < 3:
        raise RuntimeError("SBAS 至少需要 3 景 SLC（建议 5 景以上）")
    ords = [_date_to_ord(s.get("date")) for s in scenes]
    if any(o is None for o in ords):
        raise RuntimeError("部分场景缺少有效日期，无法构建时间序列")
    bperps = [_bperp_of(s) if bperp_max is not None else None for s in scenes]

    # 候选边：时间基线 ≤ t_base_max，空间基线 ≤ bperp_max（若可用）
    cand = []
    for i in range(n):
        for j in range(i + 1, n):
            days = abs(ords[j] - ords[i])
            if days > t_base_max or days == 0:
                continue
            bp = None
            if bperps[i] is not None and bperps[j] is not None:
                bp = abs(bperps[j] - bperps[i])
                if bperp_max is not None and bp > bperp_max:
                    continue
            cand.append({"a": i, "b": j, "days": days, "bperp": bp})
    if not cand:
        raise RuntimeError(
            f"在时间基线 ≤ {t_base_max} 天（及空间基线 ≤ {bperp_max or '∞'} m）"
            "约束下没有可用干涉对，请放宽基线阈值")

    # 连通性检查（并查集），不连通则按时间基线补 MST 边
    def _components(edges):
        parent = list(range(n))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for e in edges:
            ra, rb = find(e["a"]), find(e["b"])
            if ra != rb:
                parent[ra] = rb
        return len({find(i) for i in range(n)})

    if _components(cand) > 1:
        # Kruskal 风格：按 days 升序补边至连通
        parent = list(range(n))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        chosen = list(cand)
        for e in chosen:
            ra, rb = find(e["a"]), find(e["b"])
            if ra != rb:
                parent[ra] = rb
        all_pairs = []
        for i in range(n):
            for j in range(i + 1, n):
                all_pairs.append({"a": i, "b": j,
                                  "days": abs(ords[j] - ords[i]), "bperp": None})
        all_pairs.sort(key=lambda e: e["days"])
        for e in all_pairs:
            if _components(chosen) == 1:
                break
            ra, rb = find(e["a"]), find(e["b"])
            if ra != rb:
                parent[ra] = rb
                chosen.append(e)
        cand = chosen

    cand.sort(key=lambda e: (e["days"], e["bperp"] if e["bperp"] is not None else 0))
    return cand


# ---------------- 2. 闭环残差剔坏对 ----------------
def closure_residuals(pairs: list, phases: list, n: int) -> np.ndarray:
    """对每条长度-3 闭环 (i,j),(j,k),(i,k) 计算相位闭合残差（rad）。

    理想无解缠误差时三边相位和应为 0；残差大说明某边解缠有误。
    返回每条边的"参与闭环残差 RMS"，未参与闭环的边返回 0。
    """
    idx = {(p["a"], p["b"]): k for k, p in enumerate(pairs)}
    # 建立任意两节点的单边查找（含反向）
    lookup = {}

    def _norm_edge(a, b):
        return (min(a, b), max(a, b))

    def _sign(a, b):
        return 1.0 if a < b else -1.0

    for k, p in enumerate(pairs):
        a, b = p["a"], p["b"]
        lookup[_norm_edge(a, b)] = k

    acc = np.zeros(len(pairs), np.float64)
    cnt = np.zeros(len(pairs), np.float64)
    # 各边相位取空间有效像元均值作为标量（闭环质量是全局指标，不需逐像元）
    edge_val = np.array([
        float(np.nanmean(p)) if np.isfinite(p).any() else 0.0 for p in phases
    ], np.float64)
    for i in range(n):
        for j in range(i + 1, n):
            for k in range(j + 1, n):
                edges = [(i, j), (j, k), (i, k)]
                if not all(_norm_edge(*e) in lookup for e in edges):
                    continue
                # 闭环 (i,j)+(j,k)−(i,k)=0；前两边顺着序号取 +，第三边跨 i→k 取 −。
                # edge_val 存的是小序号→大序号方向（d_b−d_a），故符号由固定的
                # 边角色决定，而非通用 _sign。
                e_ij, e_jk, e_ik = edges
                s = (edge_val[lookup[_norm_edge(*e_ij)]]
                     + edge_val[lookup[_norm_edge(*e_jk)]]
                     - edge_val[lookup[_norm_edge(*e_ik)]])
                # 相位按 2π 取主值后求闭合残差
                r = float(np.angle(np.exp(1j * s)))
                for a, b in edges:
                    ei = lookup[_norm_edge(a, b)]
                    acc[ei] += r * r
                    cnt[ei] += 1
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(cnt > 0, np.sqrt(acc / np.maximum(cnt, 1)), 0.0)


# ---------------- 3. 设计矩阵与反演 ----------------
def design_matrix(pairs: list, n: int) -> np.ndarray:
    """B(M×N)：t_A 列 −1、t_B 列 +1（相位 = d_B − d_A 的正比量）"""
    B = np.zeros((len(pairs), n), np.float64)
    for k, p in enumerate(pairs):
        B[k, p["a"]] = -1.0
        B[k, p["b"]] = 1.0
    return B


def invert_network(pairs: list, phases: np.ndarray, n: int,
                   weights: np.ndarray | None = None,
                   ref_idx: int = 0) -> dict:
    """加权最小二乘/SVD 反演各期累积形变（以弧度按波长换算前的相位域）。

    phases: (M, H, W) 解缠相位（rad）；weights: (M, H, W) 相干性权重（0~1）
    返回:
      cum_phase: (N, H, W) 各期累积相位（相对 ref_idx=0）
      residual_rms: (H, W) 反演残差 RMS（rad）
      reference_date_index: ref_idx
    """
    phases = np.asarray(phases, np.float32)
    M, H, W = phases.shape
    B = design_matrix(pairs, n)

    flat = phases.reshape(M, -1)          # (M, P)
    P = flat.shape[1]
    if weights is None:
        w = np.ones((M, P), np.float32)
    else:
        w = np.clip(np.asarray(weights, np.float32).reshape(M, -1), 0.0, 1.0)

    # 每对以平均相干性作标量权重（标量 WLS 等价变换 A=√W·B, b=√W·φ）。
    wrow = np.clip(w.mean(axis=1), 1e-3, 1.0)
    sqrtw = np.sqrt(wrow)

    # 逐像元有效对筛选：任一干涉对 NaN 不应让该像元全部期次变 NaN。
    # 按「有效对组合」分组，相同组合共享一次 pinv；真实SBAS组合数远少于像元数。
    finite = np.isfinite(flat) & (w > 0)            # (M, P)
    # 按像元（列）打包有效对 bitmask：每个像元一个 (ceil(M/8),) 的键。
    # 注意必须沿 axis=0 压缩 M 维、再转置为 (P, ceil(M/8))，
    # 不能对 (M,P) 直接 axis=0 打包后当 (M,P) 用（会把 M 压缩成 1 行）。
    packed = np.packbits(finite, axis=0).T          # (P, ceil(M/8))
    _, group_id, counts = np.unique(packed, axis=0,
                                    return_inverse=True, return_counts=True)
    cum = np.full((n, P), np.nan, np.float32)

    for g in range(counts.size):
        cols = np.flatnonzero(group_id == g)
        rows = np.flatnonzero(finite[:, cols[0]])
        if rows.size == 0:
            continue                              # 无任何有效干涉对 → 保留 NaN
        # 最小范数解；A 为该像元组合下的设计矩阵行子集
        A = B[rows] * sqrtw[rows, None]
        bw = flat[rows][:, cols] * sqrtw[rows, None]
        cum[:, cols] = np.linalg.pinv(A) @ bw

    # 参考约束：d(ref_idx) = 0 → 整体平移（先 .copy() 避免视图 in-place 污染）
    ref = cum[ref_idx:ref_idx + 1, :].copy()
    cum = cum - ref

    # 残差只在有效观测上统计，避免 NaN 参与
    pred = B @ cum
    residual = np.where(finite, flat - pred, 0.0)
    rms = np.sqrt(np.sum(residual ** 2, axis=0)
                  / np.maximum(finite.sum(axis=0), 1)).reshape(H, W)

    return {
        "cum_phase": cum.reshape(n, H, W).astype(np.float32),
        "residual_rms": rms.astype(np.float32),
        "reference_date_index": ref_idx,
        "valid_pairs_per_pixel": finite.sum(axis=0).reshape(H, W).astype(np.int16),
    }


def linear_velocity(series: np.ndarray, dates_ord: list,
                    ref_idx: int = 0) -> dict:
    """线性速率估计（mm/year）+ 时间相干性。

    series: (N, H, W) 累积形变（mm，相对 ref_idx）
    dates_ord: 各景日期的 ordinal（长度 N）
    """
    series = np.asarray(series, np.float32)
    N, H, W = series.shape
    t = np.asarray(dates_ord, np.float64) - dates_ord[ref_idx]
    years = t / 365.25
    finite = np.isfinite(series)
    n_eff = finite.sum(axis=0)
    valid = n_eff >= 2

    # 逐像元用自身有效日期拟合：原实现用全局 tbar/denom，缺期像元
    # 分母偏大、斜率被系统性压低（报告 P1）。
    Sx = np.sum(np.where(finite, years[:, None, None], 0.0), axis=0)
    Sy = np.sum(np.where(finite, series, 0.0), axis=0)
    Sxx = np.sum(np.where(finite, years[:, None, None] ** 2, 0.0), axis=0)
    Sxy = np.sum(np.where(finite, years[:, None, None] * series, 0.0), axis=0)
    denom = Sxx - Sx * Sx / np.maximum(n_eff, 1)
    num = Sxy - Sx * Sy / np.maximum(n_eff, 1)
    velocity = np.where(valid & (denom > 1e-9), num / np.maximum(denom, 1e-9),
                        np.nan).astype(np.float32)

    # 时间相干性 R²（逐像元均值/分母）
    tbar_px = Sx / np.maximum(n_eff, 1)
    dbar = Sy / np.maximum(n_eff, 1)
    pred = velocity[None, :, :] * (years[:, None, None] - tbar_px)
    ss_res = np.sum(np.where(finite, (series - (pred + dbar)) ** 2, 0.0), axis=0)
    ss_tot = np.sum(np.where(finite, (series - dbar) ** 2, 0.0), axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        tc = np.where(valid & (ss_tot > 1e-9), 1.0 - ss_res / np.maximum(ss_tot, 1e-9), np.nan)
    return {"velocity_mm_per_year": velocity.astype(np.float32),
            "temporal_coherence": np.clip(tc, 0, 1).astype(np.float32)}


# ---------------- 4. 主流程 ----------------
def run_sbas(scene_ids: list, opts: dict | None = None, update=None) -> dict:
    """SBAS 主流程：多景 SLC → 小基线网 → 反演 → 速率/时序/网络图/报告"""
    update = update or (lambda p, m="": None)
    opts = opts or {}
    t_base_max = int(opts.get("t_base_max") or 365)
    bperp_max = opts.get("bperp_max")
    bperp_max = float(bperp_max) if bperp_max not in (None, "") else None
    closure_thr = float(opts.get("closure_thr") or 1.5)
    coh_min = float(opts.get("coh_min") or 0.35)
    max_side = int(opts.get("max_side") or pipeline.MAX_SIDE_DEFAULT)

    from ..config import get_scene
    scenes = [get_scene(sid) for sid in scene_ids]
    if any(s is None for s in scenes):
        raise RuntimeError("部分场景不存在，请检查 scene_ids")
    # 按日期排序作为时间序列
    scenes = sorted(scenes, key=lambda s: str(s.get("date") or ""))
    n = len(scenes)
    update(0.02, f"构建小基线网络（{n} 景，时间基线 ≤ {t_base_max} 天）…")
    pairs = build_network(scenes, t_base_max=t_base_max, bperp_max=bperp_max)

    # 逐对生成解缠相位（复用共享内核）
    M = len(pairs)
    phases, weights, pair_meta = [], [], []
    for k, p in enumerate(pairs):
        p0 = 0.02 + 0.68 * k / M
        p1 = 0.02 + 0.68 * (k + 1) / M
        def sub_up(frac, msg, _p0=p0, _p1=p1):
            update(_p0 + (_p1 - _p0) * min(max(frac, 0), 1), f"干涉对 {k+1}/{M}：{msg}")
        a, b = scenes[p["a"]], scenes[p["b"]]
        try:
            ph = pipeline.pair_phase(a["scene_id"], b["scene_id"],
                                     {"max_side": max_side,
                                      "filter_alpha": float(opts.get("filter_alpha") or 0.5)},
                                     update=sub_up)
        except Exception as e:
            raise RuntimeError(f"干涉对 {k+1}/{M}（{a.get('date')}→{b.get('date')}）处理失败：{e}")
        unw = ph["unw"]
        valid = ph["valid"]
        coh = ph["coh"]
        unw = _mask_invalid(unw, valid)
        coh = _mask_invalid(coh, valid)
        phases.append(unw)
        weights.append(np.nan_to_num(coh, nan=0.0))
        pair_meta.append({
            "a": p["a"], "b": p["b"],
            "master_date": a.get("date"), "slave_date": b.get("date"),
            "days": p["days"], "bperp": p["bperp"],
            "coh_mean": round(float(np.nanmean(coh)), 3),
            "residual_px": round(float(ph["resid"]), 3),
        })
    phases = np.stack(phases)      # (M, H, W)
    weights = np.stack(weights)

    # 闭环剔坏对
    update(0.72, "闭环残差检测，剔除解缠异常对…")
    rms_edge = closure_residuals(pairs, phases, n)
    good = rms_edge <= closure_thr
    if good.sum() < max(2, n - 1):
        # 剔太多了则保留原网络（少景场景闭环本就稀疏）
        good = np.ones(M, bool)
    removed = [pair_meta[k] for k in range(M) if not good[k]]
    pairs_used = [pairs[k] for k in range(M) if good[k]]
    phases_used = phases[good]
    weights_used = weights[good]

    # 反演
    update(0.78, "设计矩阵 SVD 反演，恢复各期累积形变…")
    ref_idx = 0
    inv = invert_network(pairs_used, phases_used, n, weights_used, ref_idx=ref_idx)
    cum_phase = inv["cum_phase"]
    from . import slcio
    meta0 = slcio.scene_meta(scenes[0].get("root"), scenes[0].get("name"))
    lam = float(meta0.get("wavelength") or 0.2384057)
    inc_deg = float(meta0.get("incidence") or 35.0)

    # 相位 → 形变（mm）：d = λ/(4π)·φ，符合 pipeline 的符号约定
    disp_mm = (lam / (4 * np.pi)) * cum_phase * 1000.0

    # 一次平面去趋势（近似去除轨道/地形长波残差，参考 DInSAR 的做法）
    update(0.84, "一次平面去趋势（轨道/地形长波残差近似）…")
    from . import unwrap as unwrap_mod
    from .pipeline import _gray_rgb as _g
    good_px = np.isfinite(disp_mm[0]) & (np.nanmean(weights_used, axis=0) >= coh_min)
    detrended = disp_mm.copy()
    for i in range(n):
        if good_px.sum() > 200:
            trend, _ = unwrap_mod.fit_surface(disp_mm[i], mask=good_px, order=1)
            detrended[i] = (disp_mm[i] - trend).astype(np.float32)

    # 线性速率 + 时间相干性
    update(0.88, "线性速率估计与时间相干性…")
    ords = [_date_to_ord(s.get("date")) for s in scenes]
    vel = linear_velocity(detrended, ords, ref_idx=ref_idx)

    # 输出
    update(0.92, "写出速率图 / 时序 / 网络图 / 报告…")
    run_id = f"SBAS_{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}"
    out_dir = os.path.join(get_results_root(), run_id)
    os.makedirs(out_dir, exist_ok=True)
    prof = ph["prof"]
    profile = {"width": cum_phase.shape[2], "height": cum_phase.shape[1],
               "transform": prof.get("transform"), "crs": prof.get("crs"),
               "nodata": NODATA}

    # 速率图（含有效掩膜）
    vel_ok = np.isfinite(vel["velocity_mm_per_year"])
    vel_out = np.where(vel_ok, vel["velocity_mm_per_year"], np.nan).astype(np.float32)
    _save_arr(vel_out, out_dir, "velocity_mm_per_year.tif", profile)
    _save_arr(vel["temporal_coherence"], out_dir, "temporal_coherence.tif", profile)

    # 各期累积形变（GeoTIFF 多波段单文件 + 单波段文件）
    ts_stack = detrended.astype(np.float32)
    _save_multiband(ts_stack, out_dir, "displacement_timeseries.tif", profile)
    for i, s in enumerate(scenes):
        _save_arr(ts_stack[i], out_dir, f"disp_{i:03d}_{s.get('date')}.tif", profile)

    _save_arr(inv["residual_rms"], out_dir, "inversion_residual_rms.tif", profile)
    _save_arr(rms_edge.reshape(1, -1), out_dir, "closure_residual_per_pair.tif",
              {"width": M, "height": 1, "transform": None, "crs": None, "nodata": NODATA})

    # 预览图
    from ..indices.utils import save_png, downsample_rgb
    save_png(downsample_rgb(_diverge_rgb(vel_out), 1200),
             os.path.join(out_dir, "velocity_preview.png"))
    save_png(downsample_rgb(_gray_rgb(vel["temporal_coherence"], 0, 1), 1200),
             os.path.join(out_dir, "temporal_coherence_preview.png"))
    save_png(downsample_rgb(_diverge_rgb(detrended[-1]), 1200),
             os.path.join(out_dir, "cumulative_final_preview.png"))

    # 基线网络图（Btemp–Bperp，用 matplotlib 无头渲染）
    net_png = _plot_network(pairs, scenes, rms_edge, good, out_dir)

    valid_vel = vel_out[vel_ok]
    disp_stats = {}
    if valid_vel.size:
        disp_stats = {
            "velocity_mean_mm_per_year": round(float(np.mean(valid_vel)), 2),
            "velocity_min_mm_per_year": round(float(np.min(valid_vel)), 2),
            "velocity_max_mm_per_year": round(float(np.max(valid_vel)), 2),
            "velocity_std_mm_per_year": round(float(np.std(valid_vel)), 2),
            "temporal_coherence_mean": round(float(np.nanmean(vel["temporal_coherence"])), 3),
            "valid_px": int(vel_ok.sum()),
        }
    report = {
        "run_id": run_id,
        "route": "sbas",
        "scene_count": n,
        "pair_count": M,
        "pairs_used": int(good.sum()),
        "pairs_removed_by_closure": len(removed),
        "network": {
            "t_base_max_days": t_base_max,
            "bperp_max_m": bperp_max,
            "pairs": pair_meta,
            "removed": removed,
            "closure_rms_threshold": closure_thr,
        },
        "dates": [s.get("date") for s in scenes],
        "reference_date_index": ref_idx,
        "reference_date": scenes[ref_idx].get("date"),
        "wavelength_m": round(lam, 6),
        "incidence_deg": round(inc_deg, 2),
        "sign_convention": "d = λ/(4π)·φ（φ=φ_主−φ_从）；正=LOS靠近卫星（抬升）",
        "detrend": {"applied": True, "order": 1,
                    "note": "一次平面近似去除轨道/地形长波残差"},
        "velocity": disp_stats,
        "inversion_residual_rms_mean": round(float(np.nanmean(inv["residual_rms"])), 4),
        "outputs": {
            "dir": out_dir,
            "velocity": "velocity_mm_per_year.tif",
            "temporal_coherence": "temporal_coherence.tif",
            "timeseries": "displacement_timeseries.tif",
            "residual": "inversion_residual_rms.tif",
            "network_plot": net_png,
            "previews": ["velocity_preview.png", "temporal_coherence_preview.png",
                         "cumulative_final_preview.png"],
        },
        "notes": [
            "SBAS 小基线集时间序列：多景 SLC 构成连通干涉网，设计矩阵最小范数解恢复各期累积形变，"
            "线性拟合得平均 LOS 速率（mm/year）。",
            "符号约定：d = λ/(4π)·φ（φ=φ_主−φ_从），正值=沿视线靠近卫星（抬升），负值=远离（沉降）。",
            "快视级定位：无外部 DEM/精密轨道，地形残差与长波轨道相位仅做一次平面近似去除；"
            "大气相位延迟(APS)未校正（无 GACOS 等外部产品）。",
            "少场景冗余低时，解缠误差桥接/相位闭合纠偏能力弱化，仅用闭环残差剔坏对标注，不强行修正。",
            "生产级毫米精度请对接 SNAPHU 精解缠 + MintPy/StaMPS 全链路（含 DEM/精轨/APS 校正）。",
            "参考日期为最早一景（累积形变相对该期为 0）；如参考期本身在形变，时序整体会有常数偏移。",
        ],
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    update(1.0, "SBAS 处理完成")
    return report


def _save_multiband(arr: np.ndarray, out_dir: str, name: str, profile: dict) -> str:
    import rasterio
    a = np.asarray(arr, np.float32)
    path = os.path.join(out_dir, name)
    prof = {"driver": "GTiff", "width": a.shape[2], "height": a.shape[1],
            "count": a.shape[0], "dtype": "float32", "nodata": NODATA}
    if profile.get("crs"):
        prof["crs"] = profile["crs"]
    if profile.get("transform") is not None:
        prof["transform"] = profile["transform"]
    with rasterio.open(path, "w", **prof) as dst:
        for i in range(a.shape[0]):
            dst.write(a[i], i + 1)
    return path


def _plot_network(pairs, scenes, rms_edge, good, out_dir: str) -> str:
    """Btemp–Bperp 基线网络图（横轴日期序号，纵轴时间基线；颜色标闭环残差）"""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return ""
    n = len(scenes)
    dates = [s.get("date") or str(i) for i, s in enumerate(scenes)]
    fig, ax = plt.subplots(figsize=(max(6, n * 0.8), 4.5))
    for k, p in enumerate(pairs):
        a, b = p["a"], p["b"]
        lo, hi = min(a, b), max(a, b)
        color = "#c0392b" if not good[k] else "#2980b9"
        ax.plot([lo, hi], [dates[lo], dates[hi]], "-o", color=color,
                alpha=0.8, linewidth=1.5, markersize=5,
                label="剔除" if (not good[k] and "剔除" not in ax.get_legend_handles_labels()[1]) else None)
    ax.set_xlabel("影像日期")
    ax.set_ylabel("干涉对（连线）")
    ax.set_title(f"SBAS 基线网络（{len(pairs)} 对，红=闭环剔坏）")
    plt.xticks(rotation=45, ha="right", fontsize=8)
    plt.tight_layout()
    path = os.path.join(out_dir, "baseline_network.png")
    fig.savefig(path, dpi=110)
    plt.close(fig)
    return os.path.basename(path)
