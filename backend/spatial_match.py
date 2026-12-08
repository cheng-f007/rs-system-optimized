"""SHP 要素 × 检索边界 的空间匹配（/api/spatial-match）

前端用 shpjs 把用户上传的 SHP/ZIP 转成 GeoJSON 后提交（服务端不解析二进制 SHP，
避免新增 pyshp 依赖与解压放大/路径穿越风险，沿用「SHP 前端转换、接口只收几何」
的既有约定）。本模块只做纯几何计算：

- 覆盖度双基准：
    feature  （默认）= area(要素 ∩ 边界) / area(要素) —— 要素有多少落进边界
    boundary          = area(要素 ∩ 边界) / area(边界) —— 边界有多少被要素覆盖
- 面积在局部等积投影（Lambert Azimuthal Equal Area，以边界中心为原点）下计算，
  避免经纬度平面直接算面积带来的 cos(φ) 畸变；pyproj 缺失时降级为经纬度平面并在
  结果里标注 warning。
- 所有输入坐标必须是 WGS84 经纬度（EPSG:4326）；非经纬度范围直接拒绝并提示用户
  重投影——SHP 常带 CGCS2000/UTM 投影坐标，直接与边界几何求交会得到错误结果。
- 几何自相交自动修复（make_valid / buffer(0)）；点要素按 within 判定，线要素按
  长度比判定，空几何跳过并计数。
- 防御性上限：要素数 / 顶点数 / 返回条数，防止超大文件拖垮服务。
"""

from __future__ import annotations

import math

from shapely.geometry import GeometryCollection, MultiLineString, MultiPoint, MultiPolygon, Point, shape
from shapely.ops import transform as shp_transform, unary_union

try:                                    # shapely >= 2.0
    from shapely import make_valid
except ImportError:                     # pragma: no cover
    from shapely.validation import make_valid
from shapely.prepared import prep        # 返回 PreparedGeometry（prepare() 是原地修改返回 None）

try:
    from pyproj import Transformer
    _HAS_PYPROJ = True
except ImportError:                     # pragma: no cover
    _HAS_PYPROJ = False

MAX_FEATURES = 5000          # 单次最多处理要素数
MAX_VERTICES = 200000        # 全部要素累计顶点上限（与 geom.py 一致）
DEFAULT_LIMIT = 200
MAX_LIMIT = 2000

_AREA_EPS = 1e-12            # 面积接近 0 视为退化几何


def _polygonal(geom):
    """把任意几何拆成有效多边形（修复自相交、丢弃线/点）"""
    if geom is None or getattr(geom, "is_empty", True):
        return []
    if not geom.is_valid:
        try:
            geom = make_valid(geom)
        except Exception:
            geom = geom.buffer(0)
    if isinstance(geom, Point):
        return []
    if isinstance(geom, (MultiPoint, MultiLineString)):
        return []
    if geom.geom_type.startswith("Line"):
        return []
    if geom.geom_type == "Polygon":
        return [geom]
    if isinstance(geom, (MultiPolygon, GeometryCollection)):
        out = []
        for g in geom.geoms:
            out += _polygonal(g)
        return out
    return []


def _lonlat_ok(geom) -> bool:
    """几何是否落在 WGS84 经纬度范围内（粗判，含少量边界容差）"""
    try:
        minx, miny, maxx, maxy = geom.bounds
        return (-180.5 <= minx <= maxx <= 180.5 and
                -90.5 <= miny <= maxy <= 90.5)
    except Exception:
        return False


def _iter_features(gj):
    """GeoJSON -> [(props, shapely geom)]；兼容 FeatureCollection/Feature/Geometry"""
    if not isinstance(gj, dict):
        raise ValueError("要素 GeoJSON 结构不合法")
    t = gj.get("type")
    if t == "FeatureCollection":
        feats = gj.get("features") or []
    elif t == "Feature":
        feats = [gj]
    elif t and t.endswith(("Point", "LineString", "Polygon", "GeometryCollection")):
        feats = [{"type": "Feature", "geometry": gj, "properties": {}}]
    else:
        raise ValueError("要素需为 FeatureCollection / Feature / Geometry")
    out = []
    for f in feats:
        if not isinstance(f, dict):
            continue
        g = f.get("geometry")
        if not isinstance(g, dict):
            continue
        try:
            geom = shape(g)
        except Exception:
            continue
        props = f.get("properties") or {}
        if not isinstance(props, dict):
            props = {}
        out.append((props, geom, f.get("id")))
    return out


def _count_vertices(geom) -> int:
    try:
        return sum(len(r.coords) for p in _polygonal(geom) for r in [p.exterior, *p.interiors])
    except Exception:
        return 0


def _projector(bounds):
    """返回 (to_metric, crs_label)：等积投影到米制；pyproj 缺失时降级恒等变换"""
    cx = (bounds[0] + bounds[2]) / 2.0
    cy = (bounds[1] + bounds[3]) / 2.0
    if not _HAS_PYPROJ:
        return (lambda g: g, "EPSG:4326（经纬度平面，pyproj 缺失降级）")
    try:
        tf = Transformer.from_crs(
            "EPSG:4326",
            f"+proj=laea +lat_0={cy:.8f} +lon_0={cx:.8f} +datum=WGS84 +units=m +no_defs",
            always_xy=True)
        return (lambda g: shp_transform(tf.transform, g),
                f"EPSG:4326 → LAEA 等积投影（中心 {cx:.4f},{cy:.4f}）")
    except Exception:                    # pragma: no cover
        return (lambda g: g, "EPSG:4326（经纬度平面，投影初始化失败降级）")


def _simplify_geojson(geom, bounds):
    """给前端地图高亮用的轻量几何（简化，不影响计算）"""
    try:
        extent = max(bounds[2] - bounds[0], bounds[3] - bounds[1]) or 1.0
        tol = extent / 2000.0
        simple = geom.simplify(tol, preserve_topology=True)
        if simple.is_empty:
            simple = geom
        return simple.__geo_interface__
    except Exception:
        return geom.__geo_interface__


def _bbox_of(geom) -> list:
    b = geom.bounds
    return [round(v, 6) for v in b]


def match_features(features_gj: dict, boundary_gj: dict,
                   min_coverage: float = 80.0,
                   basis: str = "feature",
                   limit: int = DEFAULT_LIMIT) -> dict:
    """逐要素计算与边界的覆盖度并筛选，返回结果表单数据。

    basis: "feature"（要素被边界覆盖）或 "boundary"（边界被要素覆盖）。
    抛 ValueError 表示输入不合法（由路由统一转 400）。
    """
    if basis not in ("feature", "boundary"):
        raise ValueError("basis 只能是 feature 或 boundary")
    threshold = float(min_coverage)
    if not (0.0 <= threshold <= 100.0):
        raise ValueError("覆盖度阈值需在 0~100 之间")
    limit = max(1, min(int(limit), MAX_LIMIT))

    feats = _iter_features(features_gj)
    if not feats:
        raise ValueError("SHP 中没有有效几何要素")
    if len(feats) > MAX_FEATURES:
        raise ValueError(f"要素数 {len(feats)} 超过上限 {MAX_FEATURES}，请先裁剪/简化 SHP")
    # 若所有要素都不是经纬度，几乎可以确定是 CGCS2000/UTM 等投影坐标。
    # 此时直接拒绝并提示，避免用户面对「0 匹配」却不知原因（中国 SHP 常带投影坐标）。
    if not any(_lonlat_ok(g) for _, g, _ in feats):
        raise ValueError("SHP 坐标不是 WGS84 经纬度（可能是 CGCS2000/UTM 投影坐标），"
                         "请先在 GIS 中重投影为 EPSG:4326 后重试")

    # 边界：取全部有效多边形的并集（保留洞）
    try:
        bgeom = shape(boundary_gj)
    except Exception as e:
        raise ValueError(f"边界几何不合法：{e}")
    bpoly = _polygonal(bgeom)
    if not bpoly:
        raise ValueError("边界中没有有效多边形（请上传面要素）")
    boundary = unary_union(bpoly)
    if not _lonlat_ok(boundary):
        raise ValueError("边界坐标不是 WGS84 经纬度，请先重投影为 EPSG:4326")
    if sum(_count_vertices(p) for p in bpoly) > MAX_VERTICES:
        raise ValueError("边界顶点过多，请先简化后重试")

    bb = boundary.bounds
    to_metric, crs_label = _projector(bb)
    b_metric = to_metric(boundary)
    b_area = b_metric.area if b_metric.geom_type != "GeometryCollection" else sum(
        g.area for g in b_metric.geoms)
    if b_area <= _AREA_EPS:
        raise ValueError("边界面积过小或退化，无法计算覆盖度")
    # 预筛用未投影边界构建 prepared geometry（与输入要素同为 WGS84 经纬度），
    # 避免把投影后的边界拿去查询经纬度要素导致坐标系错配。
    b_prep = prep(boundary)

    warnings: list[str] = []
    items = []
    total_vertices = 0
    matched = 0

    for idx, (props, geom, fid) in enumerate(feats):
        if geom.is_empty:
            continue
        if not _lonlat_ok(geom):
            warnings.append(f"第 {idx + 1} 个要素坐标非 WGS84 经纬度，已跳过")
            continue
        nv = _count_vertices(geom)
        total_vertices += nv
        if total_vertices > MAX_VERTICES:
            warnings.append(f"累计顶点超过 {MAX_VERTICES}，后续要素已跳过")
            break

        g_metric = to_metric(geom)            # 每个要素只投影一次
        is_area = geom.geom_type not in ("Point", "MultiPoint", "LineString", "MultiLineString")
        g_area = g_metric.area if is_area else 0.0
        g_len = g_metric.length if geom.geom_type in ("LineString", "MultiLineString") else 0.0

        # prepared geometry 预筛：完全不相交的要素直接判 0，避免昂贵的精确求交
        if not b_prep.intersects(geom):
            inter_pct_f = inter_pct_b = 0.0
        else:
            try:
                inter = b_metric.intersection(g_metric)
            except Exception:
                warnings.append(f"第 {idx + 1} 个要素求交失败，已按 0 处理")
                inter = None
            if inter is None or inter.is_empty:
                inter_pct_f = inter_pct_b = 0.0
            elif geom.geom_type in ("Point", "MultiPoint"):
                inter_pct_f = 100.0
                inter_pct_b = None
            elif geom.geom_type in ("LineString", "MultiLineString"):
                inter_pct_f = round(inter.length / g_len * 100, 2) if g_len > _AREA_EPS else 0.0
                inter_pct_b = None
            else:
                iarea = inter.area
                inter_pct_f = round(iarea / g_area * 100, 2) if g_area > _AREA_EPS else 0.0
                inter_pct_b = round(iarea / b_area * 100, 4) if b_area > _AREA_EPS else 0.0

        cov = inter_pct_f if basis == "feature" else inter_pct_b
        cov = 0.0 if cov is None else cov
        is_matched = cov + 1e-9 >= threshold
        if is_matched:
            matched += 1

        name = props.get("name") or props.get("NAME") or props.get("Name") or fid
        items.append({
            "idx": idx,
            "id": str(fid) if fid is not None else str(idx + 1),
            "name": str(name) if name is not None else f"要素 {idx + 1}",
            "props": {str(k): (v if isinstance(v, (str, int, float, bool)) or v is None else str(v))
                      for k, v in props.items()},
            "geom_type": geom.geom_type,
            "coverage": inter_pct_f,          # 要素被边界覆盖 %
            "aoi_coverage": inter_pct_b,      # 边界被要素覆盖 %
            "area_km2": round(g_area / 1e6, 6),
            "bbox": _bbox_of(geom),
            "geometry": _simplify_geojson(geom, bb),
            "matched": is_matched,
        })

    items.sort(key=lambda it: (not it["matched"],
                               -(it["coverage"] if basis == "feature" else (it["aoi_coverage"] or 0))))
    truncated = len(items) > limit
    return {
        "total": len(feats),
        "matched": matched,
        "unmatched": len(items) - matched,
        "skipped": len(feats) - len(items),
        "truncated": truncated,
        "threshold": threshold,
        "basis": basis,
        "crs": crs_label,
        "boundary": {
            "bbox": [round(v, 6) for v in bb],
            "area_km2": round(b_area / 1e6, 3),
        },
        "warnings": warnings,
        "items": items[:limit],
    }


# ---------------- 结果缓存（内存，不落盘，供导出复用） ----------------
import threading
import time
from collections import OrderedDict

_MATCH_TTL = 3600
_MATCH_MAX = 8
_match_lock = threading.Lock()
_match_store: "OrderedDict[str, dict]" = OrderedDict()


def save_match(result: dict) -> str:
    """缓存一次匹配结果，返回短 id 供导出；不写磁盘"""
    import uuid
    mid = uuid.uuid4().hex[:12]
    with _match_lock:
        now = time.time()
        for k in [k for k, v in _match_store.items()
                  if now - v.get("_ts", 0) > _MATCH_TTL]:
            _match_store.pop(k, None)
        _match_store[mid] = {**result, "_ts": now}
        _match_store.move_to_end(mid)
        while len(_match_store) > _MATCH_MAX:
            _match_store.popitem(last=False)
    return mid


def load_match(mid: str) -> dict | None:
    if not mid or len(mid) > 32:
        return None
    with _match_lock:
        rec = _match_store.get(mid)
        if rec is None or time.time() - rec.get("_ts", 0) > _MATCH_TTL:
            _match_store.pop(mid, None)
            return None
        return rec


# ---------------- 导出（内存生成，不落盘） ----------------
def to_csv(result: dict) -> str:
    """带 SHP 原始属性列的 CSV（属性键并集，逐要素对齐，含 BOM 兼容 Excel 中文）"""
    import csv
    import io
    items = result.get("items", [])
    keys = []
    for it in items:
        for k in (it.get("props") or {}):
            if k not in keys:
                keys.append(k)
    buf = io.StringIO()
    w = csv.writer(buf)
    basis = result.get("basis")
    cov_head = "覆盖率%(要素被边界)" if basis == "feature" else "覆盖率%(边界被要素)"
    w.writerow(["序号", "要素ID", "名称", "几何类型", "面积km²", cov_head,
                "要素被边界%", "边界被要素%", "匹配", "bbox"] + [f"属性:{k}" for k in keys])
    for it in items:
        w.writerow([
            it.get("idx", 0) + 1, it.get("id", ""), it.get("name", ""),
            it.get("geom_type", ""), it.get("area_km2", ""),
            it.get("coverage") if basis == "feature" else (it.get("aoi_coverage") or ""),
            it.get("coverage", ""),
            "" if it.get("aoi_coverage") is None else it.get("aoi_coverage"),
            "是" if it.get("matched") else "否",
            ",".join(str(v) for v in it.get("bbox", [])),
        ] + [(it.get("props") or {}).get(k, "") for k in keys])
    return "\ufeff" + buf.getvalue()


def to_geojson(result: dict) -> dict:
    """结果 -> FeatureCollection GeoJSON（含覆盖率与匹配标记属性）"""
    features = []
    for it in result.get("items", []):
        props = dict(it.get("props") or {})
        props.update({
            "match_id": it.get("id"),
            "match_name": it.get("name"),
            "coverage_feature_pct": it.get("coverage"),
            "coverage_boundary_pct": it.get("aoi_coverage"),
            "matched": bool(it.get("matched")),
        })
        features.append({
            "type": "Feature",
            "geometry": it.get("geometry"),
            "properties": props,
        })
    return {"type": "FeatureCollection", "features": features}
