"""跨期分析统一底座：读取已落盘的 ECO 编码栅格 + 跨期一致性校验

所有三期/四期专题模块都通过本模块获取 codes 数组，避免各自重复读 TIF、
各自实现校验逻辑。设计要点（工程架构专家 P0 裁决）：
  - ECO.tif 存 uint8 类别编码（0=未分类），网格一律从 TIF profile 读取，
    不信 eco_meta.json（后者只含 stats.pixel_km2，无 transform/shape）。
  - lru_cache 以 (路径, mtime, size) 为键，重分类后自动失效，防止脏读。
  - 跨期校验分 BLOCK / WARN 两级，BLOCK 由 API 转 409。
"""
import json
import os
from datetime import datetime

import numpy as np
from functools import lru_cache

from ..config import get_scene
from ..indices.pipeline import results_dir

_ECO_CODES = 7   # 0..6


class EcoAlignmentError(Exception):
    """跨期网格/规则不一致，BLOCK 级别，API 应转 409"""


@lru_cache(maxsize=32)
def _read_tif_cached(path: str, mtime: float, size: int) -> np.ndarray:
    import rasterio as rio
    with rio.open(path) as ds:
        return ds.read(1)


def _read_tif(path: str) -> tuple[np.ndarray, dict]:
    import rasterio as rio
    st = os.stat(path)
    codes = _read_tif_cached(path, st.st_mtime, st.st_size)
    with rio.open(path) as ds:
        prof = {
            "height": ds.height, "width": ds.width,
            "transform": ds.transform,   # 保留 Affine（pixel_km2 依赖 .a/.e，且支持 [i] 索引）
            "crs": str(ds.crs) if ds.crs else None,
            "dtype": ds.dtypes[0], "nodata": ds.nodata,
        }
    return codes.copy(), prof


def _meta_path(scene_id: str) -> str:
    return os.path.join(results_dir(scene_id), "ECO", "eco_meta.json")


def _tif_path(scene_id: str) -> str:
    return os.path.join(results_dir(scene_id), "ECO", "ECO.tif")


def load_meta(scene_id: str) -> dict:
    p = _meta_path(scene_id)
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def has_codes(scene_id: str) -> bool:
    return os.path.isfile(_tif_path(scene_id))


def load_codes(scene_id: str) -> tuple[np.ndarray, dict, dict]:
    """读取单景编码栅格 -> (codes uint8, profile, meta)。未分类请先执行 /api/eco/classify"""
    p = _tif_path(scene_id)
    if not os.path.isfile(p):
        raise EcoAlignmentError(f"场景 {scene_id} 尚无生态分类结果，请先执行单景分类")
    codes, prof = _read_tif(p)
    return codes.astype(np.uint8, copy=False), prof, load_meta(scene_id)


def _doy(date_str: str | None) -> int | None:
    if not date_str:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(str(date_str)[:10], fmt).timetuple().tm_yday
        except (ValueError, TypeError):
            continue
    return None


def check_consistency(items: list[dict]) -> dict:
    """跨期一致性校验。items: [{scene_id, codes, profile, meta}, ...]（按日期排序）

    返回 {level: OK|WARN|BLOCK, reasons:[], warnings:[], pixel_km2, dates, resolutions}
    BLOCK: 规则版本/阈值/pixel_km2/transform/shape 不一致，或日期顺序异常
    WARN : 传感器混用、有效交集<50%、季相相差>30天、min_conf 不同
    """
    reasons, warnings = [], []
    if not items:
        return {"level": "BLOCK", "reasons": ["无有效场景"], "warnings": [],
                "pixel_km2": None, "dates": [], "resolutions": []}

    ref = items[0]
    rp = ref["profile"]
    rm = ref["meta"]
    ref_thr = rm.get("thresholds") or {}
    ref_ver = rm.get("rules_version") or "v1"
    ref_conf = rm.get("min_conf")
    ref_transform = rp["transform"]
    ref_shape = (rp["height"], rp["width"])
    px = abs(float(ref_transform[0]) * float(ref_transform[4])) / 1e6

    dates, resolutions = [], []
    for it in items:
        p, m = it["profile"], it["meta"]
        dates.append(m.get("date") or (get_scene(it["scene_id"]) or {}).get("date"))
        resolutions.append(round(abs(float(p["transform"][0])), 3))
        if (p["height"], p["width"]) != ref_shape:
            reasons.append(f"{it['scene_id']}: 栅格尺寸 {p['height']}x{p['width']} ≠ {ref_shape[0]}x{ref_shape[1]}")
        if tuple(p["transform"]) != tuple(ref_transform):
            reasons.append(f"{it['scene_id']}: 地理变换不一致（不同网格/裁剪范围）")
        px_i = abs(float(p["transform"][0]) * float(p["transform"][4])) / 1e6
        if abs(px_i - px) / max(px, 1e-12) > 1e-6:
            reasons.append(f"{it['scene_id']}: 像元面积 {px_i:.6g} ≠ {px:.6g} km²")
        if (m.get("rules_version") or "v1") != ref_ver:
            reasons.append(f"{it['scene_id']}: 分类规则版本 {m.get('rules_version')} ≠ {ref_ver}")
        if (m.get("thresholds") or {}) != ref_thr:
            reasons.append(f"{it['scene_id']}: 分类阈值快照不一致")
        if m.get("min_conf") != ref_conf:
            warnings.append(f"{it['scene_id']}: 最低置信度 {m.get('min_conf')} ≠ {ref_conf}")
        src = m.get("source") or (get_scene(it["scene_id"]) or {}).get("source")
        ref_src = rm.get("source") or (get_scene(ref["scene_id"]) or {}).get("source")
        if src and ref_src and src != ref_src:
            warnings.append(f"{it['scene_id']}: 传感器 {src} ≠ {ref_src}（跨传感器直接比有伪变化风险）")

    doys = [_doy(d) for d in dates]
    valid_doys = [d for d in doys if d is not None]
    if len(valid_doys) >= 2 and (max(valid_doys) - min(valid_doys)) > 30:
        warnings.append(f"景间季相相差 {max(valid_doys) - min(valid_doys)} 天（>30），可能存在物候伪变化")
    dated = [(d, it["scene_id"]) for d, it in zip(dates, items) if d]
    if dated and dated != sorted(dated):
        reasons.append("场景未按日期升序排列")

    # 有效分类交集比例
    intersection = np.ones(ref["codes"].shape, bool)
    for it in items:
        if it["codes"].shape != ref["codes"].shape:
            continue
        intersection &= (it["codes"] > 0)
    overlap = intersection.sum() / max(ref["codes"].size, 1) * 100
    if overlap < 50:
        warnings.append(f"有效分类交集仅 {overlap:.1f}%（<50%），变化检测可信度低")

    level = "BLOCK" if reasons else ("WARN" if warnings else "OK")
    return {"level": level, "reasons": reasons, "warnings": warnings,
            "pixel_km2": px, "dates": dates, "resolutions": sorted(set(resolutions)),
            "overlap_pct": round(overlap, 2),
            "rules_version": ref_ver}


def load_codes_stack(scene_ids: list[str], *, max_scenes: int = 24,
                     strict: bool = True) -> tuple[np.ndarray, list[dict], dict]:
    """多景编码栅格栈 -> (stack uint8[T,H,W], profiles, quality)

    strict=True 时 BLOCK 抛 EcoAlignmentError；False 时仅记录 quality。
    """
    if not scene_ids:
        raise EcoAlignmentError("请提供场景列表")
    if len(scene_ids) > max_scenes:
        raise EcoAlignmentError(f"一次最多分析 {max_scenes} 景")
    items = []
    missing = []
    for sid in scene_ids:
        if not has_codes(sid):
            missing.append(sid)
            continue
        try:
            codes, prof = _read_tif(_tif_path(sid))
            items.append({"scene_id": sid, "codes": codes.astype(np.uint8, copy=False),
                          "profile": prof, "meta": load_meta(sid)})
        except Exception as e:
            missing.append(f"{sid}({e})")
    # 按日期排序
    def _key(it):
        d = it["meta"].get("date") or (get_scene(it["scene_id"]) or {}).get("date") or ""
        return str(d)
    items.sort(key=_key)
    quality = check_consistency(items)
    quality["missing"] = missing
    quality["ok_ids"] = [it["scene_id"] for it in items]
    if quality["level"] == "BLOCK" and strict:
        raise EcoAlignmentError("；".join(quality["reasons"]))
    if not items:
        return np.zeros((0,), np.uint8), [], quality
    stack = np.stack([it["codes"] for it in items])
    return stack, [it["profile"] for it in items], quality
