"""相对辐射归一化（Relative Radiometric Normalization）

为什么需要：两期影像即使都已是地表反射率产品（S2 L2A / Landsat C2 L2），
残留的气溶胶与水汽差异、太阳高度角差异、传感器响应差异仍会带来整体增益
与偏移，直接相减会得到「假变化」（NDVI 常见 0.02~0.05 的系统性偏移）。

做法：以一期（参考期）为基准，对目标期每个反射率波段估计
    目标 = gain × 参考 + bias
再在目标期的反射率上应用该线性变换，然后照常计算指数。
这是线性拉伸，不改变归一化差值（NDVI/NDWI/BSI）与比值型指数的物理定义。

两种估计方法：
  pif  —— 伪不变特征法：先按分位点定初值，再迭代剔除变化像元
          （残差超过 2 倍 MAD 的像元）后做最小二乘。推荐，跨传感器也可用。
  hist —— 分位数直方图匹配：用 2%/50%/98% 三点定线。快，但对云残留敏感。

限制：
  · 只作用于反射率波段（blue/green/red/nir/swir1/swir2）
  · 热红外（LST）不做归一化：地表温度是物理量，温度差不该被线性拉齐
  · 大范围物候变化（如整季植被生长）会被当作「变化」剔除，此时归一化
    只校正整体偏移，不会抹掉真实的季节信号
"""
import os

import numpy as np

from .utils import (align_to_grid, build_cloud_mask, read_band_grid,
                    s2_boa_offset, scale_reflectance)

REFLECTIVE = ("blue", "green", "red", "nir", "swir1", "swir2")
FIT_PX = 160_000          # 拟合时的最大像元数（内存友好，统计量已足够）
MIN_PX = 400              # 参与拟合的最少有效像元
REF_MIN, REF_MAX = 0.005, 1.10   # 参与拟合的反射率合理区间
GAIN_LIM = (0.5, 2.0)     # 增益合理范围（超出视为估计失败）
BIAS_LIM = (-0.15, 0.15)  # 偏移合理范围


# ---------------- 读取与定标 ----------------
def _bands(scene: dict) -> dict:
    return {k: p for k, p in (scene.get("bands") or {}).items() if os.path.exists(p)}


def _refl_of(scene: dict, path: str, bbox, fit_px, band_key="red"):
    raw, tr = read_band_grid(path, bbox, raw=True, max_px=fit_px)
    src = scene.get("source", "sentinel")
    off = s2_boa_offset(scene) if src == "sentinel" else 0.0
    # 按产品级别定标：L1 的 DN 是 TOA 量化值，必须走 preprocess.calibrate
    # 的 L1 分支（ML·DN+AL 再除太阳高度角），固定用 L2 系数会把 L1 DN
    # 误当地表反射率，导致 RRN 增益/偏移估计完全失真。
    level = str(scene.get("level") or "").upper()
    if src == "landsat" and level == "L1":
        try:
            from .preprocess import read_meta, calibrate
            meta = read_meta(scene)
            out, _ = calibrate(raw, band_key, "landsat", "L1", meta)
            return out, tr
        except Exception:
            pass  # 元数据缺失时回退到通用定标，并记录在调用方告警
    return scale_reflectance(raw, src, off), tr


def load_ref(scene: dict, bbox=None, fit_px: int = FIT_PX) -> dict:
    """预先读入参考期反射率（降采样），供多景逐一配准用（时序场景）"""
    bands = _bands(scene)
    out = {}
    for k in REFLECTIVE:
        if k not in bands:
            continue
        try:
            arr, tr = _refl_of(scene, bands[k], bbox, fit_px, band_key=k)
        except Exception:
            continue
        out[k] = (arr, tr)
    return {"scene_id": scene.get("scene_id"), "bands": out}


# ---------------- 线性估计 ----------------
def _quantile_line(u: np.ndarray, v: np.ndarray):
    """用 2%/50%/98% 分位点定初值：对云残留、极值不敏感"""
    q2u, q50u, q98u = np.percentile(u, [2, 50, 98])
    q2v, q50v, q98v = np.percentile(v, [2, 50, 98])
    du = q98u - q2u
    if du < 1e-4:          # 参考期该波段几乎没有动态范围（大面积水体/雪）
        return None
    g = float((q98v - q2v) / du)
    b = float(q50v - g * q50u)
    if not (np.isfinite(g) and np.isfinite(b)):
        return None
    return g, b


def _least_sq(u: np.ndarray, v: np.ndarray):
    var = float(np.var(u))
    if var < 1e-8:
        return None
    g = float(np.cov(u, v, bias=True)[0, 1] / var)
    b = float(v.mean() - g * u.mean())
    return (g, b) if np.isfinite(g) and np.isfinite(b) else None


def _robust_pif(u: np.ndarray, v: np.ndarray, g0: float, b0: float,
                iters: int = 8, sigma: float = 2.0):
    """迭代剔除变化像元（伪不变特征），返回 (gain, bias, keep)"""
    g, b = g0, b0
    keep = np.ones(u.shape, bool)
    for _ in range(iters):
        r = v - (g * u + b)
        rr = r[keep]
        if rr.size < MIN_PX:
            return None
        med = float(np.median(rr))
        mad = float(np.median(np.abs(rr - med))) * 1.4826
        if mad <= 1e-9:
            break
        cand = np.abs(r - med) <= sigma * mad
        if int(cand.sum()) < MIN_PX:
            break
        if np.array_equal(cand, keep):
            break
        keep = cand
        fit = _least_sq(u[keep], v[keep])
        if fit is None:
            break
        g, b = fit
    fit = _least_sq(u[keep], v[keep])
    if fit is None:
        return None
    g, b = fit
    return g, b, keep


def _cloud_bad(scene: dict, bbox, fit_px) -> np.ndarray | None:
    """目标期云/无效掩膜（True=剔除）。云在合理反射率区间内会整体抬高
    gain，PIF 迭代也会被大块云拖偏；直方图法尤其敏感。掩膜不可用时返回 None。"""
    bands = _bands(scene)
    key = "qa" if scene.get("source") == "landsat" else "scl"
    path = bands.get(key)
    if not path:
        return None
    try:
        raw, tr = read_band_grid(path, bbox, raw=True, max_px=fit_px)
        return build_cloud_mask(scene.get("source", "sentinel"), raw, "cloud")
    except Exception:
        return None


def fit_band(ref: np.ndarray, tgt: np.ndarray, method: str = "pif",
             bad: np.ndarray | None = None):
    """估计单波段的 (gain, bias)：目标期 ≈ gain × 参考期 + bias

    bad: 目标期云/无效掩膜（True=剔除），防止云像元污染拟合
    """
    m = (np.isfinite(ref) & np.isfinite(tgt) &
         (ref > REF_MIN) & (ref < REF_MAX) & (tgt > REF_MIN) & (tgt < REF_MAX))
    if bad is not None:
        m &= ~bad
    n = int(m.sum())
    if n < MIN_PX:
        return None
    u = ref[m].astype(np.float64)
    v = tgt[m].astype(np.float64)
    if u.size > 400_000:                      # 等间隔抽样，结果确定可复现
        idx = np.linspace(0, u.size - 1, 400_000).astype(np.int64)
        u, v = u[idx], v[idx]

    init = _quantile_line(u, v)
    if init is None:
        return None
    # 目标期该波段几乎无动态范围（整片均质/被云填平）时无法定标，直接放弃
    if float(np.percentile(v, 98) - np.percentile(v, 2)) < 1e-3:
        return None
    keep = np.ones(u.shape, bool)
    if method == "hist":
        g, b = init
    else:
        got = _robust_pif(u, v, *init)
        if got is None:
            return None
        g, b, keep = got

    clamped = False
    if not (GAIN_LIM[0] <= g <= GAIN_LIM[1]):
        g = float(min(max(g, GAIN_LIM[0]), GAIN_LIM[1]))
        clamped = True
    if not (BIAS_LIM[0] <= b <= BIAS_LIM[1]):
        b = float(min(max(b, BIAS_LIM[0]), BIAS_LIM[1]))
        clamped = True

    pred = g * u + b
    res = v - pred
    # R² 在伪不变特征（保留像元）上统计：反映拟合本身的质量；
    # r2_all 用全部样本，变化像元会把整体 R² 拉低，正是「有真实变化」的体现
    uu, vv, rr = u[keep], v[keep], res[keep]
    ss_res = float((rr ** 2).sum())
    ss_tot = float(((vv - vv.mean()) ** 2).sum())
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 1e-12 else 0.0
    ss_tot_all = float(((v - v.mean()) ** 2).sum())
    r2_all = (1.0 - float((res ** 2).sum()) / ss_tot_all
              if ss_tot_all > 1e-12 else 0.0)
    before = float(np.median(np.abs(v - u)))
    after = float(np.median(np.abs(res)))
    n_pif = int(keep.sum()) if method != "hist" else int(u.size)
    # 几乎没有线性关系的波段不参与归一化（否则等于凭估值硬拉，反而制造偏差）
    if r2 < 0.05 or (clamped and r2 < 0.5):
        return None
    return {
        "gain": round(float(g), 5), "bias": round(float(b), 5),
        "r2": round(float(max(min(r2, 1.0), -1.0)), 3),
        "r2_all": round(float(max(min(r2_all, 1.0), -1.0)), 3),
        "n_pif": n_pif, "pif_pct": round(n_pif / max(u.size, 1) * 100, 1),
        "abs_diff_before": round(before, 5),
        "abs_diff_after": round(after, 5),
        "clamped": clamped,
    }


# ---------------- 多波段配准 ----------------
def fit_against(ref: dict, scene: dict, bbox=None, method: str = "pif",
                fit_px: int = FIT_PX) -> dict:
    """以 ref（load_ref 结果）为参考，估计 scene 各波段的 (gain, bias)

    返回 {"mode", "reference", "target", "bands": {波段: 拟合信息},
          "skipped": [{band, reason}], "applied": bool, "note": str}
    """
    method = (method or "pif").lower()
    if method not in ("pif", "hist"):
        method = "pif"
    info = {"mode": method, "reference": ref.get("scene_id"),
            "target": scene.get("scene_id"), "bands": {}, "skipped": [],
            "applied": False, "note": ""}
    bands = _bands(scene)
    bad = _cloud_bad(scene, bbox, fit_px)
    for k, (ra, tra) in (ref.get("bands") or {}).items():
        path = bands.get(k)
        if not path:
            info["skipped"].append({"band": k, "reason": "目标期缺少该波段"})
            continue
        try:
            rb, trb = _refl_of(scene, path, bbox, fit_px, band_key=k)
        except Exception as e:
            info["skipped"].append({"band": k,
                                    "reason": f"读取失败 {type(e).__name__}"})
            continue
        try:
            if rb.shape != ra.shape or not np.allclose(
                    np.array(tuple(trb)[:6]), np.array(tuple(tra)[:6]),
                    atol=1e-9):
                # 参考期是连续反射率：双线性重采样，避免最近邻块状错位
                ra_k = align_to_grid(ra, tra, trb, rb.shape,
                                     resampling="bilinear")
            else:
                ra_k = ra
        except Exception:
            info["skipped"].append({"band": k, "reason": "网格对齐失败"})
            continue
        bad_k = bad if (bad is not None and bad.shape == rb.shape) else None
        res = fit_band(ra_k, rb, method, bad=bad_k)
        if not res:
            info["skipped"].append({"band": k,
                                    "reason": "有效像元不足或某期无动态范围"})
            continue
        info["bands"][k] = res

    if info["bands"]:
        info["applied"] = True
        gs = [v["gain"] for v in info["bands"].values()]
        bs = [v["bias"] for v in info["bands"].values()]
        info["gain_range"] = [round(min(gs), 3), round(max(gs), 3)]
        info["bias_range"] = [round(min(bs), 4), round(max(bs), 4)]
        info["strong"] = bool(max(abs(g - 1) for g in gs) > 0.15 or
                              max(abs(b) for b in bs) > 0.04)
        info["note"] = ("已按参考期线性归一化 "
                        + "/".join(sorted(info["bands"]))
                        + f"（增益 {info['gain_range'][0]}~{info['gain_range'][1]}，"
                        f"偏移 {info['bias_range'][0]}~{info['bias_range'][1]}）")
    else:
        info["note"] = "两期没有可用于归一化的共同反射率波段，已按原值相减"
    return info


def factors(info: dict) -> dict | None:
    """把拟合结果转成 SceneCtx 需要的 {波段: (gain, bias)}

    拟合得到的是「目标期 ≈ g × 参考期 + b」，而应用时要把目标期拉回参考期，
    因此取逆变换：参考期 = (目标期 − b) / g，即 gain' = 1/g、bias' = −b/g。
    """
    b = (info or {}).get("bands") or {}
    if not b:
        return None
    out = {}
    for k, v in b.items():
        g, off = float(v["gain"]), float(v["bias"])
        if abs(g) < 1e-6:
            continue
        out[k] = (round(1.0 / g, 6), round(-off / g, 6))
    return out or None


def fit_pair(scene_a: dict, scene_b: dict, bbox=None, method: str = "pif",
             fit_px: int = FIT_PX) -> dict:
    """一次性配对：以 A 为参考，估计 B 的归一化系数"""
    return fit_against(load_ref(scene_a, bbox, fit_px), scene_b, bbox,
                       method, fit_px)
