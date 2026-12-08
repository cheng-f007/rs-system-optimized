"""单文件多波段影像导入：拆波段 → 注册为场景。

为什么需要这个模块
------------------
系统的既有上传通道（/api/upload）要求「一个波段一个文件」的目录结构，
靠文件名推断波段（B3=红、B4=近红 等）。而 GF-2 PMS 和无人机正射的常见
交付格式是**单个多波段 GeoTIFF**，文件名里没有任何波段标记，走 scan_bands
必然只识别出 0~1 个波段然后注册失败。

所以这里做两件事：
1. 把多波段 tif 拆成单波段 tif 落盘（保留 CRS/transform/dtype/nodata），
   这样下游的指数计算、预处理、建筑提取全部零改动即可复用；
2. 用显式的波段映射调用 register_scene(bands_override=...)，
   绕过文件名推断。

波段顺序不可猜
--------------
GeoTIFF 不记录波段语义，只有序号。已知至少三种常见顺序：
- GF-2 PMS：1蓝 2绿 3红 4近红
- 无人机 RGB 正射（Pix4D / 大疆智图）：1红 2绿 3蓝
- 带 alpha 的 RGBA：1红 2绿 3蓝 4alpha（第 4 波段不是近红外！）

猜错会导致红蓝互换，建筑提取的真彩色输入失真、NDVI 完全错误。所以这里
不硬猜：按波数给一个默认顺序，同时把每个波段的统计量回传，并生成真彩色
预览 PNG —— 用户看一眼颜色就知道顺序对不对，可随时换顺序重导入。
"""
from __future__ import annotations

import datetime as _dt
import os
import re

import numpy as np

# 波段顺序预设：键 → (显示名, 按 tif 波段序的语义列表)
BAND_ORDERS = {
    "bgrn": ("蓝-绿-红-近红外（GF-1/GF-2 PMS 常见）", ["blue", "green", "red", "nir"]),
    "rgb": ("红-绿-蓝（无人机 RGB 正射常见）", ["red", "green", "blue"]),
    "rgba": ("红-绿-蓝-alpha（第4波段丢弃）", ["red", "green", "blue", None]),
    "bgr": ("蓝-绿-红（无近红外）", ["blue", "green", "red"]),
    "nrg": ("近红外-红-绿（部分伪彩正射）", ["nir", "red", "green"]),
}

# 波数 → 默认顺序。4 波段优先按 GF（用户主数据源），3 波段按无人机 RGB。
_DEFAULT_BY_COUNT = {1: "bgr", 2: "bgr", 3: "rgb", 4: "bgrn"}


def _now_stamp() -> str:
    return _dt.datetime.now().strftime("%Y%m%d%H%M%S")


def _safe_id(name: str) -> str:
    """场景 id 只留字母数字下划线点横线，与 /api/upload 的校验保持一致"""
    stem = re.sub(r"\.tiff?$", "", os.path.basename(name or ""), flags=re.I)
    stem = re.sub(r"[^A-Za-z0-9_.\-]+", "_", stem).strip("._-")
    return (stem or "IMPORT")[:60]


def probe(path: str) -> dict:
    """读取波段数、尺寸、CRS 与逐波段统计，供前端让用户确认波段顺序"""
    import rasterio

    with rasterio.open(path) as src:
        info = {
            "path": path,
            "count": int(src.count),
            "width": int(src.width),
            "height": int(src.height),
            "dtype": str(src.dtypes[0]),
            "crs": str(src.crs) if src.crs else None,
            "nodata": src.nodata,
            "bands": [],
        }
        # 逐波段抽稀统计：alpha 波段会表现为 min=0 max=255 且均值极高/极低
        for i in range(1, src.count + 1):
            scale = max(1, max(src.width, src.height) // 1024)
            a = src.read(i, out_shape=(max(1, src.height // scale),
                                      max(1, src.width // scale))).astype(np.float32)
            nd = src.nodata
            if nd is not None:
                a[np.isclose(a, nd)] = np.nan
            a[(a <= -3e38) | (a >= 3e38)] = np.nan
            v = a[np.isfinite(a)]
            info["bands"].append({
                "index": i,
                "min": round(float(v.min()), 4) if v.size else None,
                "max": round(float(v.max()), 4) if v.size else None,
                "mean": round(float(v.mean()), 4) if v.size else None,
                "unique_2": bool(v.size and np.unique(v[:200000]).size <= 2),
            })
        # 分辨率：建筑能否单体化只看这个数，导入前就要告诉用户
        t = src.transform
        info["gsd_m"] = None
        if t and (t.a or t.e):
            px = abs(float(t.a or t.e))
            if src.crs is not None and src.crs.is_geographic:
                # 度 → 米：按影像中心纬度取 cos 因子，正射影像跨度小，误差可忽略
                import math
                lat = float(t.f) + abs(float(t.e)) * src.height / 2.0
                px = px * 111320.0 * math.cos(math.radians(lat))
            info["gsd_m"] = round(px, 3)
        # 影像经纬度范围：前端据此把地图定位过去。否则用户上传自己的正射后
        # 地图仍停在底图的别处，看不到影像落在哪，无法框选。
        info["bounds_wgs84"] = None
        if src.crs is not None:
            try:
                from rasterio.warp import transform_bounds
                w, s, e, n = transform_bounds(src.crs, "EPSG:4326", *src.bounds)
                info["bounds_wgs84"] = [round(w, 6), round(s, 6),
                                        round(e, 6), round(n, 6)]
            except Exception:
                pass
    if info["count"] in _DEFAULT_BY_COUNT:
        info["suggest_order"] = _DEFAULT_BY_COUNT[info["count"]]
    elif info["count"] >= 5:
        # 多光谱正射（如 MicaSense 5 波段）：默认按 BGRN 取前四
        info["suggest_order"] = "bgrn"
    else:
        info["suggest_order"] = "bgr"
    info["orders"] = {k: v[0] for k, v in BAND_ORDERS.items()}
    return info


def _order_list(band_order: str | None, count: int) -> list:
    """把顺序名解析成按 tif 波段序的语义列表，长度与波段数对齐"""
    key = (band_order or "").strip().lower()
    if key not in BAND_ORDERS:
        key = _DEFAULT_BY_COUNT.get(count, "bgrn" if count >= 4 else "rgb")
    sem = list(BAND_ORDERS[key][1])
    if len(sem) < count:
        # 波段比预设多：多出来的按 nir/swir 顺序补齐会被误读，干脆不接收
        sem = sem + [None] * (count - len(sem))
    return sem[:count]


def _value_scale(info: dict) -> tuple[float, str]:
    """判定原影像的量纲并给出到反射率的换算系数。

    为什么必须在导入时换算：下游 preprocess.calibrate 对未知来源走「按原值」
    分支，随后 reflectance_invalid 会把 >1 的值全部判为超物理范围并置 NaN。
    uint16 的 DN（几百~几千）一旦原样落盘，整幅影像会变成全 NaN，
    表现为「提取跑完但 0 个多边形」，且没有任何报错 —— 所以换算放在这里。
    """
    dt = str(info.get("dtype") or "").lower()
    mx = max([(b.get("max") or 0.0) for b in info.get("bands", [])] or [0.0])
    if "float" in dt or "double" in dt:
        if mx <= 1.5:
            return 1.0, "浮点影像且最大值 ≤1.5，判定已是反射率，不再缩放"
        return (1.0 / 10000.0 if mx <= 12000 else 1.0 / 65535.0,
                f"浮点影像但量级达 {mx:.0f}，按量化 DN 处理并归一化")
    if "8" in dt and "uint8" in dt or dt in ("int8", "uint8"):
        return 1.0 / 255.0, "8 位量化，按 /255 换算为反射率"
    if mx <= 10000:
        return 1.0 / 10000.0, "16 位量化 DN，按 /10000 换算为反射率（反射率×10000 的常见存法）"
    return 1.0 / 65535.0, "16 位 DN 超过 10000，按 /65535 换算为反射率"


def split_bands(src: str, out_dir: str, scene_id: str,
                band_order: str | None = None,
                scale: float | None = None,
                info: dict | None = None) -> dict:
    """把多波段 tif 拆成单波段反射率 tif，返回 {波段名: 路径}

    写出统一为 float32、nodata=NaN、LZW 压缩：
    - float32 是为了让 NaN 能表达无效值（整型做不到）；
    - LZW 对反射率影像通常能压到 60~70%，0.8m 正射动辄上 GB。
    """
    import rasterio

    os.makedirs(out_dir, exist_ok=True)
    if info is None:
        info = probe(src)
    if scale is None:
        scale, _ = _value_scale(info)
    with rasterio.open(src) as ds:
        sem = _order_list(band_order, ds.count)
        profile = ds.profile.copy()
        profile.update(count=1, driver="GTiff", dtype="float32", nodata=float("nan"),
                       compress="lzw", tiled=True, blockxsize=256, blockysize=256)
        # tiled 要求边长 ≥ 16 且块不大于影像，小图退回条带写入
        if ds.width < 256 or ds.height < 256:
            profile.update(tiled=False)
            profile.pop("blockxsize", None)
            profile.pop("blockysize", None)
        if "interleave" in profile:
            profile.pop("interleave")     # 单波段无交错概念，留着部分 GDAL 版本会报错
        out = {}
        for i in range(ds.count):
            band = sem[i] if i < len(sem) else None
            if not band:
                continue          # alpha 或超出语义范围：丢弃
            path = os.path.join(out_dir, f"{scene_id}_{band}.tif")
            data = ds.read(i + 1).astype(np.float32)
            nd = ds.nodata
            if nd is not None:
                data[np.isclose(data, nd)] = np.nan
            data = data * np.float32(scale)
            with rasterio.open(path, "w", **profile) as dst:
                dst.write(data, 1)
            out[band] = path
    return out


def _preview_png(bands: dict, root: str) -> str | None:
    """真彩色预览：用户靠它一眼判断波段顺序对不对"""
    try:
        import rasterio
        from .indices.utils import downsample_rgb, save_png
    except Exception:
        return None
    keys = [k for k in ("red", "green", "blue") if k in bands]
    if not keys:
        return None
    try:
        arrs = []
        for k in keys:
            with rasterio.open(bands[k]) as ds:
                scale = max(1, max(ds.width, ds.height) // 1600)
                a = ds.read(1, out_shape=(max(1, ds.height // scale),
                                         max(1, ds.width // scale))).astype(np.float32)
                if ds.nodata is not None:
                    a[np.isclose(a, ds.nodata)] = np.nan
            arrs.append(a)
        if len(arrs) == 1:
            arrs = arrs * 3
        elif len(arrs) == 2:
            arrs = arrs + [arrs[0]]
        stack = np.stack(arrs[:3], axis=-1)
        # P2~P98 稳健拉伸：与 buildings._rgb_u8 同一策略，避免整幅偏灰发黑
        out = np.zeros(stack.shape, dtype=np.uint8)
        for i in range(3):
            b = stack[..., i]
            v = b[np.isfinite(b)]
            if v.size == 0:
                continue
            lo, hi = (float(x) for x in np.percentile(v, (2, 98)))
            if not (hi > lo):
                hi = lo + 1e-6
            s = np.clip((b - lo) / (hi - lo), 0.0, 1.0)
            out[..., i] = (np.nan_to_num(s, nan=0.0) * 255).astype(np.uint8)
        png = os.path.join(root, "preview_rgb.png")
        save_png(downsample_rgb(out), png)
        return png
    except Exception:
        return None


def import_tif(src: str, name: str | None = None, band_order: str | None = None,
               source: str = "upload", date: str | None = None,
               scene_id: str | None = None, root_base: str | None = None) -> dict:
    """导入单个多波段（或单波段）GeoTIFF，注册为可处理场景。

    返回 dict 含 scene / bands / order / preview / warnings，供接口与前端展示。
    """
    from . import config, indexer

    if not os.path.isfile(src):
        raise RuntimeError("文件不存在")
    info = probe(src)
    if not info["count"]:
        raise RuntimeError("影像不含任何波段")

    sid = scene_id or _safe_id(name or os.path.basename(src))
    base = root_base or os.path.join(config.UPLOAD_DIR, sid)
    if os.path.isdir(base):
        # 同一文件重复导入：覆盖旧目录，避免残留上一次的波段文件干扰 scan
        import shutil
        shutil.rmtree(base, ignore_errors=True)
    os.makedirs(base, exist_ok=True)

    bands = split_bands(src, base, sid, band_order, info=info)
    used_order = (band_order or "").strip().lower() or info["suggest_order"]
    scale, scale_note = _value_scale(info)

    warnings = []
    if scale != 1.0:
        warnings.append(f"已按 {scale_note}；下游按反射率量纲处理")
    if "nir" not in bands:
        warnings.append("没有近红外波段：可做建筑提取（亮度兜底），无法计算 NDVI/RSEI 等植被指数")
    if set(bands) == {"red"}:
        warnings.append("仅单波段灰度影像：真彩色合成为灰度复制，建筑边界可提取但颜色信息缺失")
    alpha_like = [b["index"] for b in info["bands"] if b.get("unique_2")]
    if alpha_like:
        warnings.append(f"第 {alpha_like} 波段只有 2 个取值，疑似 alpha 蒙版；"
                        "若真彩色预览出现异常透明/纯色区域，请改选其他波段顺序")

    d = date or _dt.date.today().isoformat()
    scene = indexer.register_scene(
        sid, source=source, date=d, cloud=None, root=base,
        name=name or os.path.basename(src), bands_override=bands)

    preview = _preview_png(bands, base)
    return {
        "scene": scene,
        "scene_id": sid,
        "bands": {k: os.path.basename(v) for k, v in bands.items()},
        "band_order": used_order,
        "order_label": BAND_ORDERS.get(used_order, ("自定义",))[0],
        "scale": scale,
        "scale_note": scale_note,
        "probe": info,
        "preview": preview,
        "warnings": warnings,
    }
