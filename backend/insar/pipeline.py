"""InSAR 处理流水线：从一对 SLC 到干涉图 / 相干性 / 解缠相位 / LOS 形变"""
import json
import hashlib
import os
import re
import time

import numpy as np

from ..config import get_results_root, get_scene
from ..indices.utils import downsample_rgb, save_png
from . import coreg, interf, slcio, unwrap

MAX_SIDE_DEFAULT = 2048      # SLC 读入后的最大边长（复均值多视）
ML_TARGET = 560              # 多视后目标边长（解缠与出图的舒适尺寸）
COH_MIN_DISP = 0.35          # 形变统计只统计相干性高于此值的像元


# ---------------- 相位 HSV 循环配色 ----------------
def _hsv_phase_rgb(phase: np.ndarray) -> np.ndarray:
    """缠绕相位 → HSV 循环色（一个 2π 周期转一圈色相）"""
    ph = np.asarray(phase, np.float64)
    # nodata(NaN) 像元先置 0 再转 int，避免 invalid value encountered in cast 告警
    hue = np.nan_to_num(np.clip((ph + np.pi) / (2 * np.pi) % 1.0, 0, 1), nan=0.0) * 6.0
    h, w = ph.shape
    rgb = np.ones((h, w, 3), np.uint8) * 128
    i = np.floor(hue).astype(int) % 6
    f = hue - np.floor(hue)
    p = 0.0
    q = 1 - f
    t = f
    # HSV(s=1, v=1) 六段折线
    r = np.select([i == 0, i == 1, i == 2, i == 3, i == 4, i == 5],
                  [np.ones_like(f), q, np.zeros_like(f), np.zeros_like(f), t, np.ones_like(f)])
    g = np.select([i == 0, i == 1, i == 2, i == 3, i == 4, i == 5],
                  [t, np.ones_like(f), np.ones_like(f), q, np.zeros_like(f), np.zeros_like(f)])
    b = np.select([i == 0, i == 1, i == 2, i == 3, i == 4, i == 5],
                  [np.zeros_like(f), np.zeros_like(f), t, np.ones_like(f), np.ones_like(f), q])
    valid = np.isfinite(ph)
    for k, v in enumerate((r, g, b)):
        band = np.where(valid, (np.nan_to_num(v) * 255), 128)
        rgb[..., k] = band.astype(np.uint8)
    return rgb


def _gray_rgb(v: np.ndarray, vmin=None, vmax=None) -> np.ndarray:
    x = np.asarray(v, np.float64)
    valid = np.isfinite(x)
    if vmin is None:
        vmin = float(np.nanpercentile(x[valid], 2)) if valid.any() else 0.0
    if vmax is None:
        vmax = float(np.nanpercentile(x[valid], 98)) if valid.any() else 1.0
    n = np.clip((np.nan_to_num(x, nan=vmin) - vmin) / max(vmax - vmin, 1e-9), 0, 1)
    g = (n * 255).astype(np.uint8)
    out = np.repeat(g[..., None], 3, axis=2)
    out[~valid] = 128
    return out


def _diverge_rgb(v: np.ndarray, m=None) -> np.ndarray:
    """对称发散色带：蓝(下沉) — 白 — 红(抬升)，形变图用"""
    x = np.asarray(v, np.float64)
    if m is None:
        valid = np.isfinite(x)
        m = float(np.nanpercentile(np.abs(x[valid]), 95)) if valid.any() else 1.0
    m = m if m > 1e-9 else 1.0
    n = np.clip(np.nan_to_num(x, nan=0.0) / m, -1, 1)
    rgb = np.ones(x.shape + (3,), np.uint8) * 128
    valid = np.isfinite(x)
    for k, neg, pos in ((0, 30, 215), (1, 60, 40), (2, 160, 45)):
        band = np.where(n < 0, 255 - (1 + n) * (255 - neg),
                        255 - n * (255 - pos))
        rgb[..., k] = np.where(valid, np.clip(band, 0, 255), 128).astype(np.uint8)
    return rgb


# ---------------- 主流程 ----------------
def _pick_pol(a: dict, b: dict) -> str | None:
    """两景共同极化（优先 HH，其次 VV）"""
    for pol in ("HH", "VV", "HV", "VH"):
        if pol in a and pol in b:
            return pol
    for k in a:
        if k in b:
            return k
    return None


def _to_float(v) -> float | None:
    """数值字段转 float，兼容 '−120.5 m' 这类带单位文本"""
    try:
        return float(v)
    except (TypeError, ValueError):
        nums = re.findall(r"[-+]?\d+\.?\d*(?:[eE][-+]?\d+)?", str(v))
        return float(nums[0]) if nums else None


def _find_bperp(*metas) -> float | None:
    """从主/从元数据（含 xml_fields）里尽力找垂直基线（m）"""
    hints = ("bperp", "perpbaseline", "perpendicularbaseline", "baselineperp")
    for meta in metas:
        if not isinstance(meta, dict):
            continue
        for container in (meta, meta.get("xml_fields") or {}):
            for k, v in container.items():
                key = re.sub(r"[^a-z]", "", str(k).lower())
                if any(h in key for h in hints):
                    val = _to_float(v)
                    if val is not None:
                        return val
    return None


def _orbit_direction(meta: dict) -> str | None:
    """按航向角推断升/降轨（LT-1：约 −170° 升轨，约 +10° 降轨）"""
    heading = None if not isinstance(meta, dict) else meta.get("heading")
    h = _to_float(heading)
    if h is None:
        return None
    if h < 0:
        return "ASCENDING（升轨）"
    if h > 0:
        return "DESCENDING（降轨）"
    return None


def pair_dir_id(master_name: str, slave_name: str) -> str:
    """干涉对结果目录标识：主从景名拼接 + 短哈希。

    LT-1 产品名很长，仅截断会让日期/序号差异落在截断区，
    不同干涉对可能撞名 —— 追加 8 位 md5 保证唯一。
    """
    raw = f"{master_name}__{slave_name}"
    base = re.sub(r"[^0-9A-Za-z_.-]+", "_", raw)[:104]
    return f"{base}_{hashlib.md5(raw.encode('utf-8')).hexdigest()[:8]}"


def pair_phase(master_id: str, slave_id: str, opts: dict | None = None,
               update=None) -> dict:
    """共享内核：两景 SLC → 去趋势前的解缠相位 + 相干性 + 元数据。

    DInSAR（run_pair）与 SBAS（sbas）共用本函数，保证干涉处理链完全一致，
    避免两套代码分叉。返回的 unw/filt/coh 为「未 mask」原始量，valid 为
    重采样有效掩膜；调用方按需做形变换算、去趋势或网络反演。

    进度回调使用 0.05~0.78 区间（DInSAR 后续 0.86~1.0 做形变与出图）；
    SBAS 调用时可包装 update 把该区间映射到单对在整体任务中的进度段。
    """
    update = update or (lambda p, m="": None)
    opts = opts or {}
    max_side = int(opts.get("max_side") or MAX_SIDE_DEFAULT)
    alpha = float(opts.get("filter_alpha") or 0.5)

    master_scene = get_scene(master_id)
    slave_scene = get_scene(slave_id)
    if not master_scene or not slave_scene:
        raise RuntimeError("主/从影像场景不存在，请先导入 LT-1 SLC 产品")
    sar_m, sar_s = master_scene.get("sar") or {}, slave_scene.get("sar") or {}
    pol = _pick_pol(sar_m.get("slc") or {}, sar_s.get("slc") or {})
    if not pol:
        raise RuntimeError("两景没有共同的极化通道，无法干涉")
    p0_m = sar_m["slc"][pol]
    p0_s = sar_s["slc"][pol]

    meta_m = slcio.scene_meta(master_scene.get("root"), master_scene.get("name"))
    meta_s = slcio.scene_meta(slave_scene.get("root"), slave_scene.get("name"))
    lam = float(meta_m.get("wavelength") or 0.2384057)
    inc_deg = float(meta_m.get("incidence") or 35.0)
    bperp = _find_bperp(meta_m, meta_s)
    orbit_dir = _orbit_direction(meta_m) or _orbit_direction(meta_s)
    meta_warnings = list(dict.fromkeys(
        (meta_m.get("warnings") or []) + (meta_s.get("warnings") or [])))
    days = _date_diff(master_scene.get("date"), slave_scene.get("date"))
    is_bist = ("BIST" in str(master_scene.get("name") or "").upper()
               or "BIST" in str(slave_scene.get("name") or "").upper()
               or sar_m.get("mode") == "BIST" or sar_s.get("mode") == "BIST")

    update(0.05, f"读取主影像 SLC（{os.path.basename(p0_m)}）…")
    m_sar, prof = slcio.read_slc(p0_m, max_side=max_side)
    update(0.15, f"读取从影像 SLC（{os.path.basename(p0_s)}）…")
    s_sar, prof_s = slcio.read_slc(p0_s, max_side=max_side)
    m_sar, s_sar = coreg.align_shape(m_sar, s_sar)

    # ---- 1. 复配准 ----
    update(0.25, "幅度互相关估计偏移场…")
    off = coreg.estimate_offsets(np.abs(m_sar), np.abs(s_sar),
                                 win=int(opts.get("coreg_win") or 64),
                                 step=int(opts.get("coreg_step") or 128),
                                 search=int(opts.get("coreg_search") or 6))
    if not off["ok"]:
        raise RuntimeError("互相关配准失败：影像重叠区纹理不足或重叠过少，"
                           "请确认两景覆盖同一区域")
    poly_r, poly_c = coreg.fit_polynomial(off)
    update(0.4, f"重采样从影像（整偏移 az/rg ≈ {off['mean'][0]:+.1f}/{off['mean'][1]:+.1f} px）…")
    s_reg, resample_valid = coreg.resample(s_sar, poly_r, poly_c,
                                           return_mask=True)
    resid = float(np.mean(np.abs(off["drow"] - poly_r(off["rows"], off["cols"])))
                  + np.mean(np.abs(off["dcol"] - poly_c(off["rows"], off["cols"])))
                  ) if off["rows"].size else 0.0

    # ---- 2. 干涉图 + 多视 + 相干性 ----
    update(0.5, "生成干涉图与相干性…")
    intf = interf.interferogram(m_sar, s_reg)
    h, w = intf.shape
    looks = max(1, int(np.ceil(max(h, w) / ML_TARGET)))
    ml_intf = interf.multilook(intf, looks, looks)
    ml_m = interf.multilook(m_sar, looks, looks)
    ml_s = interf.multilook(s_reg, looks, looks)
    phase = np.angle(ml_intf).astype(np.float32)
    coh = interf.coherence(ml_m, ml_s, looks=looks)

    # 重采样边界零填充像元 mask 降到多视分辨率（写 nodata 用）
    vh, vw = ml_intf.shape
    valid_ml = (resample_valid[:vh * looks, :vw * looks]
                .reshape(vh, looks, vw, looks).mean(axis=(1, 3)) >= 0.5)

    # ---- 3. Goldstein 滤波 ----
    update(0.65, "Goldstein 相位滤波…")
    filt = interf.goldstein(phase, alpha=alpha, win=32, coh=coh, step=16)

    # ---- 4. 解缠 ----
    update(0.78, "最小二乘相位解缠…")
    unw = unwrap.unwrap_ls(filt)

    _thr = opts.get("residue_threshold")
    quality = unwrap.quality_gate(
        filt, threshold=float(_thr) if _thr is not None else 0.002)

    # 多视后数组边长缩小 looks 倍，GeoTIFF 必须同步放大像元尺寸，
    # 否则成果地理范围缩小 looks 倍（定位错误）。用原始 transform 的
    # a/e 直接乘 looks，并平移半个原始像元使窗口中心对齐。
    from rasterio.transform import Affine
    t0 = prof.get("transform")
    ml_transform = None
    if t0 is not None:
        ml_transform = Affine(t0.a * looks, t0.b * looks,
                              t0.c + t0.a * (looks - 1) / 2.0,
                              t0.d * looks, t0.e * looks,
                              t0.f + t0.e * (looks - 1) / 2.0)
    prof_ml = dict(prof)
    prof_ml["transform"] = ml_transform
    prof_ml["width"], prof_ml["height"] = ml_intf.shape[1], ml_intf.shape[0]

    return {
        "master_scene": master_scene, "slave_scene": slave_scene,
        "sar_m": sar_m, "sar_s": sar_s, "pol": pol,
        "lam": lam, "inc_deg": inc_deg, "bperp": bperp,
        "orbit_dir": orbit_dir, "meta_warnings": meta_warnings,
        "days": days, "is_bist": is_bist,
        "unw": unw, "filt": filt, "coh": coh, "valid": valid_ml,
        "ml_intf": ml_intf, "ml_m": ml_m, "ml_s": ml_s,
        "prof": prof_ml, "prof_orig": prof,
        "looks": looks, "off": off, "resid": resid, "quality": quality,
    }


def run_pair(master_id: str, slave_id: str, opts: dict | None = None,
             update=None) -> dict:
    """DInSAR 路线主流程：一对 SLC → 干涉图 / 相干性 / 解缠相位 / LOS 形变 / 报告

    干涉处理链（读取→配准→干涉→多视→滤波→解缠）复用共享内核 pair_phase()，
    本函数只负责 DInSAR 专属的形变换算、去趋势、出图与报告。
    """
    update = update or (lambda p, m="": None)
    opts = opts or {}
    alpha = float(opts.get("filter_alpha") or 0.5)
    coh_min = float(opts.get("coh_min") or COH_MIN_DISP)
    _detrend_opt = opts.get("detrend")
    flat_removal = True if _detrend_opt is None else bool(_detrend_opt)

    # ---- 共享内核：两景 SLC → 解缠相位 + 相干性 ----
    ph = pair_phase(master_id, slave_id, opts, update)
    master_scene = ph["master_scene"]
    slave_scene = ph["slave_scene"]
    sar_m, sar_s = ph["sar_m"], ph["sar_s"]
    pol = ph["pol"]
    lam = ph["lam"]
    inc_deg = ph["inc_deg"]
    bperp = ph["bperp"]
    orbit_dir = ph["orbit_dir"]
    meta_warnings = ph["meta_warnings"]
    days = ph["days"]
    is_bist = ph["is_bist"]
    unw = ph["unw"]
    filt = ph["filt"]
    coh = ph["coh"]
    valid_ml = ph["valid"]
    ml_intf = ph["ml_intf"]
    ml_m = ph["ml_m"]
    prof = ph["prof"]
    looks = ph["looks"]
    off = ph["off"]
    resid = ph["resid"]
    quality = ph["quality"]
    n_res = quality["residues"]

    # ---- 5. 形变 ----
    update(0.86, "LOS 形变换算与统计…")
    disp = (lam / (4 * np.pi)) * unw           # m（含地形/轨道相位贡献）
    disp_mm = disp * 1000.0
    trend, trend_coef = None, None
    detrend_applied = False
    disp_dt_mm = disp_mm
    if flat_removal:
        good = coh >= max(coh_min - 0.1, 0.2)
        if good.sum() > 200:
            # 只移除一次平面（轨道误差 / 平地残余的缓变分量）。
            # 二次面会把大范围形变（如沉降碗）的低阶分量一起吸走，故不采用。
            trend, trend_coef = unwrap.fit_surface(disp_mm, mask=good, order=1)
            disp_dt_mm = (disp_mm - trend).astype(np.float32)
            detrend_applied = True

    valid = np.isfinite(disp_mm) & (coh >= coh_min)
    disp_stats = {}
    if valid.any():
        v = disp_dt_mm[valid]
        disp_stats = {"min_mm": round(float(v.min()), 2),
                      "max_mm": round(float(v.max()), 2),
                      "mean_mm": round(float(v.mean()), 2),
                      "p95_abs_mm": round(float(np.percentile(np.abs(v), 95)), 2),
                      "valid_px": int(valid.sum()),
                      "coh_min": coh_min}
    coh_stats = {"mean": round(float(np.nanmean(coh)), 3),
                 "p50": round(float(np.nanpercentile(coh, 50)), 3),
                 "high_pct": round(float((coh >= 0.5).mean() * 100), 1)}
    # quality / n_res 已由共享内核 pair_phase 计算（单一真相源）

    # 垂直向投影（附加产品，不替换 LOS）：d_vert = d_los / cos(入射角)
    # 仅为几何近似：假设形变沿垂直向、忽略水平分量；近垂直入射时投影病态。
    cos_inc = float(np.cos(np.deg2rad(inc_deg)))
    vertical_ok = abs(cos_inc) >= 0.2
    if vertical_ok:
        disp_vert_mm = (disp_dt_mm / cos_inc).astype(np.float32)
    else:
        disp_vert_mm = np.full_like(disp_dt_mm, np.nan)

    # ---- 6. 输出 ----
    pair_id = pair_dir_id(master_scene["name"], slave_scene["name"])
    out_dir = os.path.join(get_results_root(), f"INSAR_{pair_id}")
    os.makedirs(out_dir, exist_ok=True)
    update(0.92, "写出 GeoTIFF 与预览图…")
    profile = {"width": ml_intf.shape[1], "height": ml_intf.shape[0],
               "transform": prof.get("transform"),
               "crs": prof.get("crs"), "nodata": float("nan")}
    # 重采样零填充边界写 nodata（NaN），避免被误当有效形变
    filt = _mask_invalid(filt, valid_ml)
    unw = _mask_invalid(unw, valid_ml)
    coh = _mask_invalid(coh, valid_ml)
    disp_dt_mm = _mask_invalid(disp_dt_mm, valid_ml)
    disp_vert_mm = _mask_invalid(disp_vert_mm, valid_ml)
    _save_arr(filt, out_dir, "phase_filtered.tif", profile)
    _save_arr(unw, out_dir, "phase_unwrapped.tif", profile)
    _save_arr(coh, out_dir, "coherence.tif", profile)
    _save_arr(disp_dt_mm, out_dir, "los_displacement_mm.tif", profile)
    _save_arr(disp_vert_mm, out_dir, "vertical_displacement_mm.tif", profile)
    save_png(downsample_rgb(_hsv_phase_rgb(filt), 1200),
             os.path.join(out_dir, "phase_preview.png"))
    save_png(downsample_rgb(_gray_rgb(coh, 0, 1), 1200),
             os.path.join(out_dir, "coherence_preview.png"))
    save_png(downsample_rgb(_diverge_rgb(disp_dt_mm), 1200),
             os.path.join(out_dir, "displacement_preview.png"))
    save_png(downsample_rgb(_diverge_rgb(disp_vert_mm), 1200),
             os.path.join(out_dir, "vertical_displacement_preview.png"))
    save_png(downsample_rgb(_gray_rgb(np.abs(ml_m) ** 0.25), 1200),
             os.path.join(out_dir, "amplitude_preview.png"))

    notes = [
        "符号约定：LOS 形变 = λ/(4π)·φ_解缠（φ = φ_主 − φ_从），"
        "正值=沿视线靠近卫星（抬升），负值=远离（沉降）；本图为 LOS 向、"
        "未投影垂直向，垂直向分量另见 vertical_displacement_mm.tif（= d_los/cos 入射角）",
        "本链路未做地形相位扣除（需外部 DEM 与精密轨道）：结果含地形与轨道贡献，"
        "仅一次平面去趋势后的快视级判读；毫米级定量请结合外部 DEM 两轨差分",
        "只移除一次平面以避免吸走形变信号：大范围形变（沉降漏斗/区域隆升）的低阶"
        "分量仍可能被部分吸收，解读此类信号请交叉核对未去趋势结果或引入外部轨道/DEM",
        "解缠采用最小二乘法，对残差点平滑过渡；生产级精度建议 SNAPHU 精解缠",
    ]
    if is_bist:
        notes.append("本对为 LT-1 双星伴飞（BIST）短基线对：空间去相关与地形相位更弱，"
                     "建议优先用于形变判读；本链路仍未扣地形相位，仅做快视级解释")
    for w in meta_warnings:
        notes.append("元数据告警：" + w)
    if quality["low_confidence"]:
        notes.append("解缠质量提示：残差点密度 %.3f‰ 超过阈值 %.3f‰，"
                     "low_confidence=true，建议 SNAPHU 精解缠" % (
                         quality["density"] * 1000, quality["threshold"] * 1000))

    report = {
        "pair_id": f"INSAR_{pair_id}",
        "master": {"scene_id": master_id, "name": master_scene.get("name"),
                   "date": master_scene.get("date"), "pol": pol,
                   "beam": sar_m.get("beam"), "mode": sar_m.get("mode")},
        "slave": {"scene_id": slave_id, "name": slave_scene.get("name"),
                  "date": slave_scene.get("date"), "pol": pol,
                  "beam": sar_s.get("beam"), "mode": sar_s.get("mode")},
        "wavelength_m": round(lam, 6),
        "incidence_deg": round(inc_deg, 2),
        "bperp": bperp,
        "orbit_direction": orbit_dir,
        "detrend_applied": detrend_applied,
        "trend_coef": ([round(float(c), 6) for c in trend_coef]
                       if trend_coef is not None else None),
        "sign_convention": ("LOS 向：正值=靠近卫星（抬升），负值=远离（沉降）；"
                            "未投影垂直向，垂直向分量见 vertical_displacement_mm.tif"),
        "vertical": {"method": "d_vert = d_los / cos(incidence_deg)",
                     "incidence_deg": round(inc_deg, 2),
                     "cos_incidence": round(cos_inc, 4),
                     "applied": bool(vertical_ok),
                     "file": "vertical_displacement_mm.tif",
                     "note": "几何投影近似：假设形变沿垂直向、忽略水平分量"},
        "metadata_warnings": meta_warnings,
        "looks": {"rg": looks, "az": looks},
        "coreg": {"mean_drow": round(off["mean"][0], 2),
                  "mean_dcol": round(off["mean"][1], 2),
                  "n_patches": int(off["rows"].size),
                  "ncc_median": round(float(np.median(off["ncc"])) if off["rows"].size else 0.0, 3),
                  "residual_px": round(resid, 3)},
        "filter": {"type": "Goldstein", "alpha": alpha, "win": 32},
        "unwrap": {"method": "最小二乘（DCT，Ghiglia & Romero 1994）",
                   "residues": n_res,
                   "residue_density": quality["density"],
                   "residue_threshold": quality["threshold"],
                   "low_confidence": quality["low_confidence"],
                   "suggestion": quality["suggestion"]},
        "coherence": coh_stats,
        "displacement": disp_stats,
        "temporal_baseline_days": days,
        "temporal_baseline": {"days": days, "unit": "day",
                              "master": master_scene.get("date"),
                              "slave": slave_scene.get("date")},
        "outputs": {"dir": out_dir,
                    "phase": "phase_filtered.tif",
                    "unwrapped": "phase_unwrapped.tif",
                    "coherence": "coherence.tif",
                    "displacement": "los_displacement_mm.tif",
                    "vertical_displacement": "vertical_displacement_mm.tif",
                    "previews": ["phase_preview.png", "coherence_preview.png",
                                 "displacement_preview.png",
                                 "vertical_displacement_preview.png",
                                 "amplitude_preview.png"]},
        "notes": notes,
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    update(1.0, "InSAR 处理完成")
    return report


def _mask_invalid(arr: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """把无效像元（重采样零填充边界）置 NaN，配合 nodata 一起写出"""
    a = np.asarray(arr, np.float32).copy()
    a[~valid] = np.nan
    return a


def _save_arr(arr: np.ndarray, out_dir: str, name: str, profile: dict) -> str:
    import rasterio
    path = os.path.join(out_dir, name)
    a = np.asarray(arr, np.float32)
    nodata = profile.get("nodata")
    if nodata is not None:
        nodata = (float(np.real(nodata)) if np.iscomplexobj(nodata)
                  else float(nodata))
    prof = {"driver": "GTiff", "width": a.shape[1], "height": a.shape[0],
            "count": 1, "dtype": "float32", "nodata": nodata}
    if profile.get("crs"):
        prof["crs"] = profile["crs"]
    if profile.get("transform") is not None:
        prof["transform"] = profile["transform"]
    with rasterio.open(path, "w", **prof) as dst:
        dst.write(a, 1)
    return path


def _date_diff(d1, d2) -> int | None:
    import datetime as dt
    try:
        a = dt.date.fromisoformat(str(d1)[:10])
        b = dt.date.fromisoformat(str(d2)[:10])
        return abs((b - a).days)
    except Exception:
        return None


def list_sar_scenes() -> list:
    """所有 SAR 场景（含元数据与可干涉性标记）"""
    from ..config import load_scenes
    out = []
    for s in load_scenes():
        sar = s.get("sar")
        if not sar:
            continue
        meta = slcio.scene_meta(s.get("root"), s.get("name"))
        out.append({
            "scene_id": s["scene_id"], "name": s.get("name") or s["scene_id"],
            "date": s.get("date"), "satellite": meta.get("satellite"),
            "mode": meta.get("mode") or sar.get("mode"),
            "beam": meta.get("beam") or sar.get("beam"),
            "pol": list((sar.get("slc") or {}).keys()),
            "lon": meta.get("lon"), "lat": meta.get("lat"),
            "product_type": meta.get("product_type") or sar.get("product_type"),
            "kind": "sar",
        })
    return out


def suggest_pairs(limit: int = 50) -> list:
    """按「同卫星/同波束/同极化、时间基线短」自动推荐干涉对"""
    scenes = list_sar_scenes()
    pairs = []
    for i, a in enumerate(scenes):
        for b in scenes[i + 1:]:
            if a["beam"] and b["beam"] and a["beam"] != b["beam"]:
                continue
            if not set(a["pol"]) & set(b["pol"]):
                continue
            days = _date_diff(a["date"], b["date"])
            if days is None:
                continue
            bist = (a.get("mode") == "BIST" and b.get("mode") == "BIST"
                    and a.get("satellite") != b.get("satellite") and days <= 2)
            pairs.append({
                "master": a, "slave": b, "days": days,
                "bistatic": bool(bist),
                "score": (0 if bist else days) + (0 if a.get("beam") == b.get("beam") else 30),
            })
    pairs.sort(key=lambda p: p["score"])
    return pairs[:limit]
