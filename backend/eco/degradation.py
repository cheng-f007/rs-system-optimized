"""四期：土壤沙化/盐渍化/侵蚀风险代理指标（表观/风险，非实测非反演）

专家裁决：盐渍化/沙化/侵蚀只做代理。传感器自适应按 swir1 是否存在判定：
  - 有 SWIR（Landsat/S2）：BSI、NDSI=(SWIR1−NIR)/(SWIR1+NIR) 可用
  - 四波段（GF/SV1）：BSI4B=(RED−BLUE)/(RED+BLUE)、SI=(RED−BLUE)/(RED+BLUE) 代理
每指标输出带 proxy=true / statement / applicable_sensors / limitation。
"""
import numpy as np

DEG_LABELS = {
    "sand": {0: "无效/未判", 1: "低风险", 2: "中风险", 3: "高风险", 4: "极高风险"},
    "salt": {0: "无效/未判", 1: "低风险", 2: "中风险", 3: "高风险", 4: "极高风险"},
    "erosion": {0: "无效/未判", 1: "低风险", 2: "中风险", 3: "高风险", 4: "极高风险"},
}
# 干旱区暖色梯度（低→高：绿→黄→橙→红→深红）
DEG_COLORS = {
    "sand": {0: "#E0E0E0", 1: "#AED581", 2: "#FFD54F", 3: "#FB8C00", 4: "#C62828"},
    "salt": {0: "#E0E0E0", 1: "#B3E5FC", 2: "#4FC3F7", 3: "#FFB74D", 4: "#B71C1C"},
    "erosion": {0: "#E0E0E0", 1: "#C5E1A5", 2: "#FFE082", 3: "#EF6C00", 4: "#880E4F"},
}
DEG_THRESHOLDS = {
    "sand_swir": {"bsi": [0.00, 0.10, 0.20], "ndvi_max": [0.40, 0.35, 0.25], "fvc_max": [0.45, 0.35, 0.25]},
    "sand_4b": {"bsi4b": [0.05, 0.12, 0.20], "ndvi_max": [0.40, 0.35, 0.25], "fvc_max": [0.45, 0.35, 0.25]},
    "salt_swir": {"ndsi": [0.02, 0.08, 0.15], "si": [0.15, 0.25, 0.35], "ndvi_max": 0.30},
    "salt_4b": {"si": [0.20, 0.35, 0.50], "ndvi_max": 0.30},
    "erosion": {"ers": [0.25, 0.50, 0.75]},
}
BOUNDARY = {
    "sand": {"proxy": True, "statement": "沙化表观/风险代理，非实测沙化面积/非反演",
             "applicable_sensors": ["Landsat C2 L2", "Sentinel-2 L2A", "GF-1/2/6", "高景SV1"],
             "limitation": "与城镇/采坑/裸土同源，需掩膜 ECO=4/6 与矿业层；无 SWIR 用 BSI4B 精度下降"},
    "salt": {"proxy": True, "statement": "盐渍化表观/风险代理，非实测含盐量/非反演",
             "applicable_sensors": ["Landsat C2 L2", "Sentinel-2 L2A", "GF-1/2/6(可疑级)", "高景SV1(可疑级)"],
             "limitation": "无 SWIR 仅红蓝 SI 只能出可疑级；植被覆盖区被掩盖标未判；需土壤/电导率实测标定"},
    "erosion": {"proxy": True, "statement": "侵蚀风险定性分级，非 RUSLE 侵蚀模数（缺 R/K/LS/P）",
                "applicable_sensors": ["Landsat C2 L2", "Sentinel-2 L2A", "GF-1/2/6", "高景SV1"],
                "limitation": "仅 C 因子（FVC）+ 裸土代理；无 DEM 缺 LS、无气象缺 R；可选 dem_path 追加坡度"},
}


def degradation_payload() -> dict:
    return {"indicators": list(DEG_LABELS), "labels": DEG_LABELS,
            "colors": DEG_COLORS, "thresholds": DEG_THRESHOLDS,
            "boundary": BOUNDARY}


def _grade(v: np.ndarray, breaks: list) -> np.ndarray:
    """连续值→等级 1..4（<b1=1, b1~b2=2, b2~b3=3, >=b3=4）"""
    out = np.ones(v.shape, np.uint8)
    for i, b in enumerate(breaks, start=2):
        out = np.where(v >= b, i, out).astype(np.uint8)
    return out


def features(scene_id: str, bbox=None, gopts=None, adjust=None, clip=None,
             dem_path: str | None = None) -> tuple[dict, dict]:
    """按需计算退化指标所需特征：NDVI/FVC/BSI + 反射率波段（SWIR 可用时）"""
    from ..indices.pipeline import compute_array, _prepare, get_scene
    sc = get_scene(scene_id)
    if not sc:
        raise RuntimeError(f"场景 {scene_id} 不存在")
    bands = sc.get("bands") or {}
    sensor = "SWIR" if ("swir1" in bands) else "4B"
    feats, prof = {}, None
    for idx in ("NDVI", "FVC", "BSI"):
        try:
            p = {"formula": "evi2"} if idx == "EVI" else None
            arr, pr = compute_array(scene_id, idx, bbox, p, gopts, adjust, clip)
            feats[idx] = arr
            prof = pr
        except Exception:
            pass
    if prof is None:
        raise RuntimeError("无法计算退化基础特征（NDVI/FVC/BSI 均失败）")
    ctx = _prepare(sc, bbox, gopts or {}, None, clip, adjust)
    for key in ("red", "blue", "nir", "swir1"):
        try:
            feats[key] = ctx.refl(key)
        except Exception:
            feats[key] = None
    if dem_path:
        try:
            import rasterio as rio
            with rio.open(dem_path) as ds:
                feats["dem"] = ds.read(1)
        except Exception:
            feats["dem"] = None
    feats["_sensor"] = sensor
    return feats, prof


def _mask_urban_water(feats: dict, codes: np.ndarray | None) -> np.ndarray:
    """有效掩膜：排除水体/城镇（退化指标不与建筑/水体混淆）"""
    m = np.isfinite(feats.get("NDVI", np.array(0)))
    if codes is not None and codes.shape == m.shape:
        m &= ~np.isin(codes, [4, 6])
    return m


def grade_sand(feats: dict, codes: np.ndarray | None) -> np.ndarray:
    sensor = feats["_sensor"]
    ndvi, fvc = feats.get("NDVI"), feats.get("FVC")
    if sensor == "SWIR":
        bsi = feats.get("BSI")
        if bsi is None:
            raise RuntimeError("BSI 计算失败")
        th = DEG_THRESHOLDS["sand_swir"]
        grade = _grade(bsi, th["bsi"])
        # 高 NDVI/FVC 区降级（植被覆盖不算沙化）
        for lvl, ndmax, fvmax in zip((4, 3, 2), th["ndvi_max"], th["fvc_max"]):
            supp = (ndvi > ndmax) | (fvc > fvmax)
            grade = np.where(supp & (grade >= lvl), lvl - 1, grade).astype(np.uint8)
    else:
        red, blue = feats.get("red"), feats.get("blue")
        if red is None or blue is None:
            raise RuntimeError("四波段缺 RED/BLUE 反射率")
        with np.errstate(divide="ignore", invalid="ignore"):
            bsi4b = (red - blue) / (red + blue)
        th = DEG_THRESHOLDS["sand_4b"]
        grade = _grade(bsi4b, th["bsi4b"])
        for lvl, ndmax, fvmax in zip((4, 3, 2), th["ndvi_max"], th["fvc_max"]):
            supp = (ndvi > ndmax) | (fvc > fvmax)
            grade = np.where(supp & (grade >= lvl), lvl - 1, grade).astype(np.uint8)
    grade[~_mask_urban_water(feats, codes)] = 0
    return grade.astype(np.uint8)


def grade_salt(feats: dict, codes: np.ndarray | None) -> np.ndarray:
    sensor = feats["_sensor"]
    ndvi = feats.get("NDVI")
    red, blue = feats.get("red"), feats.get("blue")
    if red is None or blue is None:
        raise RuntimeError("缺 RED/BLUE 反射率")
    with np.errstate(divide="ignore", invalid="ignore"):
        si = (red - blue) / (red + blue)
    fvc_arr = feats.get("FVC")
    if fvc_arr is None:
        fvc_arr = np.zeros_like(ndvi)
    veg_mask = (ndvi > 0.30) | (fvc_arr > 0.40)
    if sensor == "SWIR" and feats.get("nir") is not None and feats.get("swir1") is not None:
        nir, swir1 = feats["nir"], feats["swir1"]
        with np.errstate(divide="ignore", invalid="ignore"):
            ndsi = (swir1 - nir) / (swir1 + nir)
        th = DEG_THRESHOLDS["salt_swir"]
        grade = np.ones(ndvi.shape, np.uint8)
        for i, b in enumerate((th["si"][0], th["si"][1], th["si"][2]), start=2):
            grade = np.where(si >= b, i, grade).astype(np.uint8)
        # NDSI 交叉提升（盐渍化在 NDSI 高时加重）
        boost = (ndsi > th["ndsi"][2]).astype(np.uint8) * 2 + (ndsi > th["ndsi"][0]).astype(np.uint8)
        grade = np.clip(grade.astype(int) + boost, 1, 4).astype(np.uint8)
    else:
        # 四波段：仅 SI 可疑级（1=低可疑,2=高可疑），不分高中风险
        th = DEG_THRESHOLDS["salt_4b"]
        grade = np.zeros(ndvi.shape, np.uint8)
        grade[si >= th["si"][0]] = 1
        grade[si >= th["si"][1]] = 2
        grade[si >= th["si"][2]] = 2
    grade[(ndvi > DEG_THRESHOLDS.get("salt_swir", {}).get("ndvi_max", 0.30)) & veg_mask] = 0  # 植被掩盖标未判
    grade[~_mask_urban_water(feats, codes)] = 0
    return grade.astype(np.uint8)


def grade_erosion(feats: dict, codes: np.ndarray | None) -> np.ndarray:
    fvc = feats.get("FVC")
    red, blue = feats.get("red"), feats.get("blue")
    if fvc is None:
        raise RuntimeError("FVC 计算失败")
    with np.errstate(divide="ignore", invalid="ignore"):
        bsi4b = ((red - blue) / (red + blue)) if (red is not None and blue is not None) else np.zeros_like(fvc)
    bsi4b = np.nan_to_num(bsi4b, nan=0.0, posinf=1.0, neginf=0.0)
    b_norm = np.clip(bsi4b, 0, 1)
    ers = (1 - np.nan_to_num(fvc, nan=0.0)) * 0.6 + b_norm * 0.4
    grade = _grade(ers, DEG_THRESHOLDS["erosion"]["ers"])
    # 可选坡度增强（dem 已重采样到网格）
    dem = feats.get("dem")
    if dem is not None and dem.shape == ers.shape:
        try:
            gy, gx = np.gradient(dem.astype(np.float32))
            slope = np.degrees(np.arctan(np.hypot(gx, gy)))
            sl_norm = np.clip(slope / 35.0, 0, 1)
            ers = np.clip(ers * 0.7 + sl_norm * 0.3, 0, 1)
            grade = _grade(ers, DEG_THRESHOLDS["erosion"]["ers"])
        except Exception:
            pass
    grade[~_mask_urban_water(feats, codes)] = 0
    return grade.astype(np.uint8)


def _code_stats(codes: np.ndarray, labels: dict, px: float) -> list[dict]:
    # 分母用全部像元（含 0=未判），使各级占比合计 100%；0 的占比即未判比例
    total = int(codes.size)
    out = []
    for c in sorted(labels):
        n = int((codes == c).sum())
        out.append({"code": c, "label": labels[c], "pixels": n,
                    "area_km2": round(n * px, 4),
                    "pct": round(n / max(total, 1) * 100, 2)})
    return out


def assess_degradation(scene_id: str, *, indicators=("sand", "salt", "erosion"),
                       bbox=None, clip=None, gopts=None, adjust=None,
                       dem_path=None, codes: np.ndarray | None = None,
                       pixel_km2_val: float | None = None) -> dict:
    """四期主入口：逐指标分级 + 统计，返回代理声明"""
    from ..indices.pipeline import get_scene
    feats, prof = features(scene_id, bbox, gopts, adjust, clip, dem_path)
    sc = get_scene(scene_id) or {}
    px = pixel_km2_val or (abs(float(prof["transform"][0]) * float(prof["transform"][4])) / 1e6)
    graders = {"sand": grade_sand, "salt": grade_salt, "erosion": grade_erosion}
    out = {"scene_id": scene_id, "date": sc.get("date"),
           "source": sc.get("source"), "sensor_mode": feats["_sensor"],
           "indicators": {}, "missing": [], "note": "四期退化指标均为表观/风险代理，非实测非反演；阈值经验值待标定"}
    for ind in indicators:
        try:
            g = graders[ind](feats, codes)
            labels = DEG_LABELS[ind]
            out["indicators"][ind] = {
                "proxy": True, "formula": BOUNDARY[ind]["statement"],
                "sensor_mode": feats["_sensor"],
                "classes": _code_stats(g, labels, px),
                "codes": g, "boundary": BOUNDARY[ind],
            }
        except Exception as e:
            out["missing"].append({"indicator": ind, "reason": str(e)})
    return out
