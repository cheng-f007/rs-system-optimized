"""检索结果空间覆盖度计算（/api/search 与定时任务共用）

优先用影像 footprint 多边形与边界矩形求交（shapely，精确到不规则景边缘）；
无 footprint 时退化为矩形近似。面积均在经纬度平面近似，AOI 尺寸远小于
景范围时纬度变形对比值影响可忽略。
"""

from __future__ import annotations

try:
    from shapely.geometry import shape as _shape, box as _box
    from shapely.ops import unary_union as _uunion  # noqa: F401  仅探测可用性
    _HAS_SHAPELY = True
except ImportError:                     # pragma: no cover - shapely 缺失时降级
    _HAS_SHAPELY = False


def _footprint_geom(footprint) -> object | None:
    """footprint -> shapely geometry；支持 GeoJSON geometry / ring 坐标"""
    if not _HAS_SHAPELY or not footprint:
        return None
    try:
        if isinstance(footprint, dict) and footprint.get("type"):
            return _shape(footprint)
        if isinstance(footprint, (list, tuple)):     # [[lon, lat], ...] 外环
            ring = [c for c in footprint if isinstance(c, (list, tuple))
                    and len(c) >= 2]
            if len(ring) >= 3:
                from shapely.geometry import Polygon
                return Polygon(ring)
    except Exception:
        return None
    return None


def coverage_pct(bounds: dict | None, bbox: list | tuple,
                 footprint=None) -> float | None:
    """影像对边界 bbox 的覆盖度（%）

    - 有 footprint 多边形：footprint ∩ bbox 面积 / bbox 面积
    - 否则按 bounds 矩形近似
    - 两者都没有：返回 None（不参与过滤，前端显示「未知」）
    """
    try:
        if not bbox or len(bbox) != 4:
            return None
        x1, y1, x2, y2 = [float(v) for v in bbox]
        if x2 <= x1 or y2 <= y1:
            return None
        area_aoi = (x2 - x1) * (y2 - y1)
        fp = _footprint_geom(footprint)
        if fp is not None:
            inter = fp.intersection(_box(x1, y1, x2, y2))
            if inter.is_empty:
                return 0.0
            return round(inter.area / area_aoi * 100, 1)
        if not bounds:
            return None
        bx1 = max(x1, float(bounds["west"]))
        by1 = max(y1, float(bounds["south"]))
        bx2 = min(x2, float(bounds["east"]))
        by2 = min(y2, float(bounds["north"]))
        if bx2 <= bx1 or by2 <= by1:
            return 0.0
        return round((bx2 - bx1) * (by2 - by1) / area_aoi * 100, 1)
    except Exception:
        return None


def filter_by_coverage(items: list, bbox: list | tuple,
                       min_coverage: float) -> tuple[list, int]:
    """按最低覆盖度过滤检索结果，返回 (保留列表, 剔除条数)

    coverage 为 None（影像无范围信息）时不剔除，由前端显示「未知」。
    """
    kept, removed = [], 0
    for it in items:
        cov = coverage_pct(it.get("bounds"), bbox, it.get("footprint"))
        it["coverage"] = cov
        if cov is None or cov + 1e-6 >= float(min_coverage):
            kept.append(it)
        else:
            removed += 1
    return kept, removed
