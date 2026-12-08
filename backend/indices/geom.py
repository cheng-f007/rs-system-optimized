"""AOI 边界解析与按多边形精确裁剪

支持 KML / KMZ / GeoJSON（SHP 由前端用 shpjs 转成 GeoJSON 后上传）。
裁剪判定按多边形逐像元进行（rasterio.features 栅格化），不是按外包矩形，
因此输出影像中边界以外的像元一律置为 NoData。
"""
import json
import math
import zipfile
import xml.etree.ElementTree as ET

import numpy as np
import rasterio.features
from rasterio.warp import transform_geom
from shapely.geometry import GeometryCollection, MultiPolygon, Polygon, mapping, shape

try:                                    # shapely >= 2.0
    from shapely import make_valid, union_all
except ImportError:                     # pragma: no cover
    from shapely.validation import make_valid
    from shapely.ops import unary_union as union_all

MAX_VERTICES = 200000     # 防御性上限：异常大文件直接拒绝

_GEOM_TYPES = {"Point", "MultiPoint", "LineString", "MultiLineString",
               "Polygon", "MultiPolygon", "GeometryCollection"}


# ---------------- 基础工具 ----------------
def _tag(el) -> str:
    """去掉命名空间后的标签名（KML 默认带 xmlns）"""
    return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""


def _text(el) -> str:
    return (el.text or "").strip()


def _kml_coords(text: str) -> list:
    """KML <coordinates> 文本 -> [(lon, lat), ...]（丢掉高程）"""
    pts = []
    for token in (text or "").split():
        parts = token.split(",")
        if len(parts) < 2:
            continue
        try:
            lon, lat = float(parts[0]), float(parts[1])
        except ValueError:
            continue
        if not (math.isfinite(lon) and math.isfinite(lat)):
            continue
        if abs(lon) > 180 or abs(lat) > 90:
            continue
        pts.append((lon, lat))
    return pts


def _kml_ring(container) -> list:
    """取 outerBoundaryIs / innerBoundaryIs 里的坐标"""
    for el in container.iter():
        if _tag(el) == "coordinates":
            return _kml_coords(_text(el))
    return []


def _polygon_from_rings(rings: list) -> list:
    """[(role, points), ...] -> shapely Polygon 列表"""
    out = []
    shell, holes = None, []
    for role, pts in rings:
        if len(pts) < 3:
            continue
        if role == "outerBoundaryIs":
            if shell:
                out.append(Polygon(shell, holes) if holes else Polygon(shell))
                holes = []
            shell = pts
        elif shell:
            holes.append(pts)
    if shell:
        out.append(Polygon(shell, holes) if holes else Polygon(shell))
    return out


def _parse_kml(text: str) -> list:
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ValueError(f"KML 解析失败（XML 格式错误）：{e}")
    geoms = []
    for el in root.iter():
        if _tag(el) != "Polygon":
            continue
        rings = []
        for child in el:
            role = _tag(child)
            if role in ("outerBoundaryIs", "innerBoundaryIs"):
                rings.append((role, _kml_ring(child)))
        if not rings:          # 兼容非标准结构：直接抓 coordinates
            pts = _kml_ring(el)
            if len(pts) >= 3:
                rings = [("outerBoundaryIs", pts)]
        geoms += _polygon_from_rings(rings)
    return geoms


def _geojson_geoms(obj) -> list:
    if not isinstance(obj, dict):
        raise ValueError("GeoJSON 结构不合法")
    t = obj.get("type")
    items = []
    if t == "FeatureCollection":
        items = [f.get("geometry") for f in obj.get("features") or []
                 if isinstance(f, dict)]
    elif t == "Feature":
        items = [obj.get("geometry")]
    elif t in _GEOM_TYPES:
        items = [obj]
    else:
        raise ValueError("GeoJSON 需为 FeatureCollection / Feature / Geometry")
    out = []
    for g in items:
        if not isinstance(g, dict):
            continue
        try:
            out.append(shape(g))
        except Exception:
            continue
    return out


def _polygonal(geom) -> list:
    """把任意几何拆成有效多边形（自动修复自相交、丢弃线/点）"""
    if geom is None or geom.is_empty:
        return []
    if not geom.is_valid:
        try:
            geom = make_valid(geom)
        except Exception:
            geom = geom.buffer(0)
    if isinstance(geom, Polygon):
        return [geom]
    if isinstance(geom, (MultiPolygon, GeometryCollection)):
        out = []
        for g in geom.geoms:
            out += _polygonal(g)
        return out
    return []


# ---------------- 解析入口 ----------------
def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "ignore")


def parse_aoi(data: bytes, filename: str = "aoi") -> dict:
    """解析边界文件，返回 {"geojson", "bbox", "area_km2", "vertices"}"""
    name = filename or "aoi"
    ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
    if not data:
        raise ValueError("文件为空")

    if ext == "kmz":
        try:
            with zipfile.ZipFile(_BytesReader(data)) as z:
                kml = [n for n in z.namelist() if n.lower().endswith(".kml")]
                if not kml:
                    raise ValueError("KMZ 中没有 .kml 文件")
                data = z.read(kml[0])
        except zipfile.BadZipFile:
            raise ValueError("KMZ 文件损坏或不是有效的压缩包")
        geoms = _parse_kml(_decode(data))
    elif ext == "kml" or data[:400].lstrip().startswith(b"<?xml"):
        geoms = _parse_kml(_decode(data))
    elif ext in ("geojson", "json") or data.lstrip()[:1] in (b"{", b"["):
        try:
            obj = json.loads(_decode(data))
        except json.JSONDecodeError as e:
            raise ValueError(f"GeoJSON 解析失败：{e}")
        geoms = _geojson_geoms(obj)
    elif ext in ("shp", "dbf", "zip"):
        raise ValueError("SHP 请通过界面上传（浏览器会自动转换为 GeoJSON）；"
                         "接口仅接受 KML / KMZ / GeoJSON")
    else:
        raise ValueError(f"不支持的边界文件类型：.{ext}（支持 KML / KMZ / GeoJSON）")

    polys = []
    for g in geoms:
        polys += _polygonal(g)
    if not polys:
        raise ValueError("文件中没有有效多边形（请确认是面要素，而不是线或点）")

    merged = union_all(polys)
    polys = _polygonal(merged) or polys
    verts = sum(len(p.exterior.coords) + sum(len(r.coords) for r in p.interiors)
                for p in polys)
    if verts > MAX_VERTICES:
        raise ValueError(f"边界顶点过多（{verts}），请先简化后重新上传")

    # CRS 校验：面积用球面公式计算，要求输入必须为 WGS84 经纬度。
    # 米制投影坐标（CGCS2000/UTM 等）会被当成经纬度算出荒谬面积并使裁剪错位，
    # 口径与 spatial_match._lonlat_ok 保持一致（含 0.5° 容差）。
    bbox = _bbox(polys)
    xmin, ymin, xmax, ymax = bbox
    if not (-180.5 <= xmin <= xmax <= 180.5 and -90.5 <= ymin <= ymax <= 90.5):
        raise ValueError(
            "边界坐标需为 WGS84 经纬度（经度 -180~180、纬度 -90~90），"
            "米制投影坐标请先转换后再上传")

    gj = _to_geojson(polys)
    return {"geojson": gj, "bbox": bbox,
            "area_km2": round(_area_km2(polys), 3),
            "vertices": int(verts),
            "parts": len(polys)}


def _to_geojson(polys: list) -> dict:
    if len(polys) == 1:
        geom = polys[0]
    else:
        geom = MultiPolygon(polys)
    d = mapping(geom)
    return {"type": d["type"],
            "coordinates": _round_coords(d["coordinates"], 9)}


def _round_coords(c, nd):
    if isinstance(c[0], (int, float)):
        return [round(float(c[0]), nd), round(float(c[1]), nd)]
    return [_round_coords(x, nd) for x in c]


def _bbox(polys: list) -> list:
    xs = [c[0] for p in polys for c in p.exterior.coords]
    ys = [c[1] for p in polys for c in p.exterior.coords]
    return [round(min(xs), 8), round(min(ys), 8),
            round(max(xs), 8), round(max(ys), 8)]


def _ring_area_km2(coords: list) -> float:
    """球面多边形面积（Chamberlain & Duquette），单位 km²"""
    R = 6371.0088
    if len(coords) < 3:
        return 0.0
    if coords[0] != coords[-1]:
        coords = list(coords) + [coords[0]]
    total = 0.0
    for (lon1, lat1), (lon2, lat2) in zip(coords, coords[1:]):
        total += math.radians(lon2 - lon1) * (
            2 + math.sin(math.radians(lat1)) + math.sin(math.radians(lat2)))
    return abs(total * R * R / 2.0)


def _area_km2(polys: list) -> float:
    total = 0.0
    for p in polys:
        total += _ring_area_km2(list(p.exterior.coords))
        for r in p.interiors:
            total -= _ring_area_km2(list(r.coords))
    return max(total, 0.0)


def bbox_of(geojson: dict) -> list:
    """从 GeoJSON 几何求经纬度外包框"""
    geoms = _polygonal(shape(geojson))
    if not geoms:
        raise ValueError("边界几何为空")
    return _bbox(geoms)


def preview_geojson(geojson: dict, max_points: int = 3000) -> dict:
    """给前端地图预览用的简化几何（不参与计算）"""
    geoms = _polygonal(shape(geojson))
    if not geoms:
        return geojson
    b = _bbox(geoms)
    tol = max(b[2] - b[0], b[3] - b[1]) / 1200.0
    simplified = [g.simplify(tol, preserve_topology=True) for g in geoms]
    simplified = [g for g in simplified if not g.is_empty] or geoms
    if sum(len(g.exterior.coords) for g in simplified) > max_points:
        return _to_geojson(geoms[:1])
    return _to_geojson(simplified)


# ---------------- 栅格化掩膜 ----------------
def mask_for_grid(geojson: dict, transform, shape_hw, crs=None,
                  all_touched: bool = False) -> np.ndarray:
    """把经纬度多边形栅格化到目标网格，返回 bool 数组（True=边界内）

    all_touched=False 按像元中心判定，面积统计更接近几何面积。
    """
    geom = geojson
    if crs is not None:
        epsg = None
        try:
            epsg = crs.to_epsg()
        except Exception:
            epsg = None
        if epsg != 4326:
            try:
                geom = transform_geom("EPSG:4326", crs, geojson, precision=-1)
            except Exception as e:
                raise ValueError(f"边界投影转换失败：{e}")
    geoms = _polygonal(shape(geom)) if isinstance(geom, dict) else []
    if not geoms:
        raise ValueError("边界与影像坐标系不兼容")
    shapes = [mapping(g) for g in geoms]
    inside = rasterio.features.geometry_mask(
        shapes, out_shape=(int(shape_hw[0]), int(shape_hw[1])),
        transform=transform, invert=True, all_touched=all_touched)
    if not inside.any():
        raise ValueError("边界与影像范围没有交集")
    return inside


class _BytesReader:
    """给 zipfile 用的内存文件对象（避免落盘临时文件）"""

    def __init__(self, data: bytes):
        import io
        self._io = io.BytesIO(data)

    def __getattr__(self, item):
        return getattr(self._io, item)
