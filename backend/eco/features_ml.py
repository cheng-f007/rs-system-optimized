"""机器学习分类特征工程：统一特征顺序，缺失维度填 NaN（LightGBM 原生处理）

专家裁决：
  - 公共特征（所有光学传感器可得）：NDVI/FVC/EVI/SAVI/NDWI/BSI4B + 蓝绿红近红反射率
    + NDVI 局部方差纹理（不上 GLCM，先用轻量局部方差/形态学梯度）；
  - 扩展特征（有 SWIR/热红外时）：MNDWI/BSI/LST；
  - 缺失特征填 NaN 不用哨兵值（LightGBM 原生 NaN 分支），训练/推理缺失模式一致；
  - 特征顺序固定为 FEATURE_ORDER，模型 meta 记录，推理严格复用。
"""
import numpy as np

# 固定特征顺序（模型与推理必须一致）
PUBLIC_FEATURES = [
    "NDVI", "FVC", "EVI", "SAVI", "NDWI", "BSI4B",
    "BLUE", "GREEN", "RED", "NIR",
    "NDVI_TEX",            # NDVI 3×3 局部方差（纹理/异质性）
]
EXT_FEATURES = ["MNDWI", "BSI", "LST"]      # 需 SWIR / 热红外
FEATURE_ORDER = PUBLIC_FEATURES + EXT_FEATURES


def _local_variance(arr: np.ndarray, size: int = 3) -> np.ndarray:
    """局部方差纹理（轻量替代 GLCM，专家裁决）"""
    try:
        from scipy import ndimage
        mean = ndimage.uniform_filter(arr, size=size)
        mean_sq = ndimage.uniform_filter(arr * arr, size=size)
        var = np.maximum(mean_sq - mean * mean, 0).astype(np.float32)
        return np.sqrt(var)
    except Exception:
        return np.zeros_like(arr, np.float32)


def build_feature_arrays(scene_id: str, bbox=None, gopts=None, adjust=None,
                         clip=None) -> tuple[dict, dict, list[str]]:
    """计算该场景全部可得特征，返回 (feats{H×W}, profile, feature_names)。

    缺失维度填 NaN；feature_names 恒为 FEATURE_ORDER（顺序固定）。
    """
    from ..indices.pipeline import compute_array, _prepare, get_scene
    sc = get_scene(scene_id)
    if not sc:
        raise RuntimeError(f"场景 {scene_id} 不存在")
    bands = sc.get("bands") or {}
    has_swir = "swir1" in bands
    feats: dict[str, np.ndarray] = {}
    prof = None
    shape = None

    # 1) 指数类（compute_array）
    idx_reqs = ["NDVI", "FVC", "EVI", "SAVI", "NDWI"]
    if has_swir:
        idx_reqs += ["MNDWI", "BSI"]
    # LST 需热红外：仅尝试，失败填 NaN
    idx_reqs += ["LST"]
    for idx in idx_reqs:
        try:
            arr, p = compute_array(scene_id, idx, bbox, None, gopts, adjust, clip)
            feats[idx] = arr.astype(np.float32)
            prof = p
            shape = arr.shape
        except Exception:
            pass
    if prof is None or shape is None:
        raise RuntimeError("无法计算任何基础特征（NDVI/FVC/EVI/SAVI/NDWI 均失败）")

    # 2) 原始反射率波段 + BSI4B（走 _prepare，与 classify.features 一致）
    try:
        ctx = _prepare(sc, bbox, gopts or {}, None, clip, adjust)
        raw = {}
        for key in ("blue", "green", "red", "nir", "swir1"):
            try:
                raw[key] = ctx.refl(key)
            except Exception:
                raw[key] = None
        for key in ("blue", "green", "red", "nir"):
            r = raw.get(key)
            feats[key.upper()] = (r.astype(np.float32) if r is not None
                                  else np.full(shape, np.nan, np.float32))
        blue, red = raw.get("blue"), raw.get("red")
        if blue is not None and red is not None:
            with np.errstate(divide="ignore", invalid="ignore"):
                feats["BSI4B"] = ((red - blue) / (red + blue)).astype(np.float32)
        else:
            feats["BSI4B"] = np.full(shape, np.nan, np.float32)
    except Exception:
        for key in ("BLUE", "GREEN", "RED", "NIR", "BSI4B"):
            feats.setdefault(key, np.full(shape, np.nan, np.float32))

    # 3) MNDWI/BSI 缺失（四波段传感器）填 NaN
    for key in ("MNDWI", "BSI", "LST"):
        feats.setdefault(key, np.full(shape, np.nan, np.float32))

    # 4) NDVI 局部方差纹理
    ndvi = feats.get("NDVI")
    feats["NDVI_TEX"] = (_local_variance(ndvi, 3) if ndvi is not None
                         else np.full(shape, np.nan, np.float32))

    # 5) 统一形状对齐（防御性：某些指数降采样后形状可能不同）
    for k in list(feats):
        if feats[k].shape != shape:
            feats[k] = np.full(shape, np.nan, np.float32)

    prof["_sensor"] = "SWIR" if has_swir else "4B"
    return feats, prof, list(FEATURE_ORDER)


def stack_matrix(feats: dict, rows: np.ndarray, cols: np.ndarray,
                 feature_names: list[str] | None = None) -> np.ndarray:
    """按像元索引抽取特征矩阵 (N, F)，供训练/推理共用。"""
    names = feature_names or FEATURE_ORDER
    n = len(rows)
    X = np.empty((n, len(names)), np.float32)
    for j, name in enumerate(names):
        arr = feats.get(name)
        if arr is None:
            X[:, j] = np.nan
        else:
            X[:, j] = arr[rows, cols]
    return X
