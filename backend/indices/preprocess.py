"""指数计算前的预处理：辐射定标 + 大气校正

流程对齐 ENVI / Sen2Cor 的标准做法（DN → 辐亮度 → 反射率 → 地表反射率）：

1) 辐射定标（radiometric calibration）
   · 辐亮度  L = ML·DN + AL                     单位 W·m⁻²·sr⁻¹·µm⁻¹（仅 L1 产品有意义）
   · Landsat C2 L2（SR）：ρ = DN×2.75e-5 − 0.2   —— 产品已含 LaSRC 大气校正
   · Landsat C2 L1（TOA）：ρ = (Mρ·DN + Aρ) / sin(θ_SE)
     —— C2 的反射率系数是固定值（与场景无关），必须再做太阳高度角归一；
        等价核验式：ρ = π·L·d² / (ESUN·cosθ_s)，d 为日地距离因子（用于定标自检）
   · Sentinel-2 L2A（BOA）：ρ = (DN + BOA_ADD_OFFSET) / 10000
   · Sentinel-2 L1C（TOA）：ρ = DN / 10000

2) 大气校正（atmospheric correction）
   · rt       —— 简化辐射传输（6S / MODTRAN 思路）：逐波段 Rayleigh 散射
                 （Hansen-Travis）+ 气溶胶散射（能见度 Koschmieder 关系、Ångström
                 波长指数、Henyey-Greenstein 相函数）+ 臭氧 Chappuis 吸收 + 高程
                 气压修正，按太阳天顶角扣除路径辐射并除以大气透过率反演地表反射率
   · dos      —— 暗像元法：逐波段取 pct 分位的暗像元作为路径辐射并减去
   · dos_swir —— 以 SWIR1 暗像元估算气溶胶，按 λ^(-α) 外推到其他波段

说明：本系统下载的 Sentinel-2 L2A / Landsat C2 L2 本身就是官方完成辐射定标
与大气校正的地表反射率产品，`mode="product"` 时不做任何额外处理（与原行为完全
一致）。`mode="atcorr"` 在 L2 产品上是「残余大气校正」（去除两期气溶胶差异带来的
整体偏移，常用于时序/差值对比）；对 L1 产品则是从 TOA 反射率反演近地表反射率，
此时推荐 `method="rt"`，能见度 / 大气模型 / 气溶胶模型 / 地面高程参与计算。

注意：`rt` 的输入必须是 TOA 反射率。L2 产品已是地表反射率，再做辐射传输反演等于
二次校正，本模块会自动回退到暗像元残余校正并在报告里注明。
"""
from __future__ import annotations

import math
import os
import re
import xml.etree.ElementTree as ET

import numpy as np

from .utils import REFL_MAX, REFL_MIN, reflectance_invalid, scale_st

REFLECTIVE = ("blue", "green", "red", "nir", "swir1", "swir2")

MODES = {
    "product": "沿用产品自带反射率（不做额外处理）",
    "calib": "仅辐射定标（DN → 辐亮度 / 反射率）",
    "atcorr": "辐射定标 + 大气校正",
}

METHODS = {
    "6s": "6S 辐射传输（专业：逐像元反演 + 气溶胶自反演）",
    "rt": "简化辐射传输 RT（6S 思路，无需外部引擎）",
    "dos": "暗像元法 DOS（逐波段）",
    "dos_swir": "SWIR 参考 DOS（气溶胶外推）",
}

# 波段中心波长（µm），用于气溶胶散射的波长依赖外推、Rayleigh/臭氧光学厚度
LAMBDA = {
    "landsat": {"blue": 0.482, "green": 0.561, "red": 0.655, "nir": 0.865,
                "swir1": 1.609, "swir2": 2.201},
    "sentinel": {"blue": 0.492, "green": 0.560, "red": 0.665, "nir": 0.833,
                 "swir1": 1.610, "swir2": 2.190},
    # 高分系列 GF-1/2/6 多光谱中心波长（µm，PMS/WFV 通用标称值）
    "gf": {"blue": 0.485, "green": 0.555, "red": 0.660, "nir": 0.830,
           "swir1": 1.610, "swir2": 2.190},
}

# 大气顶层太阳辐照度 ESUN（W·m⁻²·µm⁻¹，Landsat 8/9 OLI 波段平均）
# 由 MTL 的辐亮度/反射率系数反推校核：B2 1981、B3 1825、B4 1539、B5 942、B6 234、B7 79，
# 与本表偏差约 1–3%（差异来自 USGS 采用的辐照度源与日地距离约定）
ESUN = {"landsat": {1: 1896.0, 2: 2028.0, 3: 1869.0, 4: 1571.0, 5: 951.0,
                    6: 247.0, 7: 85.0}}

LANDSAT_BAND = {"blue": 2, "green": 3, "red": 4, "nir": 5, "swir1": 6, "swir2": 7}
S2_BAND = {"blue": 2, "green": 3, "red": 4, "nir": 8, "swir1": 11, "swir2": 12}

# 大气模型：臭氧柱含量（atm-cm）、可降水（g/cm²，仅作说明）
ATMO_MODELS = {
    "tropical": {"label": "Tropical 热带", "o3": 0.25, "wv": 4.1},
    "mls": {"label": "Mid-Latitude Summer 中纬夏季", "o3": 0.31, "wv": 2.9},
    "mlw": {"label": "Mid-Latitude Winter 中纬冬季", "o3": 0.36, "wv": 1.1},
    "sas": {"label": "Sub-Arctic Summer 亚寒带夏季", "o3": 0.33, "wv": 2.1},
    "saw": {"label": "Sub-Arctic Winter 亚寒带冬季", "o3": 0.40, "wv": 0.4},
}

# 气溶胶模型：Ångström 波长指数 α、单次散射反照率、HG 不对称因子
# desert：80% dust-like（6S IAER=4 口径），大粒子、α 低——矿区西北
# 干旱高粉尘场景用 rural（细粒子 α=1.3）会低估蓝光散射、高估红光外推
AEROSOL_MODELS = {
    "rural": {"label": "Rural 乡村/山地", "alpha": 1.3, "ssa": 0.96, "g": 0.70},
    "urban": {"label": "Urban 城市/工业", "alpha": 1.3, "ssa": 0.90, "g": 0.70},
    "maritime": {"label": "Maritime 海洋/海岸", "alpha": 0.9, "ssa": 0.99, "g": 0.75},
    "desert": {"label": "Desert 沙漠/沙尘", "alpha": 0.7, "ssa": 0.90, "g": 0.75},
}

# 臭氧吸收系数（每 atm-cm，Chappuis 带量级）
O3_K = {"blue": 0.090, "green": 0.115, "red": 0.075, "nir": 0.012,
        "swir1": 0.0, "swir2": 0.0}

DEFAULT_CFG = {"mode": "product", "method": "6s", "pct": 1.0, "alpha": 1.3,
               "vis": 23.0, "atmo": "mls", "aerosol": "rural", "elev": 0.0,
               "aod": None, "wv": 0.0}

# 路径辐射扣除上限（反射率量级），防止暗像元取到异常值时过度扣除
MAX_PATH_REFL = 0.25

_META_CACHE: dict = {}


# ---------------- 配置 ----------------
def clean_cfg(opts: dict | None) -> dict:
    """取出预处理配置（非法值回落到默认）

    兼容两种键名：全局选项用 `preprocess/pp_method/pp_pct/pp_alpha/pp_vis/...`，
    已清洗过的配置用 `mode/method/pct/alpha/vis/...`（便于反复传入而不失真）。
    """
    opts = opts or {}
    cfg = dict(DEFAULT_CFG)
    mode = str(opts.get("preprocess", opts.get("mode")) or "product").lower()
    cfg["mode"] = mode if mode in MODES else "product"
    method = str(opts.get("pp_method", opts.get("method")) or "6s").lower()
    cfg["method"] = method if method in METHODS else "6s"
    for key, lo, hi in (("pct", 0.1, 10.0), ("alpha", 0.5, 2.0),
                        ("vis", 1.0, 100.0), ("elev", 0.0, 6.0),
                        ("wv", 0.0, 8.0)):
        raw = opts.get("pp_" + key, opts.get(key, DEFAULT_CFG[key]))
        try:
            cfg[key] = float(min(max(float(raw), lo), hi))
        except (TypeError, ValueError):
            pass
    # 气溶胶光学厚度：auto/空 → 由影像暗像元自反演；数值 → 固定 550 nm AOD
    raw = opts.get("pp_aod", opts.get("aod", DEFAULT_CFG["aod"]))
    if raw is None or str(raw).strip().lower() in ("", "auto", "none", "-1"):
        cfg["aod"] = None
    else:
        try:
            cfg["aod"] = float(min(max(float(raw), 0.0), 2.0))
        except (TypeError, ValueError):
            cfg["aod"] = None
    atmo = str(opts.get("pp_atmo", opts.get("atmo", DEFAULT_CFG["atmo"])) or "").lower()
    cfg["atmo"] = atmo if atmo in ATMO_MODELS else DEFAULT_CFG["atmo"]
    aer = str(opts.get("pp_aerosol", opts.get("aerosol",
                                              DEFAULT_CFG["aerosol"])) or "").lower()
    cfg["aerosol"] = aer if aer in AEROSOL_MODELS else DEFAULT_CFG["aerosol"]
    return cfg


def band_no(source: str, key: str) -> int | None:
    table = LANDSAT_BAND if source == "landsat" else S2_BAND
    return table.get(key)


def _pick(d: dict | None, bn, default: float) -> float:
    try:
        if d and bn in d and d[bn] is not None:
            return float(d[bn])
    except (TypeError, ValueError):
        pass
    return float(default)


def _opt(d: dict | None, bn, default=None):
    """取可选系数（缺失返回 None，而不是硬回落到默认值）"""
    if not d or bn not in d or d[bn] is None:
        return default
    try:
        return float(d[bn])
    except (TypeError, ValueError):
        return default


def _sub4(arr):
    """1/16 抽样（用于统计量，避免为报告再分配整幅数组）"""
    a = np.asarray(arr)
    return a[::4, ::4] if a.ndim == 2 else a.reshape(-1)[::4]


# ---------------- 元数据 ----------------
def _num(v: str):
    v = (v or "").strip().strip('"')
    try:
        return float(v) if ("." in v or "E" in v.upper()) else int(v)
    except (TypeError, ValueError):
        return v


def _parse_mtl_txt(path: str) -> dict:
    """Landsat MTL 文本 → 嵌套 dict（按 GROUP 层级）"""
    root: dict = {}
    stack = [root]
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            m = re.match(r"GROUP\s*=\s*(\S+)", s)
            if m:
                d: dict = {}
                stack[-1][m.group(1)] = d
                stack.append(d)
                continue
            if s.startswith("END_GROUP"):
                if len(stack) > 1:
                    stack.pop()
                continue
            if "=" in s:
                k, v = s.split("=", 1)
                stack[-1][k.strip()] = _num(v)
    return root


def _xml_to_dict(el) -> dict:
    d: dict = {}
    for ch in el:
        tag = ch.tag.split("}")[-1]
        sub = _xml_to_dict(ch)
        d[tag] = sub if sub else (ch.text or "").strip()
    return d


def _group(root: dict, name: str, depth: int = 0):
    """递归查找指定名称的 GROUP"""
    if not isinstance(root, dict) or depth > 8:
        return None
    if isinstance(root.get(name), dict):
        return root[name]
    for v in root.values():
        if isinstance(v, dict):
            got = _group(v, name, depth + 1)
            if got is not None:
                return got
    return None


def _value(root: dict, key: str, depth: int = 0):
    """递归查找某个字段（取首次出现）"""
    if not isinstance(root, dict) or depth > 8:
        return None
    if key in root and not isinstance(root[key], dict):
        return root[key]
    for v in root.values():
        if isinstance(v, dict):
            got = _value(v, key, depth + 1)
            if got is not None:
                return got
    return None


def _digit_map(group: dict | None, prefix: str, lo: int = 1, hi: int = 12) -> dict:
    out = {}
    for bn in range(lo, hi + 1):
        v = (group or {}).get(f"{prefix}{bn}")
        if isinstance(v, (int, float)):
            out[bn] = float(v)
    return out


def _read_landsat(root: str) -> dict | None:
    txt = xml = None
    for dirpath, _, files in os.walk(root):
        for fn in files:
            low = fn.lower()
            if low.endswith("_mtl.txt"):
                txt = os.path.join(dirpath, fn)
            elif low.endswith("_mtl.xml") and not xml:
                xml = os.path.join(dirpath, fn)
        if txt:
            break
    for path, kind in ((txt, "MTL.txt"), (xml, "MTL.xml")):
        if not path:
            continue
        try:
            if kind == "MTL.txt":
                tree = _parse_mtl_txt(path)
            else:
                tree = _xml_to_dict(ET.parse(path).getroot())
        except Exception:
            continue
        img = _group(tree, "IMAGE_ATTRIBUTES") or {}
        l2 = _group(tree, "LEVEL2_SURFACE_REFLECTANCE_PARAMETERS") or {}
        l1 = _group(tree, "LEVEL1_RADIOMETRIC_RESCALING") or {}
        therm = _group(tree, "LEVEL1_THERMAL_CONSTANTS") or {}
        se = img.get("SUN_ELEVATION", _value(tree, "SUN_ELEVATION"))
        lats = [img.get(f"CORNER_{c}_LAT_PRODUCT") or _value(tree, f"CORNER_{c}_LAT_PRODUCT")
                for c in ("UL", "UR", "LL", "LR")]
        lats = [float(v) for v in lats if isinstance(v, (int, float))]
        date = _value(tree, "DATE_ACQUIRED") or img.get("DATE_ACQUIRED")
        meta = {
            "source": "landsat",
            "format": kind,
            "path": path,
            "spacecraft": _value(tree, "SPACECRAFT_ID") or img.get("SPACECRAFT_ID"),
            "date": date,
            "level_hint": _value(tree, "PROCESSING_LEVEL") or img.get("PROCESSING_LEVEL"),
            "sun_elevation": float(se) if isinstance(se, (int, float)) else None,
            "sun_azimuth": (float(img["SUN_AZIMUTH"])
                            if isinstance(img.get("SUN_AZIMUTH"), (int, float)) else None),
            "scene_lat": sum(lats) / len(lats) if lats else None,
            "l2": {"mult": _digit_map(l2, "REFLECTANCE_MULT_BAND_"),
                   "add": _digit_map(l2, "REFLECTANCE_ADD_BAND_")},
            "l1": {"refl_mult": _digit_map(l1, "REFLECTANCE_MULT_BAND_"),
                   "refl_add": _digit_map(l1, "REFLECTANCE_ADD_BAND_"),
                   "rad_mult": _digit_map(l1, "RADIANCE_MULT_BAND_"),
                   "rad_add": _digit_map(l1, "RADIANCE_ADD_BAND_")},
            "thermal": {"k1": _pick(_digit_map(therm, "K1_CONSTANT_BAND_"), 10, 0.0) or None,
                        "k2": _pick(_digit_map(therm, "K2_CONSTANT_BAND_"), 10, 0.0) or None},
        }
        meta["doy"] = _doy(meta.get("date"))
        return meta
    return None


def _read_sentinel(root: str) -> dict | None:
    mtd = None
    for dirpath, _, files in os.walk(root):
        for fn in files:
            if fn.upper().startswith("MTD_MSIL"):
                mtd = os.path.join(dirpath, fn)
                break
        if mtd:
            break
    if not mtd:
        return None
    try:
        tree = ET.parse(mtd)
    except Exception:
        return None
    quant = None
    offsets: dict = {}
    ptype = base = start = None
    lat = lon = None
    for el in tree.iter():
        tag = el.tag.split("}")[-1]
        txt = (el.text or "").strip()
        if not txt:
            continue
        if tag in ("QUANTIFICATION_VALUE", "BOA_QUANTIFICATION_VALUE"):
            try:
                quant = float(txt)
            except ValueError:
                pass
        elif tag == "BOA_ADD_OFFSET":
            try:
                offsets[int(el.attrib.get("band_id", -1))] = float(txt)
            except (TypeError, ValueError):
                pass
        elif tag == "PRODUCT_TYPE":
            ptype = txt
        elif tag == "PROCESSING_BASELINE":
            base = txt
        elif tag == "PRODUCT_START_TIME":
            start = txt
        elif tag == "EXT_POS_LIST":
            try:
                nums = [float(x) for x in txt.split()]
                if len(nums) >= 4:
                    lat = sum(nums[0::2]) / max(len(nums[0::2]), 1)
                    lon = sum(nums[1::2]) / max(len(nums[1::2]), 1)
            except ValueError:
                pass
    level_hint = None
    if ptype:
        level_hint = "L2A" if "2A" in ptype else ("L1C" if "1C" in ptype else None)
    sun_el = None
    if lat is not None and lon is not None and start:
        sun_el = solar_elevation(lat, lon, start)
    return {"source": "sentinel", "format": "MTD", "path": mtd,
            "quant": quant or 10000.0, "offsets": offsets,
            "product_type": ptype, "baseline": base, "level_hint": level_hint,
            "sun_elevation": sun_el, "scene_lat": lat, "scene_lon": lon,
            "date": (start or "")[:10] or None,
            "doy": _doy((start or "")[:10]),
            "l1": {}, "l2": {}}


def _doy(date) -> int | None:
    """日期字符串 → 年积日（用于日地距离因子）"""
    s = str(date or "")[:10]
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if not m:
        return None
    import datetime as _dt
    try:
        d = _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return d.timetuple().tm_yday


def solar_elevation(lat: float, lon: float, iso_utc: str) -> float | None:
    """按 NOAA 太阳位置算法由经纬度与 UTC 时间推算太阳高度角（度）

    Sentinel-2 L2A 的 MTD 里没有太阳角度，辐射传输校正需要它。
    """
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})", str(iso_utc))
    if not m:
        return None
    y, mo, dd, hh, mi, ss = (int(x) for x in m.groups())
    doy = _doy(f"{y:04d}-{mo:02d}-{dd:02d}")
    if not doy:
        return None
    hour = hh + mi / 60.0 + ss / 3600.0
    g = 2 * math.pi / 365.0 * (doy - 1 + (hour - 12) / 24.0)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    tst = hour * 60 + eqtime + 4 * lon          # UTC → 真太阳时
    ha = math.radians(tst / 4.0 - 180.0)
    la = math.radians(lat)
    cosz = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(ha)
    cosz = max(min(cosz, 1.0), -1.0)
    return round(90.0 - math.degrees(math.acos(cosz)), 2)


def read_meta(scene: dict) -> dict:
    """读取产品元数据（Landsat MTL / Sentinel MTD），按场景目录缓存"""
    root = scene.get("root") or ""
    if not root or not os.path.isdir(root):
        return {}
    try:
        stamp = os.path.getmtime(root)
    except OSError:
        stamp = 0
    key = (root, stamp)
    if key in _META_CACHE:
        return _META_CACHE[key]
    meta = None
    src = scene.get("source") or ""
    if src == "landsat":
        meta = _read_landsat(root)
    elif src == "sentinel":
        meta = _read_sentinel(root)
    elif src == "gf":
        g = scene.get("gf") or {}

        def _gval(key, default=None):
            v = _num(g.get(key))
            return v if isinstance(v, (int, float)) else default

        # 高分定标系数在 indexer 注册时已从 XML 提取，缓存进 meta
        meta = {"source": "gf", "quant": _gval("quant", 10000.0),
                "gain": g.get("gain"), "offset": g.get("offset"),
                "sun_elevation": _gval("sun_elevation"),
                "level_hint": scene.get("gf_level") or g.get("level"),
                "series": scene.get("gf_series") or g.get("series") or "gf",
                "date": scene.get("date") or g.get("date"), "path": g.get("xml")}
    if meta is None:
        meta = _read_landsat(root) or _read_sentinel(root) or {}
    meta.setdefault("source", src)
    if meta.get("doy") is None:
        meta["doy"] = _doy(meta.get("date"))
    _META_CACHE[key] = meta
    return meta


def detect_level(scene: dict, meta: dict | None = None) -> str:
    """判断产品级别：L1（TOA）/ L2（地表反射率）"""
    name = str(scene.get("name") or scene.get("scene_id") or
               scene.get("product_id") or "").upper()
    # 高分产品名里的 L1A/L2A（如 GF1_PMS1_..._L1A0000123456）
    if scene.get("source") == "gf":
        lvl = str(scene.get("gf_level") or "").upper()
        if not lvl:
            m = re.search(r"_L([12])[A-Z]?\d+", name)
            lvl = f"L{m.group(1)}A" if m else ""
        return "L1" if lvl.startswith("L1") else "L2"
    if re.search(r"_L1[A-Z]{2}_", name) or "MSIL1" in name:
        return "L1"
    if re.search(r"_L2[A-Z]{2}_", name) or "MSIL2" in name:
        return "L2"
    bands = scene.get("bands") or {}
    for p in bands.values():
        base = os.path.basename(p)
        if re.search(r"_SR_B\d+", base, re.I) or re.search(r"_ST_B\d+", base, re.I):
            return "L2"
    hint = str((meta or {}).get("level_hint") or "").upper()
    if hint.startswith("L1"):
        return "L1"
    return "L2"


def recommend_atmo(lat: float | None, month: int | None) -> str:
    """按中心纬度 + 成像月份推荐 MODTRAN 大气模型（对齐 FLAASH 选择表）"""
    if lat is None:
        lat = 35.0
    if not month:
        month = 7
    summer = 4 <= month <= 9
    a = abs(float(lat))
    if a < 30:
        return "tropical"
    if a < 60:
        return "mls" if summer else "mlw"
    return "sas" if summer else "saw"


def scene_month(meta: dict | None) -> int | None:
    s = str((meta or {}).get("date") or "")[:10]
    m = re.match(r"\d{4}-(\d{2})", s)
    return int(m.group(1)) if m else None


def recommend_preprocess(scene: dict, meta: dict | None = None,
                         sixs_available: bool | None = None) -> dict:
    """按产品级别 + 传感器 + 6S 可用性，推荐一套预处理流程。

    规则（与 ENVI / Sen2Cor 的级别语义一致）：
      · L1（TOA）：地表指数必须先辐射定标再做大气校正。
        - Landsat / Sentinel + 6S 引擎可用 → atcorr + 6s（气溶胶自反演，精度最高）
        - Landsat / Sentinel + 无 6S        → atcorr + rt（内置辐射传输近似）
        - 高分 / 其他（无 6S SRF）          → atcorr + dos（暗像元近似）
      · L2（地表反射率）：官方已完成定标与大气校正 → product，避免二次校正。

    返回的 ``mode`` / ``method`` 可直接喂给 ``clean_cfg``；``reason`` / ``basis``
    写进报告，保证自动结果可解释、可审计。用户取消自动匹配后，界面值优先。
    """
    meta = meta if meta is not None else read_meta(scene)
    level = detect_level(scene, meta)
    src = str(scene.get("source") or meta.get("source") or "").lower()
    if sixs_available is None:
        try:
            from . import sixs as _sixs
            sixs_available = bool(_sixs.available())
        except Exception:
            sixs_available = False
    sixs_ok = bool(sixs_available) and src in ("landsat", "sentinel")

    if level == "L1":
        if sixs_ok:
            mode, method = "atcorr", "6s"
            reason = ("L1 产品仅含 TOA 反射率，已自动选择「辐射定标 + 6S 大气校正」"
                      "反演地表反射率（AOD 可由影像暗像元自反演）。")
            basis = "产品级别 L1 + 6S 引擎可用"
        elif src in ("landsat", "sentinel"):
            mode, method = "atcorr", "rt"
            reason = ("L1 产品仅含 TOA 反射率，未检测到 6S 引擎，"
                      "已自动改用内置简化辐射传输 RT 反演地表反射率。")
            basis = "产品级别 L1 + 6S 引擎不可用"
        else:
            mode, method = "atcorr", "dos"
            reason = ("L1 产品仅含 TOA 反射率，当前传感器无 6S 光谱响应支持，"
                      "已自动使用暗像元法做近似大气校正。")
            basis = "产品级别 L1 + 传感器无 6S 支持"
    else:
        mode, method = "product", "6s"
        reason = ("L2 产品已由官方完成辐射定标与大气校正，默认沿用产品地表反射率；"
                  "如需残余校正，可取消自动匹配后手动选择。")
        basis = "产品级别 L2（地表反射率）"

    return {
        "level": level,
        "source": src,
        "mode": mode,
        "method": method,
        "mode_label": MODES.get(mode, mode),
        "method_label": METHODS.get(method, method),
        "reason": reason,
        "basis": basis,
        "sixs_available": bool(sixs_available),
        "auto": True,
    }


def describe(scene: dict, meta: dict | None = None) -> dict:
    """产品级别与定标信息来源的说明（预览接口与界面提示共用）"""
    meta = meta if meta is not None else read_meta(scene)
    level = detect_level(scene, meta)
    rec = recommend_preprocess(scene, meta)
    src = scene.get("source") or meta.get("source") or ""
    if src == "landsat":
        product = meta.get("spacecraft") or "Landsat"
        if meta.get("level_hint"):
            product = f"{product} / {meta['level_hint']}"
    else:
        product = meta.get("product_type") or "Sentinel-2"
        if meta.get("baseline"):
            product = f"{product} / baseline {meta['baseline']}"
    if level == "L2":
        note = ("该产品已是地表反射率（官方完成辐射定标与大气校正）："
                "「辐射定标」只做 DN→反射率换算；选「+大气校正」则额外做残余校正"
                "（6S / RT 反演都会造成二次校正，会自动改用暗像元法）")
    else:
        note = ("该产品为 L1 仅含 TOA 反射率：「辐射定标」得到表观反射率，"
                "「+大气校正」用 6S 辐射传输反演地表反射率（气溶胶可由影像自反演）")
    lat = meta.get("scene_lat")
    try:
        from . import sixs as _sixs
        eng = _sixs.describe()
    except Exception:
        eng = {"available": False, "exe": None}
    return {"level": level, "product": product,
            "meta_source": os.path.basename(meta.get("path") or "") or "内置系数",
            "sun_elevation": meta.get("sun_elevation"),
            "sun_azimuth": meta.get("sun_azimuth"),
            "scene_lat": lat,
            "recommend_atmo": recommend_atmo(lat, scene_month(meta)),
            "recommend_vis": 23.0,
            "recommend_aod": 0.15,
            "recommend": rec,
            "level_basis": rec.get("basis"),
            "sixs": eng,
            "note": note}


# ---------------- 辐射定标 ----------------
def sun_distance(doy: int | None) -> float:
    """日地距离因子 d（天文单位），ρ = π·L·d²/(ESUN·cosθ)"""
    if not doy:
        return 1.0
    return float(1.0 - 0.0167 * math.cos(2 * math.pi * (doy - 93.5) / 365.0))


def to_radiance(dn, key: str, source: str, level: str,
                meta: dict | None = None) -> tuple[np.ndarray | None, dict]:
    """DN → 辐亮度 L = ML·DN + AL（W·m⁻²·sr⁻¹·µm⁻¹）

    只有 L1 产品的 DN 是传感器原始计数；L2 产品的 DN 已是反射率量化值，
    不能再用 L1 辐亮度系数换算，这里直接返回 None。
    """
    meta = meta or {}
    if source != "landsat" or level != "L1":
        return None, {}
    bn = band_no(source, key)
    l1 = meta.get("l1") or {}
    ml = _opt(l1.get("rad_mult"), bn)
    al = _opt(l1.get("rad_add"), bn, 0.0)
    if ml is None:
        return None, {}
    lum = np.asarray(dn, np.float32) * np.float32(ml) + np.float32(al)
    lum = np.where(lum > 0, lum, np.nan).astype(np.float32)
    return lum, {"rad_gain": round(float(ml), 8), "rad_bias": round(float(al), 6),
                 "rad_unit": "W·m⁻²·sr⁻¹·µm⁻¹"}


def toa_from_radiance(lum, key: str, source: str, meta: dict | None = None):
    """辐亮度 → 表观反射率 ρ = π·L·d² / (ESUN·cosθs)（可选核验路径）"""
    meta = meta or {}
    bn = band_no(source, key)
    esun = (ESUN.get(source) or {}).get(bn)
    se = (meta or {}).get("sun_elevation")
    if not esun or not se or lum is None:
        return None
    cosz = max(math.sin(math.radians(float(se))), 0.05)
    d2 = sun_distance(meta.get("doy")) ** 2
    return (np.pi * np.asarray(lum, np.float32) * np.float32(d2)
            / np.float32(esun * cosz)).astype(np.float32)


def calibrate(dn, key: str, source: str, level: str, meta: dict | None = None,
              offset: float = 0.0):
    """DN → 反射率（L2=地表反射率，L1=TOA 反射率），返回 (数组, 记录)

    同时给出辐亮度中间量与「辐亮度反演 TOA」自检值（ENVI 流程里的辐射定标检查）。
    """
    meta = meta or {}
    arr = np.asarray(dn, np.float32)
    bn = band_no(source, key)
    rec = {"band": key, "band_no": bn, "level": level}
    shifted = None   # S2 BOA 偏移后的 DN，无效判定必须在偏移之后做
    # 填充/无效像元：DN≤0 在 C2 系数下必然给出负反射率（L1 为 Aρ/sinθ≈−0.11，
    # L2 为 −0.2），是产品填充值而非地表信号。USGS/Sentinel 的 TIF 不一定声明
    # nodata，不能只靠读取层掩膜，这里统一置 NaN，避免污染暗目标统计与
    # 负值体检（否则整片填充区会被当成「过校正」）。
    if arr.size:
        bad = ~np.isfinite(arr) | (arr <= 0)
        if bad.any():
            arr = np.where(bad, np.nan, arr)
            rec["nodata_pct"] = round(float(bad.mean() * 100), 2)
    if source == "landsat":
        l1 = meta.get("l1") or {}
        if level == "L1":
            m = _opt(l1.get("refl_mult"), bn)
            a = _opt(l1.get("refl_add"), bn)
            se = meta.get("sun_elevation")
            # Collection 2 的 L1 反射率系数是固定值（OLI 全波段 Mρ=2E-5、Aρ=-0.1，
            # 与场景无关；实测不同太阳高度角的场景系数完全相同），因此**不含**
            # 太阳高度角归一，必须除以 sin(θ_SE) 才是天顶归一化的 TOA 反射率。
            sin_se = max(math.sin(math.radians(float(se))), 1e-3) if se else 1.0
            if m is not None:
                out = (arr * np.float32(m) + np.float32(a)) / np.float32(sin_se)
                rec.update({"method": "TOA 反射率 ρ=(Mρ·DN+Aρ)/sin(θ_SE)"
                                      "（C2 系数为固定值，需太阳角归一）",
                            "gain": m / sin_se, "bias": a / sin_se,
                            "coef_source": "MTL", "sun_elevation": se})
            else:
                lum, rrec = to_radiance(arr, key, source, level, meta)
                out = toa_from_radiance(lum, key, source, meta)
                if out is None:
                    raise RuntimeError(f"L1 场景缺少 {key} 波段的定标系数")
                rec.update({"method": "TOA 反射率 ρ=π·L·d²/(ESUN·cosθs)",
                            "gain": None, "bias": None,
                            "coef_source": "内置 ESUN", "sun_elevation": se})
            # 定标自检：辐亮度 + ESUN 反演的 TOA 与 MTL 系数结果比对（相对偏差）
            sub = arr[::4, ::4] if arr.ndim == 2 else arr
            lum, rrec = to_radiance(sub, key, source, level, meta)
            if lum is not None:
                rec.update({k: v for k, v in rrec.items()})
                if np.isfinite(lum).any():
                    rec["radiance_mean"] = round(float(np.nanmean(
                        lum[np.isfinite(lum)])), 4)
                if rec.get("gain") is not None:
                    chk = toa_from_radiance(lum, key, source, meta)
                    ref = ((sub * np.float32(m) + np.float32(a))
                           / np.float32(sin_se)).astype(np.float32)
                    ok = np.isfinite(chk) & np.isfinite(ref) & (ref > 0.02)
                    if chk is not None and ok.any():
                        rel = np.abs(chk[ok] - ref[ok]) / ref[ok]
                        rec["toa_check"] = round(float(np.median(rel) * 100), 2)
                        rec["esun"] = (ESUN.get(source) or {}).get(bn)
        else:
            l2 = meta.get("l2") or {}
            m = _pick(l2.get("mult"), bn, 2.75e-5)
            a = _pick(l2.get("add"), bn, -0.2)
            out = arr * m + a
            rec.update({"method": "地表反射率 ρ=DN×2.75e-5−0.2（产品自带）",
                        "gain": m, "bias": a,
                        "coef_source": "MTL" if l2.get("mult") else "内置",
                        "radiance_note": "L2 的 DN 已是反射率量化值，不再换算辐亮度"})
    elif source == "sentinel":
        quant = float(meta.get("quant") or 10000.0)
        off = _pick(meta.get("offsets"), bn, offset)
        shifted = arr + np.float32(off)
        out = shifted / np.float32(quant)
        rec.update({"method": "BOA 反射率 ρ=(DN+offset)/10000"
                    if level == "L2" else "TOA 反射率 ρ=DN/10000",
                    "gain": 1.0 / quant, "bias": off / quant,
                    "coef_source": "MTD" if meta.get("offsets") else "内置"})
    elif source == "gf":
        # 高分 L1A：DN → TOA ρ = DN/quant × gain + offset（系数来自产品 XML）
        # 高分 L2A：地表反射率 ρ = DN/quant（产品已定标+大气校正）
        quant = float(meta.get("quant") or 10000.0)
        gain = _num(meta.get("gain")) if meta.get("gain") else 1.0
        gain = float(gain) if isinstance(gain, (int, float)) else 1.0
        off = _num(meta.get("offset")) if meta.get("offset") else 0.0
        off = float(off) if isinstance(off, (int, float)) else 0.0
        lvl = str(meta.get("level_hint") or "").upper()
        series = "高景" if meta.get("series") == "superview" else "高分"
        if level == "L2":
            out = arr / np.float32(quant)
            rec.update({"method": f"{series} L2A 地表反射率 ρ=DN/10000（产品自带）",
                        "gain": 1.0 / quant, "bias": 0.0,
                        "coef_source": "产品级别"})
        else:
            out = arr / np.float32(quant) * np.float32(gain) + np.float32(off)
            has_coef = bool(meta.get("gain") or meta.get("offset"))
            rec.update({"method": f"{series} {lvl or 'L1'} TOA ρ=DN/10000×gain+offset",
                        "gain": gain / quant, "bias": off,
                        "coef_source": "产品 XML" if has_coef else "缺省(gain=1,offset=0)",
                        "warning": None if has_coef else
                        "未从产品 XML 读得定标系数，按缺省 gain=1/offset=0 处理；"
                        "如需精确定标请确认产品 XML 完整"})
    else:
        # 未知来源（自定义 TIF 等）：按原值处理，只做物理范围剔除
        out = arr.astype(np.float32)
        rec.update({"method": "按原值（未知来源，未做定标）",
                    "gain": 1.0, "bias": 0.0, "coef_source": "无"})
    out = out.astype(np.float32)
    # 与 utils.scale_reflectance 用同一判定：偏移后非正 / 超物理范围 / 非有限
    # 一律置 NaN，避免把 S2 BOA 偏移后仍为负的填充像元当成真实暗目标。
    invalid = reflectance_invalid(out, dn=arr, shifted=shifted)
    clip = invalid & (arr > 0) & np.isfinite(out)   # 非填充但超范围（饱和/异常）
    out[invalid] = np.nan
    if clip.any():
        rec["range_clip_pct"] = round(float(clip.mean() * 100), 3)
    for k in ("gain", "bias"):
        if rec.get(k) is not None:
            rec[k] = round(float(rec[k]), 7)
    return out, rec


# ---------------- 大气校正：简化辐射传输 ----------------
def rayleigh_tau(lam_um: float, elev_km: float = 0.0) -> float:
    """Rayleigh 光学厚度（Hansen-Travis），按地面高程做气压修正"""
    tau0 = 0.008569 * lam_um ** -4 * (1 + 0.0113 * lam_um ** -2
                                      + 0.00013 * lam_um ** -4)
    return float(tau0 * math.exp(-max(float(elev_km), 0.0) / 8.5))


def aerosol_tau(lam_um: float, vis_km: float, aerosol: str = "rural",
                elev_km: float = 0.0) -> float:
    """气溶胶光学厚度：能见度 → 550nm 消光（Koschmieder），再按 Ångström 外推"""
    info = AEROSOL_MODELS.get(aerosol, AEROSOL_MODELS["rural"])
    tau550 = max(3.912 / max(float(vis_km), 1.0) - rayleigh_tau(0.55), 0.002)
    return float(tau550 * (lam_um / 0.55) ** (-info["alpha"])
                 * math.exp(-max(float(elev_km), 0.0) / 2.0))


def rt_terms(key: str, source: str, cfg: dict,
             sun_elevation: float | None = None) -> dict:
    """单次散射近似下的大气参数：路径反射率与上/下行透过率"""
    cfg = clean_cfg(cfg)
    lam = LAMBDA.get(source, LAMBDA["landsat"]).get(key)
    if lam is None:
        return {}
    elev, vis = cfg["elev"], cfg["vis"]
    atmo, aer = cfg["atmo"], cfg["aerosol"]
    info = AEROSOL_MODELS.get(aer, AEROSOL_MODELS["rural"])
    tr = rayleigh_tau(lam, elev)
    ta = aerosol_tau(lam, vis, aer, elev)
    to3 = O3_K.get(key, 0.0) * ATMO_MODELS.get(atmo, ATMO_MODELS["mls"])["o3"]
    tau = tr + ta + to3

    zenith = 90.0 - float(sun_elevation) if sun_elevation else 40.0
    zenith = min(max(zenith, 1.0), 80.0)
    mu_s = max(math.cos(math.radians(zenith)), 0.05)
    mu_v = 1.0                                    # 近似星下点观测
    cos_sca = math.cos(math.radians(180.0 - zenith))
    p_r = 0.75 * (1 + cos_sca ** 2)               # Rayleigh 相函数
    g = info["g"]
    p_a = (1 - g * g) / max((1 + g * g - 2 * g * cos_sca) ** 1.5, 1e-6)
    path = (tr * p_r + info["ssa"] * ta * p_a) / (4 * mu_s * mu_v)
    return {"lambda": lam, "rayleigh": round(tr, 4), "aerosol": round(ta, 4),
            "ozone": round(to3, 4), "tau": round(tau, 4),
            "sun_zenith": round(zenith, 2),
            "sun_elev_assumed": bool(not sun_elevation),
            "path": round(path, 4),
            "t_down": round(math.exp(-tau / mu_s), 4),
            "t_up": round(math.exp(-tau / mu_v), 4),
            "vis": vis, "atmo": atmo, "aerosol_model": aer, "elev": elev}


def atcorr_rt(arr, key: str, source: str, cfg: dict,
              sun_elevation: float | None = None):
    """简化辐射传输反演：ρ_surface = (ρ_toa − ρ_path) / (T_down · T_up)"""
    cfg = clean_cfg(cfg)
    a = np.asarray(arr, np.float32)
    valid = np.isfinite(a)
    if not valid.any():
        return a, {"skipped": "无有效像元"}
    t = rt_terms(key, source, cfg, sun_elevation)
    if not t:
        return atcorr(a, key, source, {**cfg, "method": "dos"})
    path = float(t["path"])
    gain = 1.0 / max(t["t_down"] * t["t_up"], 1e-3)
    raw = (a - np.float32(path)) * np.float32(gain)
    neg_m = valid & (raw < 0)
    neg_px = int(neg_m.sum())
    neg = float(neg_m.sum() / max(int(valid.sum()), 1) * 100)
    # 过校正导致的负反射率是真实信号（NDVI/MNDWI 可处理负值），不再回写 0：
    # 回写 0 会人为制造「零反射率」平台并扭曲后续指数与差值。
    out = raw.astype(np.float32)
    out[~valid | ~np.isfinite(out)] = np.nan
    rec = {"method": "rt", "subtract": round(path, 4),
           "gain_atm": round(gain, 4), "neg_pct": round(neg, 2),
           "neg_px": neg_px, "neg_kept": bool(neg_px),
           "rt": t, "sun_elevation": sun_elevation}
    if neg > 1.0:
        rec["warning"] = (f"RT 反演后 {neg:.1f}% 像元为负反射率（已保留用于指数计算，"
                          "预览着色时才截断到 0）；属过校正，可增大 AOD/能见度或减小暗像元分位")
    return out, rec


# ---------------- 大气校正：暗像元法 ----------------
def dark_level(arr, pct: float = 1.0) -> float | None:
    """暗像元值（给定分位的反射率）"""
    a = np.asarray(arr, np.float32)
    v = a[np.isfinite(a)]
    if v.size < 16:
        return None
    return float(np.percentile(v, float(pct)))


def atcorr(arr, key: str, source: str, cfg: dict,
           swir_dark: float | None = None, swir_key: str = "swir1",
           level: str = "L2", sun_elevation: float | None = None,
           geom: dict | None = None):
    """大气校正：6s（专业辐射传输） / rt（简化辐射传输） / dos / dos_swir"""
    cfg = clean_cfg(cfg)
    fallback = None
    if cfg["method"] == "6s":
        if level == "L1":
            from . import sixs          # 延迟导入，避免与 sixs 模块循环依赖
            g = geom or sixs.geom_from(sun_elevation)
            surf, rec = sixs.atcorr_band(arr, source, key, g,
                                         sixs.atmo_of(cfg),
                                         {"model": cfg["aerosol"]},
                                         cfg["elev"], aod=cfg["aod"], pct=cfg["pct"])
            rec["geom"] = g
            return surf, rec
        cfg = {**cfg, "method": "dos_swir" if swir_dark is not None else "dos"}
        fallback = ("L2 产品已是地表反射率，6S 反演会造成二次校正，"
                    "已自动改用暗像元残余校正")
    elif cfg["method"] == "rt":
        if level == "L1":
            return atcorr_rt(arr, key, source, cfg, sun_elevation)
        # L2 已是地表反射率：辐射传输反演会造成二次校正
        cfg = {**cfg, "method": "dos_swir" if swir_dark is not None else "dos"}
        fallback = ("L2 产品已是地表反射率，辐射传输（RT）反演不适用，"
                    "已自动改用暗像元残余校正")

    a = np.asarray(arr, np.float32)
    valid = np.isfinite(a)
    if not valid.any():
        return a, {"skipped": "无有效像元", **({"fallback": fallback} if fallback else {})}
    pct, alpha = cfg["pct"], cfg["alpha"]
    method = cfg["method"]
    own = dark_level(a, pct)          # 本波段暗目标（也是扣除量的物理上限）
    sub, est = None, None
    used = method
    if method == "dos_swir" and key != swir_key and swir_dark is not None:
        lams = LAMBDA.get(source, LAMBDA["landsat"])
        lam, lam_s = lams.get(key), lams.get(swir_key)
        if lam and lam_s:
            est = float(swir_dark) * (lam_s / lam) ** alpha
            # 外推值可能远大于本波段暗目标（明亮地表场景），扣除量不超过本波段
            # 暗目标，否则会连同地表信号一起去掉
            sub = est if own is None else min(est, own)
    if sub is None:
        sub = own
        used = "dos" if method == "dos" else "dos(回退)"
    if sub is None:
        return a, {"skipped": "有效像元不足",
                   **({"fallback": fallback} if fallback else {})}
    sub = float(np.clip(sub, 0.0, MAX_PATH_REFL))
    # 亮地表守卫：暗像元分位值本身很亮（>0.06，裸地/荒漠场景常见）时，
    # 它更可能是地表信号而非路径辐射——整幅扣除会系统性偏暗、大片负值。
    # 不改变结果，但强制给出告警建议改用 6S/RT 或外部 AOD。
    bright_dark = own is not None and own > 0.06 and method == "dos"
    raw = a - np.float32(sub)
    neg_m = valid & (raw < 0)
    neg_px = int(neg_m.sum())
    neg = float(neg_px / max(int(valid.sum()), 1) * 100)
    # 负反射率保留：暗像元法在暗目标偏亮时会让部分像元扣成负值，
    # 截断到 0 会丢失过校正信息并在 NDVI 分母上引入系统偏差。
    out = raw.astype(np.float32)
    out[~valid | ~np.isfinite(out)] = np.nan
    rec = {"method": used, "pct": pct,
           "subtract": round(sub, 4),
           "estimate": round(est, 4) if est is not None else None,
           "capped": bool(est is not None and sub < est - 1e-6),
           "alpha": alpha if used == "dos_swir" else None,
           "neg_pct": round(neg, 2), "neg_px": neg_px,
           "neg_kept": bool(neg_px),
           "swir_dark": round(float(swir_dark), 4) if swir_dark is not None else None}
    if bright_dark:
        rec["warning"] = (f"暗像元值偏高（{own:.3f} > 0.06，亮裸地/荒漠场景）："
                          "该值更可能是地表信号而非路径辐射，整幅扣除会系统性偏暗；"
                          "建议改用 6S/RT 方法或外部 AOD")
    elif neg > 1.0:
        rec["warning"] = (f"暗像元校正后 {neg:.1f}% 像元为负反射率（已保留用于指数计算，"
                          "预览着色时才截断到 0）；可减小暗像元分位或改用外部 AOD")
    if fallback:
        rec["fallback"] = fallback
    return out, rec


def thermal(arr, level: str, meta: dict | None = None,
            source: str = "landsat") -> np.ndarray:
    """热红外定标：L2 用 ST 定标系数；L1 用 K1/K2 反演亮温（K）"""
    meta = meta or {}
    if level == "L1" and source == "landsat" and (meta.get("thermal") or {}).get("k1"):
        l1 = meta.get("l1") or {}
        ml = _pick(l1.get("rad_mult"), 10, 3.342e-4)
        al = _pick(l1.get("rad_add"), 10, -0.1)
        k1 = float(meta["thermal"]["k1"])
        k2 = float(meta["thermal"]["k2"])
        dn = np.asarray(arr, np.float32)
        lum = dn * ml + al
        with np.errstate(divide="ignore", invalid="ignore"):
            t = k2 / np.log(k1 / lum + 1.0)
        t[(dn <= 0) | ~np.isfinite(t) | (t < 180) | (t > 400)] = np.nan
        return t.astype(np.float32)
    return scale_st(arr)


def apply(arr, key: str, source: str, level: str, meta: dict | None, cfg: dict,
          offset: float = 0.0, swir_dark: float | None = None,
          swir_key: str = "swir1"):
    """完整预处理（定标 + 可选大气校正），返回 (数组, 记录)"""
    cfg = clean_cfg(cfg)
    out, rec = calibrate(arr, key, source, level, meta, offset)
    rec["mode"] = cfg["mode"]
    if cfg["mode"] == "atcorr" and key in REFLECTIVE:
        out, arec = atcorr(out, key, source, cfg, swir_dark, swir_key,
                           level=level,
                           sun_elevation=(meta or {}).get("sun_elevation"))
        rec["atcorr"] = arec
        rec["applied"] = True
    else:
        rec["applied"] = False
    return out, rec
