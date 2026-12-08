"""训练样本/伪标签构建：三条通道，按可用性优先

1) tree 引导（默认、零标注可用）：用知识决策树高置信像元作伪标签，
   形态学侵蚀去边界 + 每类分层抽样上限，立即可训练。
2) local 本地标签：用户上传的 label GeoTIFF，须与影像同网格/可重采样对齐，
   nearest 保类别码，CRS/分辨率/bounds 覆盖校验，失配拒收。
3) worldcover 在线 COG（可选）：ESA WorldCover v200 按 AOI 开窗取子集，
   实测地址 esa-worldcover.s3.eu-central-1.amazonaws.com；缺网络时抛错由上层降级。

类别映射（专家核实）：
  WorldCover v200: 10→1森林 20→2灌丛 30→3草地 40→5农田 50→6城镇
                    80/90→4湿地水体 95→1红树林(森林) 60裸地/70冰雪/100苔藓→0剔除
"""
import numpy as np

# 类别编码与名称（0=未分类）
CLASSES = [0, 1, 2, 3, 4, 5, 6]
N_CLASSES = 7
CLASS_NAMES = {0: "未分类", 1: "森林", 2: "灌丛", 3: "草地",
               4: "湿地/水体", 5: "农田", 6: "城镇建设用地"}

WC_MAP = {10: 1, 20: 2, 30: 3, 40: 5, 50: 6, 80: 4, 90: 4, 95: 1}


def _remap_labels(label: np.ndarray, mapping: dict) -> np.ndarray:
    """原类别码 → 本项目 0..6（未列入映射的置 0）"""
    out = np.zeros(label.shape, np.uint8)
    for src, dst in mapping.items():
        out[label == src] = dst
    return out


def _erode_boundaries(codes: np.ndarray, iterations: int = 1) -> np.ndarray:
    """逐类形态学侵蚀去边界，减少伪标签边界噪声（专家裁决必做）"""
    try:
        from scipy import ndimage
        out = np.zeros_like(codes)
        st = ndimage.generate_binary_structure(2, 1)
        for c in CLASSES[1:]:
            mask = codes == c
            if not mask.any():
                continue
            eroded = ndimage.binary_erosion(mask, structure=st,
                                            iterations=iterations)
            out[eroded] = c
        return out
    except Exception:
        return codes.copy()


def stratified_sample(rows: np.ndarray, cols: np.ndarray, labels: np.ndarray,
                      max_per_class: int = 20000, max_total: int = 100000,
                      block_size: int = 3, seed: int = 42,
                      erode: bool = True, codes: np.ndarray | None = None,
                      shape: tuple | None = None) -> dict:
    """分层抽样：每类上限 + 总数上限 + 空间去重（每 block_size 格限样本）。

    rows/cols/labels 为候选像元索引与伪标签（一维等长）。
    返回 {rows, cols, y, per_class}，供 features_ml.stack_matrix 抽特征。
    """
    from .accuracy import spatial_block_ids
    rng = np.random.default_rng(seed)
    if codes is not None and erode and shape is not None:
        cleaned = _erode_boundaries(codes, 1)
        keep = cleaned[rows, cols] == labels
        rows, cols, labels = rows[keep], cols[keep], labels[keep]

    sel_r, sel_c, sel_y = [], [], []
    per_class = {}
    cap = max_per_class
    for c in CLASSES[1:]:
        idx = np.nonzero(labels == c)[0]
        if idx.size == 0:
            per_class[c] = 0
            continue
        # 空间去重：每个空间块只保留 1 个候选（减轻空间自相关导致的虚高）
        bid = spatial_block_ids(rows[idx], cols[idx], block_size)
        _, first = np.unique(bid, return_index=True)
        idx = idx[first]
        if idx.size > cap:
            idx = rng.choice(idx, cap, replace=False)
        sel_r.append(rows[idx])
        sel_c.append(cols[idx])
        sel_y.append(np.full(idx.size, c, np.uint8))
        per_class[c] = int(idx.size)
    if not sel_r:
        return {"rows": np.array([], int), "cols": np.array([], int),
                "y": np.array([], np.uint8), "per_class": per_class}
    r = np.concatenate(sel_r)
    c = np.concatenate(sel_c)
    y = np.concatenate(sel_y)
    if r.size > max_total:
        pick = rng.choice(r.size, max_total, replace=False)
        r, c, y = r[pick], c[pick], y[pick]
    return {"rows": r, "cols": c, "y": y, "per_class": per_class}


def samples_from_tree(scene_id: str, bbox=None, gopts=None, adjust=None,
                      clip=None, min_conf: float = 0.7,
                      max_per_class: int = 20000, max_total: int = 100000,
                      seed: int = 42) -> dict:
    """通道1：决策树高置信像元作伪标签（零标注可用）。

    复用 classify.features/apply_rules 得到 codes+conf，只取 conf>=min_conf 且
    命中的像元，再分层抽样。返回样本索引字典 + source 说明。
    """
    from . import classify as dt
    from .rules import clean_rules, default_rules
    feats, prof = dt.features(scene_id, bbox, gopts, None, adjust, clip)
    cfg = clean_rules(None, None)
    compiled = dt.compile_rules(cfg["rules"], set(feats.keys()))
    shape = (prof["height"], prof["width"])
    codes, conf = dt.apply_rules(feats, compiled, shape, cfg["min_conf"])
    # 高置信且已分类（apply_rules 已把低置信置 0）
    valid = (codes > 0) & (conf >= min_conf)
    rows, cols = np.nonzero(valid)
    labels = codes[rows, cols]
    out = stratified_sample(rows, cols, labels, max_per_class, max_total,
                            erode=False, seed=seed)   # conf 已过滤，无需再侵蚀
    out["source"] = "tree"
    out["shape"] = shape
    out["n_valid"] = int(valid.sum())
    return out


def samples_from_local(label_path: str, shape: tuple, transform, crs,
                       max_per_class: int = 20000, max_total: int = 100000,
                       seed: int = 42) -> dict:
    """通道2：本地标签 GeoTIFF（须与影像同网格）。校验通过后分层抽样。

    同网格判定：shape 一致 + transform 六参数一致 + CRS 一致；不满足即拒收。
    """
    import rasterio as rio
    with rio.open(label_path) as ds:
        if (ds.height, ds.width) != shape:
            raise ValueError(f"标签栅格尺寸 {ds.height}x{ds.width} ≠ 影像 {shape}")
        if tuple(ds.transform) != tuple(transform):
            raise ValueError("标签栅格地理变换与影像不一致，请重采样到同网格")
        if crs and str(ds.crs) != str(crs):
            raise ValueError(f"标签 CRS {ds.crs} ≠ 影像 {crs}")
        raw = ds.read(1)
    codes = _remap_labels(raw, {c: c for c in CLASSES})
    rows, cols = np.nonzero(codes > 0)
    out = stratified_sample(rows, cols, codes[rows, cols], max_per_class,
                            max_total, seed=seed, erode=True,
                            codes=codes, shape=shape)
    out["source"] = "local"
    out["shape"] = shape
    out["n_valid"] = int((codes > 0).sum())
    return out


def worldcover_tile(lat: float, lon: float) -> str:
    """由经纬度中心算 WorldCover 3° tile 名（3 的倍数格网左下角）。"""
    import math
    la = math.floor(lat / 3) * 3
    lo = math.floor(lon / 3) * 3
    ns = "N" if la >= 0 else "S"
    ew = "E" if lo >= 0 else "W"
    return f"{ns}{abs(la):02d}{ew}{abs(lo):03d}"


def wc_cog_url(lat: float, lon: float) -> str:
    tile = worldcover_tile(lat, lon)
    return ("https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/"
            f"map/ESA_WorldCover_10m_2021_v200_{tile}_Map.tif")


def _scene_center_lonlat(profile: dict) -> tuple[float, float]:
    """从栅格 profile 的 transform + crs 反算中心点经纬度（EPSG:4326）"""
    from rasterio.transform import xy
    from rasterio.warp import transform as warp_transform
    h, w = int(profile["height"]), int(profile["width"])
    tr = profile["transform"]
    x, y = xy(tr, h / 2.0, w / 2.0)
    crs = profile.get("crs")
    if crs is None:
        return float(x), float(y)
    lon, lat = warp_transform(crs, "EPSG:4326", [x], [y])
    return float(lon[0]), float(lat[0])


def samples_from_worldcover(source_tif: str | dict, *, bbox=None,
                            max_per_class: int = 20000, max_total: int = 100000,
                            block_size: int = 3, seed: int = 42,
                            timeout: int = 20, retries: int = 3,
                            cache_dir: str | None = None,
                            version: str = "v200", year: int = 2021,
                            on_error: str = "raise") -> dict:
    """通道3（可选）：ESA WorldCover v200 在线 COG 开窗取伪标签。

    source_tif: 源影像 GeoTIFF 路径或其 rasterio profile（决定目标网格）。
    bbox: (minLon, minLat, maxLon, maxLat, EPSG:4326) 可选，用于指定中心 tile；
          不给则从 source_tif 的中心点推算。
    取数：/vsicurl 开窗 + WarpedVRT 重采样到源网格（nearest 保类别码）→
          WC_MAP 重映射 → 边界腐蚀 → 分层抽样。
    缓存：cache_dir/{tile}/{version}/{grid}.npy，命中即离线复用。
    失败：on_error="tree" 时不在此处取数（由上层 ml.train 决策降级），
          默认 "raise" 抛出，交由调用方 try/except 降级。
    """
    import hashlib
    import os
    import rasterio as rio
    from rasterio.enums import Resampling
    from rasterio.vrt import WarpedVRT

    if isinstance(source_tif, str):
        with rio.open(source_tif) as ds:
            prof = ds.profile
    else:
        prof = dict(source_tif)
    height, width = int(prof["height"]), int(prof["width"])
    transform = prof["transform"]
    crs = prof.get("crs")
    if bbox:
        lon = (float(bbox[0]) + float(bbox[2])) / 2.0
        lat = (float(bbox[1]) + float(bbox[3])) / 2.0
    else:
        lon, lat = _scene_center_lonlat(prof)
    tile = worldcover_tile(lat, lon)
    url = ("https://esa-worldcover.s3.eu-central-1.amazonaws.com/"
           f"{version}/{year}/map/ESA_WorldCover_10m_{year}_{version}_{tile}_Map.tif")

    grid_key = hashlib.md5(
        f"{height}x{width}|{tuple(transform)}|{crs}".encode()).hexdigest()[:16]
    cache = None
    if cache_dir:
        cache = os.path.join(cache_dir, tile, version, f"{grid_key}.npy")
        if os.path.exists(cache):
            codes = np.load(cache)
            rows, cols = np.nonzero(codes > 0)
            out = stratified_sample(rows, cols, codes[rows, cols],
                                    max_per_class, max_total, block_size,
                                    seed, erode=False)
            out.update({"source": "worldcover", "tile": tile, "version": version,
                        "shape": (height, width), "n_valid": int((codes > 0).sum()),
                        "cache_hit": True})
            return out

    env = rio.Env(GDAL_HTTP_TIMEOUT=str(timeout),
                  GDAL_HTTP_MAX_RETRY=str(retries),
                  AWS_NO_SIGN_REQUEST="YES",
                  GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR")
    with env:
        with rio.open("/vsicurl/" + url) as src:
            with WarpedVRT(src, crs=crs, transform=transform,
                           width=width, height=height,
                           resampling=Resampling.nearest) as vrt:
                raw = vrt.read(1)
    codes = _erode_boundaries(_remap_labels(raw, WC_MAP), 1)
    if cache:
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        np.save(cache, codes)
    rows, cols = np.nonzero(codes > 0)
    out = stratified_sample(rows, cols, codes[rows, cols],
                            max_per_class, max_total, block_size, seed,
                            erode=False)
    out.update({"source": "worldcover", "tile": tile, "version": version,
                "shape": (height, width), "n_valid": int((codes > 0).sum()),
                "cache_hit": False})
    return out
