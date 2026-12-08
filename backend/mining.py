"""矿山环境监测专题产品：尾矿库/积水面积时序、采坑裸土分级、排土场/复垦变化检测

三个专题均复用指数流水线（compute_array，含云掩膜/边界裁剪/反射率定标），
输出面积统计（km²）与 CSV 报表，面向矿山年度考核与动态巡查。
"""
import csv
import os
from datetime import datetime

import numpy as np

from .config import get_results_root
from .indices.pipeline import compute_array


def pixel_km2(profile: dict) -> float:
    """单个像元的实地面积（km²）"""
    t = profile["transform"]
    return abs(float(t.a) * float(t.e)) / 1e6


def _mining_dir() -> str:
    d = os.path.join(get_results_root(), "mining")
    os.makedirs(d, exist_ok=True)
    return d


def _write_csv(path: str, header: list, rows: list) -> str:
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return path


def _intersects_bbox(bbox, clip_bbox):
    """矩形求交（app 层已做过一次，这里兜底防御）"""
    if not clip_bbox:
        return bbox
    if not bbox:
        return tuple(clip_bbox)
    x1, y1 = max(bbox[0], clip_bbox[0]), max(bbox[1], clip_bbox[1])
    x2, y2 = min(bbox[2], clip_bbox[2]), min(bbox[3], clip_bbox[3])
    return (x1, y1, x2, y2) if x1 < x2 and y1 < y2 else None


# ---------------- 1. 尾矿库 / 沉陷积水面积时序 ----------------

def tailings_series(scene_ids: list, scene_lookup, bbox, clip,
                    water_th: float = 0.0, formula: str = "mndwi") -> dict:
    """逐景 MNDWI/NDWI 水体像元面积序列 + 趋势摘要 + CSV 报表

    scene_lookup: scene_id -> scene dict（取日期），由 app 层传入。
    """
    params = {"formula": formula, "water_th": water_th}
    ordered = []
    for sid in scene_ids:
        sc = scene_lookup(sid)
        if sc:
            ordered.append((sc.get("date") or "", sid, sc))
    ordered.sort()
    px = None
    records = []
    for date, sid, sc in ordered:
        rec = {"scene_id": sid, "date": date or sid}
        try:
            arr, prof = compute_array(sid, "NDWI", bbox, params=params,
                                      clip=clip)
            px = pixel_km2(prof)
            ok = np.isfinite(arr)
            valid = int(ok.sum())
            if not valid:
                rec["error"] = "无有效像元（云掩膜或范围无数据）"
                records.append(rec)
                continue
            water = int((ok & (arr > water_th)).sum())
            rec["area_km2"] = round(water * px, 4)
            rec["valid_pct"] = round(valid / max(int(prof.get("_total_px")
                                                     or valid), 1) * 100, 1)
            if (prof.get("_cloud_pct") or 0) >= 50:
                rec["quality_warning"] = (f"云/无效掩膜 {prof['_cloud_pct']}%"
                                          "（≥50%），水体面积可靠性低")
            elif rec["valid_pct"] < 40:
                rec["quality_warning"] = (f"有效像元仅 {rec['valid_pct']}%，"
                                          "水体面积可靠性低")
        except Exception as e:
            rec["error"] = str(e)
        records.append(rec)

    ok_recs = [r for r in records if "area_km2" in r]
    summary = {"n_total": len(records), "n_valid": len(ok_recs),
               "pixel_km2": round(px, 8) if px else None,
               "water_th": water_th, "formula": formula.upper()}
    if len(ok_recs) >= 1:
        areas = [r["area_km2"] for r in ok_recs]
        imax = int(np.argmax(areas))
        imin = int(np.argmin(areas))
        summary.update({
            "max": {"date": ok_recs[imax]["date"], "area_km2": areas[imax]},
            "min": {"date": ok_recs[imin]["date"], "area_km2": areas[imin]},
        })
    if len(ok_recs) >= 2:
        d = areas[-1] - areas[0]
        pct = (d / areas[0] * 100) if areas[0] > 1e-9 else None
        summary["change"] = {
            "first": {"date": ok_recs[0]["date"], "area_km2": areas[0]},
            "last": {"date": ok_recs[-1]["date"], "area_km2": areas[-1]},
            "delta_km2": round(d, 4),
            "delta_pct": round(pct, 1) if pct is not None else None,
            "direction": "扩张" if d > 0 else ("收缩" if d < 0 else "持平"),
        }
    # 固定文件名覆盖：原时间戳命名每次调用都新增一份，长期无限累积占满磁盘。
    # 历史版本由 data/history.json 的参数快照负责重放，无需保留逐次 CSV。
    csv_path = _write_csv(
        os.path.join(_mining_dir(), "tailings_latest.csv"),
        ["日期", "场景ID", "水体面积_km2", "有效像元_%", "质量提示"],
        [[r["date"], r["scene_id"], r.get("area_km2", ""),
          r.get("valid_pct", ""), r.get("error") or r.get("quality_warning", "")]
         for r in records])
    summary["csv"] = csv_path
    return {"summary": summary, "records": records}


# ---------------- 2. 采坑/排土场裸土分级 ----------------

BARE_DEFAULT = [-0.1, 0.1, 0.3]
BARE_LABELS = ["植被/水体覆盖为主（BSI<-0.1）", "轻度裸露（-0.1~0.1）",
               "中度裸露（0.1~0.3）", "重度裸露/采坑面（>0.3）"]


def bare_grade(scene_id: str, bbox, clip, breaks=None) -> dict:
    """单景 BSI 裸土分级面积表（km²），用于采坑/排土场暴露程度评估"""
    brks = [float(b) for b in breaks] if breaks else list(BARE_DEFAULT)
    arr, prof = compute_array(scene_id, "BSI", bbox, clip=clip)
    ok = np.isfinite(arr)
    px = pixel_km2(prof)
    total_px = int(prof.get("_total_px") or ok.sum())
    vals = arr[ok]
    idx = np.digitize(vals, brks)
    classes = []
    for i, lab in enumerate(BARE_LABELS):
        n = int((idx == i).sum())
        classes.append({"label": lab, "pixels": n,
                        "area_km2": round(n * px, 4),
                        "pct": round(n / max(len(vals), 1) * 100, 1)})
    sev = sum(c["pixels"] for c in classes[2:])   # 中度+重度
    csv_path = _write_csv(
        os.path.join(_mining_dir(),
                     f"bare_{scene_id[:24]}_{datetime.now():%Y%m%d_%H%M%S}.csv"),
        ["分级", "像元数", "面积_km2", "占比_%"],
        [[c["label"], c["pixels"], c["area_km2"], c["pct"]] for c in classes])
    return {
        "scene_id": scene_id,
        "breaks": brks,
        "pixel_km2": round(px, 8),
        "valid_pct": round(ok.sum() / max(total_px, 1) * 100, 1),
        "classes": classes,
        "severe_pct": classes[2]["pct"] + classes[3]["pct"],
        "note": ("中重度裸露合计 %.1f%%；>0.3 一般对应新鲜采掘面/排土场坡面，"
                 "结合影像目视核实边界" % (classes[2]["pct"] + classes[3]["pct"]))
                 if ok.any() else "无有效像元",
        "csv": csv_path,
    }


# ---------------- 3. 排土场变化 / 复垦改善检测 ----------------

def dump_change(scene_a: str, scene_b: str, bbox, clip, th: float = 0.03,
                cross_check: bool = True) -> dict:
    """两期 BSI 差值变化检测，NDVI 差值交叉验证

    扩张 = 裸土度上升且植被未同步上升（新排弃/新采掘）
    复垦 = 裸土度下降且植被未同步下降（复垦绿化或植被自然恢复）
    """
    bsi_a, prof = compute_array(scene_a, "BSI", bbox, clip=clip)
    bsi_b, prof_b = compute_array(scene_b, "BSI", bbox, clip=clip)
    if bsi_a.shape != bsi_b.shape:
        raise RuntimeError("两期网格不一致，请确认空间范围/边界相同")
    ndvi_a = ndvi_b = None
    if cross_check:
        try:
            ndvi_a, _ = compute_array(scene_a, "NDVI", bbox, clip=clip)
            ndvi_b, _ = compute_array(scene_b, "NDVI", bbox, clip=clip)
        except Exception:
            ndvi_a = ndvi_b = None     # 交叉验证失败退化为纯 BSI 差值

    d_bsi = bsi_b - bsi_a
    d_ndvi = None
    if (ndvi_a is not None and ndvi_a.shape == ndvi_b.shape
            and ndvi_a.shape == bsi_a.shape):
        d_ndvi = ndvi_b - ndvi_a
    ok = np.isfinite(d_bsi)
    if d_ndvi is not None:
        ok &= np.isfinite(d_ndvi)
    px = pixel_km2(prof_b)
    total_px = int(prof_b.get("_total_px") or ok.sum())

    expand = ok & (d_bsi > th)
    reclaim = ok & (d_bsi < -th)
    if d_ndvi is not None:
        expand &= ~(d_ndvi > 0.02)      # 植被同步上升多为季相差异，非扩张
        reclaim &= ~(d_ndvi < -0.02)    # 植被同步下降可能是采掘扰动的裸土增加
    stable = ok & ~expand & ~reclaim
    nv = int(ok.sum())

    def blk(mask, label):
        n = int(mask.sum())
        return {"label": label, "pixels": n,
                "area_km2": round(n * px, 4),
                "pct": round(n / max(nv, 1) * 100, 1)}

    classes = [blk(expand, "扰动扩张（裸土上升，疑似新采掘/新排弃）"),
               blk(stable, "稳定（变化在阈值内）"),
               blk(reclaim, "复垦改善（裸土下降，植被未下降）")]
    warns = []
    if scene_a[:5] != scene_b[:5]:
        warns.append("两期为不同传感器（如 LC08/LC09），反射率存在系统偏移，"
                     "扩张/复垦占比可能偏大；建议同一传感器取两期，"
                     "或先用「两期差值 + PIF 归一化」核对")
    if nv < total_px * 0.4:
        warns.append(f"有效像元仅 {nv / max(total_px, 1) * 100:.1f}%，"
                     "变化面积可靠性低（云掩膜影响）")
    csv_path = _write_csv(
        os.path.join(_mining_dir(),
                     f"dump_{datetime.now():%Y%m%d_%H%M%S}.csv"),
        ["类别", "像元数", "面积_km2", "占比_%"],
        [[c["label"], c["pixels"], c["area_km2"], c["pct"]] for c in classes])
    return {
        "scene_a": scene_a, "scene_b": scene_b,
        "threshold": th, "cross_check": bool(d_ndvi is not None),
        "pixel_km2": round(px, 8),
        "valid_pct": round(nv / max(total_px, 1) * 100, 1),
        "classes": classes,
        "warnings": warns,
        "note": ("BSI 差值阈值 %.3f%s；季相造成的植被同步升降已排除"
                 % (th, "，NDVI 交叉验证已启用" if d_ndvi is not None
                    else "，NDVI 交叉验证不可用（缺波段/失败）")),
        "csv": csv_path,
    }
