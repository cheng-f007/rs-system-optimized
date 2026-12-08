"""场景波段识别与注册：扫描目录、按文件名模式匹配波段"""
import os
import re

from .config import load_scenes, upsert_scene

# 文件名模式 -> 逻辑波段名（不区分大小写）
PATTERNS = [
    # Sentinel-2 JP2：L2A 带分辨率后缀（T49SCC_20261103T032911_B02_10m.jp2），
    # L1C 无后缀（T49QCC_20210502T032249_B02.jp2）。后缀设为可选以兼容两者。
    # 10m 波段 B02/03/04/08；20m 波段 B11/12；SCL 仅 L2A 有。
    (re.compile(r"_B02(?:_10m)?\.jp2$", re.I), "blue"),
    (re.compile(r"_B03(?:_10m)?\.jp2$", re.I), "green"),
    (re.compile(r"_B04(?:_10m)?\.jp2$", re.I), "red"),
    (re.compile(r"_B08(?:_10m)?\.jp2$", re.I), "nir"),
    (re.compile(r"_B11(?:_20m)?\.jp2$", re.I), "swir1"),
    (re.compile(r"_B12(?:_20m)?\.jp2$", re.I), "swir2"),
    (re.compile(r"_SCL_20m\.jp2$", re.I), "scl"),  # 场景分类（云掩膜，仅 L2A）
    # Sentinel-2 波段转为 GeoTIFF 后的同名文件（下载格式选"GeoTIFF"时）
    (re.compile(r"_B02(?:_10m)?\.tiff?$", re.I), "blue"),
    (re.compile(r"_B03(?:_10m)?\.tiff?$", re.I), "green"),
    (re.compile(r"_B04(?:_10m)?\.tiff?$", re.I), "red"),
    (re.compile(r"_B08(?:_10m)?\.tiff?$", re.I), "nir"),
    (re.compile(r"_B11(?:_20m)?\.tiff?$", re.I), "swir1"),
    (re.compile(r"_B12(?:_20m)?\.tiff?$", re.I), "swir2"),
    (re.compile(r"_SCL_20m\.tiff?$", re.I), "scl"),
    # Landsat C2 L2 GeoTIFF
    (re.compile(r"_SR_B2\.TIF$", re.I), "blue"),
    (re.compile(r"_SR_B3\.TIF$", re.I), "green"),
    (re.compile(r"_SR_B4\.TIF$", re.I), "red"),
    (re.compile(r"_SR_B5\.TIF$", re.I), "nir"),
    (re.compile(r"_SR_B6\.TIF$", re.I), "swir1"),
    (re.compile(r"_SR_B7\.TIF$", re.I), "swir2"),
    (re.compile(r"_ST_B10\.TIF$", re.I), "st"),
    (re.compile(r"_QA_PIXEL\.TIF$", re.I), "qa"),
    # Landsat C2 L1 产品（DN，无 _SR_ 前缀）：LC08_L1TP_xxx_B4.TIF
    # 兼容 USGS 官方文档中出现的下划线写法 `_B4_TIF`（部分 M2M 产品名以
    # 下划线代替扩展名分隔点），以及可选 L1_ 前缀。
    (re.compile(r"(?:^|_)L1_.*_B2[._]TIF$", re.I), "blue"),
    (re.compile(r"(?:^|_)L1_.*_B3[._]TIF$", re.I), "green"),
    (re.compile(r"(?:^|_)L1_.*_B4[._]TIF$", re.I), "red"),
    (re.compile(r"(?:^|_)L1_.*_B5[._]TIF$", re.I), "nir"),
    (re.compile(r"(?:^|_)L1_.*_B6[._]TIF$", re.I), "swir1"),
    (re.compile(r"(?:^|_)L1_.*_B7[._]TIF$", re.I), "swir2"),
    (re.compile(r"(?:^|_)L1_.*_B10[._]TIF$", re.I), "st"),
    (re.compile(r"(?:^|_)L1_.*_BQA[._]TIF$", re.I), "qa"),
    (re.compile(r"_B2\.TIF$", re.I), "blue"),
    (re.compile(r"_B3\.TIF$", re.I), "green"),
    (re.compile(r"_B4\.TIF$", re.I), "red"),
    (re.compile(r"_B5\.TIF$", re.I), "nir"),
    (re.compile(r"_B6\.TIF$", re.I), "swir1"),
    (re.compile(r"_B7\.TIF$", re.I), "swir2"),
    (re.compile(r"_B10\.TIF$", re.I), "st"),
    (re.compile(r"_BQA\.TIF$", re.I), "qa"),
    # 下划线扩展名变体 `_B4_TIF`（无点号），置于点号规则之后兜底
    (re.compile(r"_B4_TIF$", re.I), "red"),
    (re.compile(r"_B5_TIF$", re.I), "nir"),
]

# 用 (?<![A-Za-z0-9]) / (?![A-Za-z0-9]) 代替 \b：下划线属于 \w，
# 会导致 `T032249_B04.jp2` 中 B04 前的 \b 不成立而漏匹配（L1C 场景即此因失败）。
GENERIC_RE = re.compile(r".*(?<![A-Za-z0-9])(B0?2|B0?3|B0?4|B0?8|B11|B12|blue|green|red|nir|NIR|swir1|swir2|st|thermal)(?![A-Za-z0-9]).*\.(tif|tiff|jp2)$", re.I)
GENERIC_MAP = {
    "b02": "blue", "b2": "blue", "blue": "blue",
    "b03": "green", "b3": "green", "green": "green",
    "b04": "red", "b4": "red", "red": "red",
    "b08": "nir", "b8": "nir", "nir": "nir",
    "b11": "swir1", "swir1": "swir1",
    "b12": "swir2", "swir2": "swir2",
    "st": "st", "thermal": "st",
}


def _match(filename: str) -> str | None:
    # 高分系列优先：GF 的 B1=蓝、B2=绿、B3=红、B4=近红，
    # 与 Landsat 的 _B2=蓝相反，必须先于通用规则匹配，否则波段全部错位
    from .downloader import gf
    gband = gf.band_of(filename)
    if gband:
        return gband
    for pat, band in PATTERNS:
        if pat.search(filename):
            return band
    base = os.path.basename(filename)
    m = GENERIC_RE.match(base)
    if m:
        return GENERIC_MAP.get(m.group(1).lower())
    return None


def _band_score(band: str, path: str) -> int:
    """同一波段多分辨率副本时的优先级打分（分高者胜）。

    L2A 中 B11/B12/SCL 同时出现在 R20m 与 R60m，B02/03/04/08 仅在 R10m；
    L1C 平铺在 IMG_DATA 根目录无后缀。按"期望分辨率命中"给分，避免 os.walk
    遍历顺序不确定导致选到 60m 重采样副本。
    """
    p = path.replace("\\", "/").lower()
    fn = os.path.basename(p)
    # 期望 10m 的波段
    if band in ("blue", "green", "red", "nir"):
        if "/r10m/" in p or "_10m." in fn:
            return 3
        if "_r60m" in p or "_60m." in fn or "r20m" in p:
            return 1
        return 2  # L1C 根目录平铺（无后缀）
    # 期望 20m 的波段
    if band in ("swir1", "swir2", "scl"):
        if "/r20m/" in p or "_20m." in fn:
            return 3
        if "r60m" in p or "_60m." in fn:
            return 1
        return 2  # L1C 根目录平铺（无后缀）
    return 2  # 其他传感器（Landsat/GF）不涉及多分辨率副本


def scan_bands(root: str) -> dict:
    bands: dict[str, str] = {}
    scores: dict[str, int] = {}
    for dirpath, _, files in os.walk(root):
        for fn in files:
            b = _match(fn)
            if not b:
                continue
            path = os.path.join(dirpath, fn)
            sc = _band_score(b, path)
            # 仅当分数更高时覆盖，保证选到期望分辨率波段
            if b not in bands or sc > scores.get(b, -1):
                bands[b] = path
                scores[b] = sc
    return bands


def _diagnose_band_dir(root: str, bands: dict) -> str:
    """波段缺失时给出可操作的诊断信息，而非空 []（便于定位解压/残留问题）。"""
    try:
        if not os.path.isdir(root):
            return f"目录不存在：{root}"
        entries = []
        tif_count = 0
        subdirs = []
        for dp, dns, fns in os.walk(root):
            for d in dns:
                subdirs.append(os.path.relpath(os.path.join(dp, d), root))
            for fn in fns:
                if fn.lower().endswith((".tif", ".tiff")):
                    tif_count += 1
                if len(entries) < 12:
                    entries.append(os.path.relpath(os.path.join(dp, fn), root))
        top = os.listdir(root)[:12]
        return (f"目录={root}；TIF数={tif_count}；识别到的波段={list(bands)}；"
                f"子目录={subdirs[:6]}；顶层={top}；文件样本={entries}")
    except Exception as e:
        return f"诊断目录失败：{type(e).__name__}: {e}"


def register_scene(scene_id: str, source: str, date: str, cloud, root: str,
                   product_id: str | None = None,
                   provider: str | None = None,
                   name: str | None = None,
                   bands_override: dict | None = None) -> dict:
    """注册一景。

    bands_override: 直接给出 {波段名: 文件路径}，跳过 scan_bands 的文件名推断。
    单文件多波段 GeoTIFF（GF-2 PMS、无人机正射）拆波段后的产物文件名形如
    xxx_band1.tif，文件名里没有红/近红标记，靠命名规则必然识别失败，
    因此这类导入必须显式传映射。
    """
    if bands_override:
        bands = {k: v for k, v in bands_override.items() if v and os.path.exists(v)}
        # 显式导入才放宽：无人机 RGB 正射没有近红外是常态，
        # 建筑提取可用（亮度兜底），但植被指数算不了 —— 由前端提示。
        if "red" not in bands:
            raise RuntimeError(
                f"场景 {scene_id} 导入失败：拆出的波段只有 {sorted(bands)}，"
                "至少需要 red（多波段影像的波段顺序请在前端指定）")
        missing = [k for k in ("green", "blue") if k not in bands]
        if missing:
            raise RuntimeError(
                f"场景 {scene_id} 导入失败：缺少 {missing} 波段，无法合成真彩色影像")
    else:
        bands = scan_bands(root)
        if "red" not in bands or "nir" not in bands:
            diag = _diagnose_band_dir(root, bands)
            raise RuntimeError(
                f"场景 {scene_id} 缺少红/近红外波段文件，无法处理。{diag}")
    scene = {
        "scene_id": scene_id,
        # 展示用名称：与检索结果里的产品名一致（Landsat 形如 LC08_L2SP_127034_..._02_T1）
        "name": (name or "").strip() or scene_id,
        "source": source,
        "date": date,
        "cloud": cloud,
        "root": root,
        "bands": bands,
        "has_thermal": "st" in bands,
    }
    # 高分场景：从产品名补全级别/日期，读取 XML 定标系数
    if source == "gf":
        from .downloader import gf
        parsed = gf.parse_name(name or scene_id)
        if not parsed:   # scene_id 可能是自定义名，从目录内波段文件名解析
            for p in bands.values():
                parsed = gf.parse_name(os.path.basename(p))
                if parsed:
                    break
        scene["gf"] = {**parsed, **gf.read_gf_xml(root)}
        if parsed.get("date"):
            scene["date"] = parsed["date"]   # 产品名的成像日期优先于上传文件名推断
        if parsed.get("level"):
            scene["gf_level"] = parsed["level"]
        if parsed.get("series"):
            scene["gf_series"] = parsed["series"]   # gf | superview
    if product_id:
        scene["product_id"] = product_id
    if provider:
        scene["provider"] = provider
    upsert_scene(scene)
    return scene


def list_scenes() -> list:
    return load_scenes()


# ---------------- SAR 场景（陆探一号 LT-1 等复数 SLC） ----------------
# LT-1 L1A SLC 命名：LT1B_MONO_KRN_STRIP1_..._20230624_SLC_HH_S2A_0000139636.tiff
SLC_RE = re.compile(r"_SLC_([HV]{2})_.*\.(tif|tiff)$", re.I)


def scan_slc(root: str) -> dict:
    """扫描目录下的 SLC 复数影像文件，返回 {极化: 路径}"""
    out = {}
    for dirpath, _, files in os.walk(root):
        for fn in files:
            m = SLC_RE.search(fn)
            if m:
                out.setdefault(m.group(1).upper(), os.path.join(dirpath, fn))
    return out


def register_sar_scene(scene_id: str, date: str, root: str,
                       source: str = "lutan", name: str | None = None,
                       cloud=None) -> dict:
    """注册 SAR 场景（SLC 复数影像包，无光学波段要求）"""
    slc = scan_slc(root)
    if not slc:
        raise RuntimeError(
            f"目录 {os.path.basename(root.rstrip(chr(92) + chr(47)))} 中未找到 SLC 复数影像"
            "（文件名需含 _SLC_HH_ / _SLC_VV_ 等极化标记）；"
            "GRD/MLC 幅度产品无法干涉")
    from .insar.slcio import parse_product_name
    parsed = parse_product_name(name or scene_id)
    scene = {
        "scene_id": scene_id,
        "name": (name or "").strip() or scene_id,
        "source": source,
        "date": date or parsed.get("date") or "",
        "cloud": cloud,
        "root": root,
        "bands": {},          # SAR 场景无光学波段
        "has_thermal": False,
        "kind": "sar",
        "sar": {"slc": slc, **parsed},
    }
    upsert_scene(scene)
    return scene
