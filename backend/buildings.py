"""建筑物识别与矢量化：SAM 出几何 + 光谱/形状出语义 → Shapefile

分工（为什么不「让 SAM 直接出矢量」）
--------------------------------------
SAM 只回答「这几块像元属不属于同一个物体」，不回答「这是什么」。
在 0.8~2m 影像上做自动掩膜生成（AMG），候选里屋顶、树冠、道路、堆料、
水面全混在一起。所以拆成两步：

    几何 = SAM         边界贴合真实轮廓，这是 SAM 的强项
    语义 = 光谱 + 形状  低 NDVI、够亮、面积/紧致度/矩形度落在建筑区间

好处是任何一步失效都能从属性表反查（保留 NDVI_MEAN / BRIGHT / RECT /
SOLID 字段），而不是给出一个无法解释的黑箱结果。

分辨率门槛（硬约束，不承诺做不到的事）
--------------------------------------
单体建筑要求 GSD ≤ 2m（勉强可用）、≤ 1m（可靠）。Sentinel-2 的 10m 只能
圈出建筑群/工业场地范围，Landsat 30m 连场地都难分辨。因此：
  * GSD > coarse_gsd（默认 4m）默认**拒绝**执行；
  * 显式 allow_coarse=True 时仍执行，但要素标记 quality='coarse'，
    返回体与属性表都写明「只能代表场地范围，不可当作单体建筑」。
宁可明确拒绝，也不要输出一堆看起来像建筑、实际对不上的多边形。

坐标与面积口径
--------------
SHP 保留源影像坐标系（保证能在 ArcGIS/QGIS 里和原图套合），但面积/周长
字段一律按**椭球**计算：地理坐标系下用 Geod 算测地面积，投影坐标系下按
线性单位换算到米。否则在 EPSG:4326 上算出的面积是「平方度」，毫无意义。
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
import zipfile

import numpy as np
import rasterio
from pyproj import Geod, Transformer
from rasterio import features
import shapely
from shapely import STRtree
from shapely.geometry import Polygon, mapping

from .config import get_scene
from .indices.pipeline import _prepare
from .indices.utils import results_base

# 模型权重目录（仓库根/models，已在 .gitignore 中排除，375MB 不入库）
MODEL_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "models")

# 单体建筑可辨识的地面分辨率上限：超过它只能给「场地范围」
COARSE_GSD_M = 4.0
# 推荐值（仅用于提示文案，不做强制）
GOOD_GSD_M = 1.0

_GEOD = Geod(ellps="WGS84")
_SAM_CACHE: dict = {}
_SAM_LOCK = threading.Lock()          # SAM 模型不是线程安全的，串行化推理


# ===================== 分辨率 =====================
def _crs_of(profile_or_crs):
    c = profile_or_crs
    if isinstance(c, dict):
        c = c.get("crs")
    if c is None:
        return None
    try:
        from rasterio.crs import CRS
        return c if hasattr(c, "is_geographic") else CRS.from_user_input(c)
    except Exception:
        return None


def _px_size_m(profile: dict) -> float:
    """按 profile 的仿射变换估算像元地面尺寸（米）。

    地理坐标系（度）必须按窗口中心纬度换算，直接拿 0.0001 当米用会把
    GSD 判断彻底带偏——这是遥感代码里最常见的一处静默错误。
    """
    tr = profile["transform"]
    px, py = abs(tr.a), abs(tr.e)
    crs = _crs_of(profile)
    if crs is not None and not crs.is_geographic:
        # 投影坐标系：按线性单位换算因子折算到米（英尺制投影也能正确）
        try:
            f = abs(float(crs.axis_info[0].unit_conversion_factor)) or 1.0
        except Exception:
            f = 1.0
        return (px + py) / 2.0 * f
    h, w = int(profile["height"]), int(profile["width"])
    # Affine 用 @ 做点变换（* 是矩阵乘法的旧写法，已被标记弃用）
    x, y = tr @ (w / 2.0, h / 2.0)
    mx = px * 111320.0 * math.cos(math.radians(y))
    my = py * 110540.0
    return (mx + my) / 2.0


def _native_px_m(scene: dict) -> float | None:
    """源影像原始像元尺寸（米），用于识别是否被静默降采样"""
    bands = scene.get("bands") or {}
    ref = bands.get("red") or (next(iter(bands.values())) if bands else None)
    if not ref or not os.path.exists(ref):
        return None
    try:
        with rasterio.open(ref) as src:
            p = {"transform": src.transform, "crs": src.crs,
                 "height": src.height, "width": src.width}
        return _px_size_m(p)
    except Exception:
        return None


# ===================== 影像切片与拉伸 =====================
def _rgb_u8(ctx) -> tuple[np.ndarray, np.ndarray]:
    """真彩色合成并拉伸到 uint8（SAM 的输入域是普通 8 位图像）。

    不用固定 [0,1] 线性映射：不同季节/传感器的反射率动态范围差很多，
    固定映射会让整幅图偏灰或过曝，SAM 的分割质量直接崩。改用 P2~P98
    稳健拉伸，个别异常像元不会拉跨整幅对比度。
    """
    keys = [k for k in ("red", "green", "blue") if k in ctx.paths]
    if "red" not in keys:
        raise RuntimeError("缺少红光波段，无法合成真彩色影像")
    if len(keys) < 3:
        # 蓝波段缺失（部分高分产品只给 R/G/NIR）时用绿波段顶替，
        # 色偏但不影响 SAM 找边界；纯灰度也不会让流程中断。
        keys = (keys + [keys[-1]] * 3)[:3]
    stack = np.stack([ctx.refl(k) for k in keys], axis=-1)
    finite = np.isfinite(stack).all(axis=-1)
    if ctx.inside is not None:
        finite &= ctx.inside
    u8 = np.zeros(stack.shape, dtype=np.uint8)
    for i in range(3):
        band = stack[..., i]
        v = band[finite]
        if v.size == 0:
            continue
        lo, hi = (float(x) for x in np.percentile(v, (2, 98)))
        if not (hi > lo):
            hi = lo + 1e-6
        s = np.clip((band - lo) / (hi - lo), 0.0, 1.0)
        u8[..., i] = (np.nan_to_num(s, nan=0.0, posinf=1.0, neginf=0.0) * 255).astype(np.uint8)
    return u8, finite


def _spectral_layers(ctx) -> tuple[np.ndarray, np.ndarray]:
    """语义判定用的两个连续量：NDVI（排除植被）与亮度（排除水/阴影）

    无人机 RGB 正射常无近红外（也常见被裁成 3 波段），此时无法算 NDVI。
    这里返回全 0 而不是抛错：_keep_labels 里 nd_mean <= ndvi_max 对 0 恒成立，
    植被剔除自动失效但流程可继续；调用方据 has_nir 在 warnings 里明示质量降级，
    避免给出「已剔除植被」的假结论。
    """
    red = ctx.refl("red")
    if "nir" in ctx.paths:
        nir = ctx.refl("nir")
        den = nir + red
        ndvi = np.where(np.abs(den) < 1e-6, np.nan, (nir - red) / den)
    else:
        ndvi = np.zeros_like(red, dtype=np.float32)
    vis = [ctx.refl(k) for k in ("red", "green", "blue") if k in ctx.paths]
    bright = np.nanmean(np.stack(vis, axis=0), axis=0) if vis else red.copy()
    return ndvi.astype(np.float32), bright.astype(np.float32)


# ===================== SAM 引擎 =====================
def _sam_engine(model_type: str = "vit_b", points_per_side: int = 16, device: str = "cpu"):
    """SAM 自动掩膜生成器单例。

    CPU 上 32×32 网格点比 16×16 慢约 4 倍而召回提升有限，默认取 16；
    vit_b（375MB）在 CPU 上单块 1024² 约 20~60s，vit_h（2.4GB）不实用。
    """
    key = (model_type, int(points_per_side), device)
    if key in _SAM_CACHE:
        return _SAM_CACHE[key]
    try:
        from samgeo import SamGeo
    except Exception as e:  # pragma: no cover - 环境缺失时的兜底提示
        raise RuntimeError(
            "未安装 segment-geospatial，无法使用 SAM 建筑提取。"
            "请执行：pip install \"segment-geospatial[samgeo]\"") from e
    os.makedirs(MODEL_DIR, exist_ok=True)
    eng = SamGeo(
        model_type=model_type,
        automatic=True,
        device=device,
        checkpoint_dir=MODEL_DIR,
        sam_kwargs={
            "points_per_side": int(points_per_side),
            "points_per_batch": 64,
            "pred_iou_thresh": 0.86,
            "stability_score_thresh": 0.90,
            "crop_n_layers": 0,
            "min_mask_region_area": 0,
        },
    )
    _SAM_CACHE[key] = eng
    return eng


def _tiles(h: int, w: int, size: int, overlap: int):
    """按重叠切块；重叠是为了不让跨块的建筑被腰斩（去重在后处理做）"""
    if size <= 0:
        size = 1024
    step = max(size - max(overlap, 0), 1)
    out = []
    for r0 in range(0, h, step):
        for c0 in range(0, w, step):
            r1, c1 = min(r0 + size, h), min(c0 + size, w)
            if r1 - r0 < 32 or c1 - c0 < 32:      # 边缘残条没有信息量
                continue
            out.append((r0, c0, r1, c1))
            if c1 >= w:
                break
        if r1 >= h:
            break
    return out


# ===================== 语义过滤 =====================
def _label_stats(labels: np.ndarray, ndvi: np.ndarray, bright: np.ndarray, n_label: int):
    """按标签一次性统计像元数/NDVI/亮度（bincount 比逐对象掩膜快两个数量级）"""
    lab = labels.ravel()
    valid = lab > 0
    idx = lab[valid]
    cnt = np.bincount(idx, minlength=n_label + 1).astype(np.float64)
    nd = np.nan_to_num(ndvi.ravel()[valid], nan=0.0)
    br = np.nan_to_num(bright.ravel()[valid], nan=0.0)
    with np.errstate(invalid="ignore", divide="ignore"):
        nd_sum = np.bincount(idx, weights=nd, minlength=n_label + 1)
        br_sum = np.bincount(idx, weights=br, minlength=n_label + 1)
        nd_mean = np.where(cnt > 0, nd_sum / np.maximum(cnt, 1), np.nan)
        br_mean = np.where(cnt > 0, br_sum / np.maximum(cnt, 1), np.nan)
    return cnt, nd_mean, br_mean


def _keep_labels(cnt, nd_mean, br_mean, px_area, p: dict) -> np.ndarray:
    """硬阈值判定：显式阈值可审计，比给一个黑箱得分更符合成果要求"""
    area = cnt * px_area
    ok = (area >= float(p["area_min"])) & (area <= float(p["area_max"]))
    ndvi_max = p.get("ndvi_max")
    if ndvi_max is not None:
        ok &= nd_mean <= float(ndvi_max)     # 树冠/草地 → 排除
    bright_min = p.get("bright_min")
    if bright_min is not None:
        ok &= br_mean >= float(bright_min)   # 水面/阴影 → 排除
    ok[0] = False                            # 0 是背景
    return ok


def _geom_metrics(geom: Polygon, geographic: bool, unit_factor: float) -> dict:
    """面积/周长按米计；紧致度与矩形度是无量纲比，与坐标系无关"""
    if geographic:
        area, perim = _GEOD.geometry_area_perimeter(geom)
        area, perim = abs(area), abs(perim)
    else:
        area, perim = geom.area * unit_factor ** 2, geom.length * unit_factor
    hull = geom.convex_hull
    mrr = geom.minimum_rotated_rectangle
    hull_a = hull.area or 1e-12
    mrr_a = mrr.area or 1e-12
    compact = 4.0 * math.pi * geom.area / (geom.length ** 2) if geom.length > 0 else 0.0
    return {
        "area_m2": float(area),
        "perim_m": float(perim),
        "compact": float(min(max(compact, 0.0), 1.0)),
        "solid": float(min(geom.area / hull_a, 1.0)),
        "rect": float(min(geom.area / mrr_a, 1.0)),
    }


def _regularize(geom: Polygon, rect_snap: float) -> tuple[Polygon, bool]:
    """矩形度足够高时吸附到最小外接矩形（获得直角边）。

    不做通用的边线直角化（需要图优化，代价大且容易把 L 形厂房掰错），
    只对「本来就接近矩形」的目标吸附——矿区厂房/库房绝大多数属于这一类，
    剩下的保持 SAM 原始边界，并保留 RECT 字段供人工核对。
    """
    if rect_snap <= 0:
        return geom, False
    mrr = geom.minimum_rotated_rectangle
    if mrr.is_empty or mrr.area <= 0:
        return geom, False
    ratio = geom.area / mrr.area
    if ratio >= rect_snap:
        return mrr, True
    return geom, False


def _dedupe(items: list, iou_th: float = 0.5) -> list:
    """去除重叠切片产生的重复目标与 SAM 多尺度嵌套掩膜"""
    if len(items) <= 1:
        return items
    geoms = [it["geometry"] for it in items]
    tree = STRtree(geoms)
    drop = set()
    for i, g in enumerate(geoms):
        if i in drop:
            continue
        for j in tree.query(g):
            j = int(j)
            if j <= i or j in drop:
                continue
            o = geoms[j]
            try:
                inter = g.intersection(o).area
            except Exception:
                continue
            if inter <= 0:
                continue
            union = g.area + o.area - inter
            iou = inter / union if union > 0 else 0.0
            small = min(g.area, o.area) or 1e-12
            nested = inter / small >= 0.85
            if iou >= iou_th or nested:
                # 保留质量更高的那个：面积大且矩形度高的优先
                loser = j if g.area >= o.area else i
                drop.add(loser)
                if loser == i:
                    break
    return [it for k, it in enumerate(items) if k not in drop]


# ===================== 矢量写出 =====================
_SHP_FIELDS = ["BID", "AREA_M2", "PERIM_M", "COMPACT", "SOLID", "RECT",
               "NDVI_MEAN", "BRIGHT", "SCORE", "QUALITY", "REGULAR"]


def _write_vector(items: list, crs, out_dir: str, stem: str = "buildings") -> dict:
    """写 SHP（含 .prj/.cpg）+ GeoJSON 预览。

    SHP 用源坐标系（和原影像套合），GeoJSON 转 WGS84（供 Leaflet 叠加）。
    属性字段名必须 ≤10 字符，否则 DBF 会被截断成重复名而丢字段。
    """
    try:
        import geopandas as gpd
    except Exception as e:  # pragma: no cover
        raise RuntimeError(
            "未安装 geopandas，无法写出 Shapefile。请执行："
            "pip install \"segment-geospatial[samgeo]\"") from e

    rows, gj = [], []
    tr4326 = None
    if crs is not None and not _crs_of({"crs": crs}).is_geographic:
        tr4326 = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)

    def _to_wgs84(g):
        """shapely.ops.transform 已弃用；shapely.transform 接收 (N,2) 坐标数组"""
        return shapely.transform(
            g, lambda c: np.column_stack(tr4326.transform(c[:, 0], c[:, 1])))

    for idx, it in enumerate(items, 1):
        g = it["geometry"]
        row = {"geometry": g}
        row.update({
            "BID": idx,
            "AREA_M2": round(it["area_m2"], 2),
            "PERIM_M": round(it["perim_m"], 2),
            "COMPACT": round(it["compact"], 4),
            "SOLID": round(it["solid"], 4),
            "RECT": round(it["rect"], 4),
            "NDVI_MEAN": (round(float(it["ndvi"]), 4)
                          if np.isfinite(it.get("ndvi", np.nan)) else None),
            "BRIGHT": (round(float(it["bright"]), 4)
                       if np.isfinite(it.get("bright", np.nan)) else None),
            "SCORE": round(float(it.get("score", 0.0)), 4),
            "QUALITY": it.get("quality", "ok"),
            "REGULAR": 1 if it.get("regularized") else 0,
        })
        rows.append(row)
        g84 = _to_wgs84(g) if tr4326 else g
        gj.append({"type": "Feature", "properties": {
            k: v for k, v in row.items() if k != "geometry"}, "geometry": mapping(g84)})

    os.makedirs(out_dir, exist_ok=True)
    shp_path = os.path.join(out_dir, f"{stem}.shp")
    if rows:
        gdf = gpd.GeoDataFrame(rows, geometry="geometry", crs=crs)
        # 中文属性靠 .cpg 声明 UTF-8，否则 ArcGIS 打开是乱码
        try:
            gdf.to_file(shp_path, driver="ESRI Shapefile", encoding="UTF-8")
        except TypeError:
            gdf.to_file(shp_path, driver="ESRI Shapefile")
    geojson_path = os.path.join(out_dir, f"{stem}.geojson")
    with open(geojson_path, "w", encoding="utf-8") as f:
        json.dump({"type": "FeatureCollection", "features": gj}, f, ensure_ascii=False)
    return {"shp": shp_path, "geojson": geojson_path,
            "geojson_features": gj}


def _zip_shp(out_dir: str, stem: str = "buildings") -> str:
    """打包 SHP 五/六件套（shp/shx/dbf/prj/cpg + geojson）供下载"""
    zp = os.path.join(out_dir, f"{stem}.zip")
    members = []
    for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg", ".geojson"):
        p = os.path.join(out_dir, f"{stem}{ext}")
        if os.path.exists(p):
            members.append(p)
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
        for p in members:
            z.write(p, os.path.basename(p))
    return zp


# ===================== 主流程 =====================
def _default_params() -> dict:
    return {
        "model_type": "vit_b",
        "points_per_side": 16,
        "tile_size": 1024,
        "overlap": 64,
        "max_tiles": 16,
        "area_min": 20.0,        # m²
        "area_max": 20000.0,     # m²
        "ndvi_max": 0.30,        # 高于此判为植被
        "bright_min": 0.04,      # 反射率下限，排除水面/深阴影
        "rect_snap": 0.82,       # 达到此矩形度则吸附成直角矩形，0=关闭
        "iou_dedupe": 0.50,
        "allow_coarse": False,
    }


def clean_params(p: dict | None) -> dict:
    out = _default_params()
    for k, v in (p or {}).items():
        if k not in out:
            continue
        if k in ("model_type", "QUALITY"):
            out[k] = str(v)
        elif k == "allow_coarse":
            out[k] = _truthy(v)
        elif v is None or v == "":
            continue
        else:
            try:
                out[k] = int(v) if k in ("points_per_side", "tile_size", "overlap",
                                         "max_tiles") else float(v)
            except (TypeError, ValueError):
                pass
    # 数值兜底：宁可拒绝也不让非法值把采样算成 0 块
    out["tile_size"] = max(int(out["tile_size"]), 256)
    out["overlap"] = max(0, min(int(out["overlap"]), out["tile_size"] // 2))
    out["points_per_side"] = max(4, min(int(out["points_per_side"]), 64))
    out["max_tiles"] = max(1, min(int(out["max_tiles"]), 400))
    if out["model_type"] not in ("vit_b", "vit_l", "vit_h"):
        out["model_type"] = "vit_b"
    return out


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def scene_resolution(scene_id: str) -> dict:
    """选场景时先报分辨率：不够就别让用户等一个注定不合格的长任务"""
    scene = get_scene(scene_id)
    if not scene:
        raise RuntimeError("场景不存在或已被删除")
    gsd = _native_px_m(scene)
    if gsd is None:
        return {"scene_id": scene_id, "gsd_m": None, "quality": "unknown",
                "message": "无法读取波段元数据，请确认影像文件完整"}
    if gsd <= GOOD_GSD_M:
        q = "ok"
        msg = f"地面分辨率 {gsd:.2f}m，可做单体建筑提取"
    elif gsd <= COARSE_GSD_M:
        q = "marginal"
        msg = f"地面分辨率 {gsd:.2f}m，仅较大建筑可靠，小民房易粘连"
    else:
        q = "coarse"
        msg = (f"地面分辨率 {gsd:.2f}m 不足以识别单体建筑，只能输出场地范围；"
               "如确需执行请勾选「允许低分辨率近似」")
    return {"scene_id": scene_id, "gsd_m": round(gsd, 3), "quality": q, "message": msg}


def params_payload() -> dict:
    """前端参数面板用：默认值 + 分辨率门槛 + SHP 字段表（前后端同一份定义）"""
    return {
        "defaults": _default_params(),
        "coarse_gsd_m": COARSE_GSD_M,
        "good_gsd_m": GOOD_GSD_M,
        "fields": list(_SHP_FIELDS),
        "note": (f"单体建筑要求地面分辨率 ≤{COARSE_GSD_M:.0f}m（≤{GOOD_GSD_M:.0f}m 才可靠）；"
                 "低于该精度只能输出建筑群/场地范围，结果会标记 quality=coarse"),
    }


def extract(scene_id: str, bbox=None, gopts: dict | None = None,
            clip: dict | None = None, params: dict | None = None,
            update=None) -> dict:
    """对一景的指定范围做建筑提取，落盘 SHP 并返回要素与统计"""
    update = update or (lambda p, m="": None)
    p = clean_params(params)
    scene = get_scene(scene_id)
    if not scene:
        raise RuntimeError("场景不存在或已被删除")

    update(0.02, "读取影像…")
    g = dict(gopts or {})
    ctx = _prepare(scene, bbox, g, None, clip)
    profile = ctx.profile
    gsd = _px_size_m(profile)

    # 静默降采样的拦截：max_px 触发时会自动抽稀，GSD 变粗而界面看不出来。
    # 建筑提取对 GSD 极敏感，必须显式报错而不是默默降质。
    native = _native_px_m(scene)
    if native and gsd > native * 1.05:
        raise RuntimeError(
            f"框选范围过大导致影像被降采样（原始 {native:.2f}m → 实际 {gsd:.2f}m），"
            "会显著丢失建筑细节。请缩小框选范围，或分块多次提取后合并")

    if gsd > COARSE_GSD_M and not p["allow_coarse"]:
        raise RuntimeError(
            f"当前影像地面分辨率 {gsd:.2f}m，超过单体建筑识别上限 {COARSE_GSD_M:.0f}m。"
            "该分辨率只能圈出建筑群/工业场地范围，不能当作单体建筑成果。"
            "如需强行执行（输出将标记 quality=coarse），请勾选「允许低分辨率近似」。")
    quality = "ok" if gsd <= GOOD_GSD_M else ("marginal" if gsd <= COARSE_GSD_M else "coarse")
    warnings = []
    if quality == "marginal":
        warnings.append(f"地面分辨率 {gsd:.2f}m，仅较大建筑可靠，小民房易粘连")
    elif quality == "coarse":
        warnings.append(
            f"地面分辨率 {gsd:.2f}m 远低于建筑识别要求，输出仅为场地范围近似")
    # 缺近红外的降级必须显式说出来，否则用户会以为植被已被剔除
    if "nir" not in ctx.paths:
        warnings.append("影像无近红外波段，已跳过植被剔除（NDVI 语义过滤失效）——"
                        "树冠、草地上的误检可能增多，建议人工复核");

    rgb, finite = _rgb_u8(ctx)
    ndvi, bright = _spectral_layers(ctx)
    h, w = rgb.shape[:2]
    px_area = gsd * gsd
    crs = profile.get("crs")
    geographic = bool(_crs_of(profile) and _crs_of(profile).is_geographic)
    try:
        unit_factor = abs(float(_crs_of(profile).axis_info[0].unit_conversion_factor)) or 1.0
    except Exception:
        unit_factor = 1.0

    tiles = _tiles(h, w, int(p["tile_size"]), int(p["overlap"]))
    if len(tiles) > int(p["max_tiles"]):
        raise RuntimeError(
            f"框选范围需切 {len(tiles)} 块，超过单次上限 {p['max_tiles']} 块。"
            "CPU 上每块约 20~60s，全跑会很久。请缩小框选范围，"
            "或调大「单次最多块数」后分批执行。")

    update(0.08, "加载 SAM 模型…")
    eng = _sam_engine(str(p["model_type"]), int(p["points_per_side"]))

    items: list = []
    n_tiles = max(len(tiles), 1)
    for ti, (r0, c0, r1, c1) in enumerate(tiles):
        frac = 0.1 + 0.85 * ti / n_tiles
        update(frac, f"SAM 分割 第 {ti + 1}/{n_tiles} 块…")
        sub_rgb = np.ascontiguousarray(rgb[r0:r1, c0:c1])
        sub_finite = finite[r0:r1, c0:c1]
        if not sub_finite.any():
            continue
        with _SAM_LOCK:
            eng.generate(source=sub_rgb, output=None, unique=True,
                         min_size=max(int(4), int(p["area_min"] / px_area)),
                         max_size=(int(p["area_max"] / px_area) or None)
                         if p["area_max"] else None)
            labels = eng.objects
        if labels is None:
            continue
        labels = labels.astype(np.int32)
        n_label = int(labels.max())
        if n_label <= 0:
            continue
        sub_ndvi = ndvi[r0:r1, c0:c1]
        sub_bright = bright[r0:r1, c0:c1]
        cnt, nd_mean, br_mean = _label_stats(labels, sub_ndvi, sub_bright, n_label)
        keep = _keep_labels(cnt, nd_mean, br_mean, px_area, p)
        if not keep.any():
            continue
        kept = np.where(keep[labels], labels, 0).astype(np.int32)
        tr_tile = rasterio.windows.transform(
            rasterio.windows.Window(c0, r0, c1 - c0, r1 - r0), profile["transform"])
        for geom, val in features.shapes(kept.astype("int32"),
                                         mask=kept > 0, transform=tr_tile,
                                         connectivity=8):
            val = int(val)
            if val <= 0 or not keep[val]:
                continue
            try:
                poly = Polygon(geom["coordinates"][0])
            except Exception:
                continue
            if poly.is_empty or not poly.is_valid:
                poly = poly.buffer(0) if not poly.is_empty else poly
                if poly.is_empty:
                    continue
                if poly.geom_type == "MultiPolygon":
                    poly = max(poly.geoms, key=lambda x: x.area)
            m = _geom_metrics(poly, geographic, unit_factor)
            if m["area_m2"] < float(p["area_min"]) or m["area_m2"] > float(p["area_max"]):
                continue
            poly, reg = _regularize(poly, float(p["rect_snap"]))
            if reg:
                m = _geom_metrics(poly, geographic, unit_factor)
            items.append({
                "geometry": poly, **m,
                "ndvi": float(nd_mean[val]), "bright": float(br_mean[val]),
                "score": float(m["solid"] * 0.5 + m["rect"] * 0.5),
                "regularized": reg, "quality": quality,
            })

    items = _dedupe(items, float(p["iou_dedupe"]))
    out_dir = os.path.join(results_base(scene), "BUILDINGS")
    update(0.96, "写出 Shapefile…")
    paths = _write_vector(items, crs, out_dir)
    zp = _zip_shp(out_dir)

    areas = [it["area_m2"] for it in items]
    stats = {
        "count": len(items),
        "area_m2_total": round(sum(areas), 2) if areas else 0.0,
        "area_m2_mean": round(float(np.mean(areas)), 2) if areas else 0.0,
        "area_m2_max": round(float(max(areas)), 2) if areas else 0.0,
        "regularized": sum(1 for it in items if it.get("regularized")),
    }
    info = {
        "scene_id": scene_id,
        "gsd_m": round(gsd, 3),
        "quality": quality,
        "warnings": warnings,
        "params": p,
        "tiles": len(tiles),
        "stats": stats,
        "shp": paths["shp"],
        "geojson": paths["geojson"],
        "zip": zp,
        "features": paths["geojson_features"],
        "crs": str(crs) if crs is not None else "",
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with open(os.path.join(out_dir, "buildings.json"), "w", encoding="utf-8") as f:
        json.dump({k: v for k, v in info.items() if k != "features"},
                  f, ensure_ascii=False, indent=2)
    update(1.0, f"完成：{stats['count']} 个建筑多边形")
    return info


def run_buildings(scene_ids, bbox=None, gopts: dict | None = None,
                  params: dict | None = None, clip: dict | None = None,
                  update=None) -> dict:
    """任务线程入口：tasks.py 按 fn(*args, update) 调用，update 必须在末位"""
    if isinstance(scene_ids, (list, tuple)):
        scene_ids = next((s for s in scene_ids if s), None)
    if not scene_ids:
        raise RuntimeError("请先选择一个场景")
    return extract(scene_ids, bbox, gopts, clip, params, update)
