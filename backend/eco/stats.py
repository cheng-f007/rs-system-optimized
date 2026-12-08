"""生态系统面积统计、格局基线指标与植被长势动态"""
import os
from datetime import datetime

import numpy as np

from .rules import ECO_CLASSES


def pixel_km2(profile: dict) -> float:
    t = profile["transform"]
    return abs(float(t.a) * float(t.e)) / 1e6


def area_stats(codes: np.ndarray, profile: dict) -> dict:
    """分类面积统计：分母仅为有效分类像元（0=无效不计入），给出校验和。"""
    px = pixel_km2(profile)
    valid = codes > 0
    total_valid = int(valid.sum())
    classes = []
    for code in sorted(ECO_CLASSES):
        if code == 0:
            continue
        n = int((codes == code).sum())
        classes.append({"code": code, "label": ECO_CLASSES[code],
                        "pixels": n, "area_km2": round(n * px, 4),
                        "pct": round(n / max(total_valid, 1) * 100, 2)})
    return {
        "classes": classes,
        "valid_pixels": total_valid,
        "invalid_pixels": int(codes.size - total_valid),
        "valid_pct": round(total_valid / max(codes.size, 1) * 100, 2),
        "valid_area_km2": round(total_valid * px, 4),
        "pixel_km2": px,
        "pct_sum": round(sum(c["pct"] for c in classes), 2),
        "check": "分母=有效分类面积；未分类/云/NoData 不计入"
    }


def landscape_baseline(codes: np.ndarray, profile: dict) -> dict:
    """格局基线指标（numpy 4 邻域）：NP 斑块数、LPI 最大斑块占比、SHDI 多样性。"""
    from scipy import ndimage
    valid = codes > 0
    total = int(valid.sum())
    if not total:
        return {"np": 0, "lpi": 0.0, "shdi": 0.0, "note": "无有效像元"}
    struct = ndimage.generate_binary_structure(2, 1)   # 4 邻域
    np_count = 0
    largest = 0
    for code in sorted(set(codes[valid].tolist())):
        lab, n = ndimage.label(codes == code, structure=struct)
        np_count += n
        if n:
            sizes = np.bincount(lab.ravel())[1:]
            largest = max(largest, int(sizes.max()))
    p = np.array([c["pct"] for c in area_stats(codes, profile)["classes"]])
    p = p[p > 0] / 100.0
    shdi = float(-np.sum(p * np.log(p))) if p.size else 0.0
    return {"np": np_count, "lpi": round(largest / total * 100, 2),
            "shdi": round(shdi, 4),
            "note": "4 邻域连通；仅有效分类区；跨期需同分辨率同网格"}


def growth_series(scene_ids: list, scene_lookup, codes_lookup,
                  bbox=None, clip=None, base_idx: str = "NDVI") -> dict:
    """植被长势动态：逐景全域 NDVI 均值 + 相对区域基线距平 + Mann-Kendall 趋势

    codes_lookup: scene_id -> 分类编码栅格（生态系统掩膜）
    base_idx: 用于距平的指数（NDVI/EVI）
    """
    from ..indices.pipeline import compute_array
    from scipy.stats import kendalltau
    ordered = []
    for sid in scene_ids:
        sc = scene_lookup(sid)
        if sc:
            ordered.append((sc.get("date") or "", sid, sc))
    ordered.sort()
    records = []
    for date, sid, sc in ordered:
        rec = {"scene_id": sid, "date": date}
        try:
            arr, _ = compute_array(sid, base_idx, bbox, None, None, None, clip)
            codes = codes_lookup.get(sid)
            mask = np.isfinite(arr) & (codes > 0) if codes is not None else np.isfinite(arr)
            v = arr[mask]
            rec["mean"] = round(float(v.mean()), 4) if v.size else None
            rec["p50"] = round(float(np.median(v)), 4) if v.size else None
            rec["valid_pct"] = round(mask.sum() / arr.size * 100, 1)
        except Exception as e:
            rec["error"] = str(e)
        records.append(rec)
    def _rnd(v, n=4):
        """round 后过滤 NaN/Inf，保证结果可 JSON 序列化"""
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return round(f, n) if np.isfinite(f) else None

    ok = [r for r in records if r.get("mean") is not None]
    if len(ok) >= 2:
        vals = [r["mean"] for r in ok]
        base = float(np.mean(vals))
        for r in ok:
            r["anomaly"] = _rnd(r["mean"] - base)   # 相对区域基线距平
        x = np.arange(len(vals))
        tau, p = kendalltau(x, vals)
        if np.isfinite(tau) and np.isfinite(p):
            rec_trend = {"tau": _rnd(tau), "p": _rnd(p),
                         "direction": ("上升" if tau > 0 else "下降" if tau < 0
                                       else "平稳"),
                         "significant": bool(p < 0.05)}
        else:
            # 常量序列（NDVI 完全相同）时 kendalltau 无定义，避免返回 NaN
            rec_trend = {"tau": None, "p": None, "direction": "平稳",
                         "significant": False,
                         "note": "序列值无变化，趋势检验无定义"}
    else:
        rec_trend = {}
    return {"summary": {"n": len(ok), "index": base_idx, "trend": rec_trend,
                        "note": "无气象数据：以全域同期均值为区域基线做距平；"
                                "可反映气候波动，非退化归因；同传感器同期对比"},
            "records": records}


def write_eco_csv(path: str, header: list, rows: list) -> str:
    import csv
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return path
