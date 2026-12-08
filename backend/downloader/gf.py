"""国产高分辨率光学卫星接入：高分系列（GF-1/2/6）+ 高景一号（SuperView-1）

两者均为商业/授权分发、无公开免鉴权检索 API，统一走「本地产品包导入」通道：
用户下载后把 ZIP 或解压目录导入本系统，自动解析产品级别/日期/波段并注册为
光学场景，随后即可用 NDVI / SAVI 等指数做本底反演。

【高分系列】CRESDA（https://data.cresda.cn）分发，产品名形如
  GF1_PMS1_E109.4_N38.5_20260901_L1A0000123456
【高景一号 SuperView-1】中国四维控股、航天世景全球独家分发，4 星组网，
  全色 0.5m / 多光谱 2m，4 波段（蓝 450-520 / 绿 520-590 / 红 630-690 /
  近红 770-890 nm），11bit 量化；无红边/SWIR/热红外。
  产品名形如 SV1-02_20170401_L1B0000012345_1101170212345_01，
  也有 SVN1-01_20260129_L1B... / SV-2_20260101_L1B... 等写法；
  处理级别常见 L1B（系统几何校正，无地形校正）/ L2A（正射+融合）。
  多光谱波段文件命名与高分一致（B1蓝/B2绿/B3红/B4近红 + PAN），
  元数据在 metadata.xml（定标系数）。
  （数据源命名与级别口径据 ENVI 国产卫星工具、Geopera SuperView-1 文档、新华网报道核实）

传感器与波段映射（逻辑波段 ← 高分原始波段号）：
  GF-1 PMS（全色 2m / 多光谱 8m）：B1蓝 B2绿 B3红 B4近红 + PAN
  GF-1 WFV（16m 宽幅）：            B1蓝 B2绿 B3红 B4近红
  GF-2 PMS（全色 1m / 多光谱 4m）： B1蓝 B2绿 B3红 B4近红 + PAN
  GF-6 PMS（全色 2m / 多光谱 8m）： B1蓝 B2绿 B3红 B4近红 + PAN
  GF-6 WFV（16m 宽幅，8 波段）：    B1蓝 B2绿 B3红 B4近红 B5近红2 B6 B7 B8

注意：高分波段号与 Landsat 相反——高分 B1 是蓝、B2 是绿、B3 是红、B4 是近红，
而 Landsat B2 才是蓝。indexer 里高分匹配规则必须优先于通用 _B2 规则。

辐射定标：
  L1A 产品为 DN（12 bit，量化 4096），官方定标系数在 XML 元数据里（gain/offset）。
  本系统按 ρ = DN / 10000 × gain + offset 反演 TOA 反射率（gain 缺省 1、offset 缺省 0）；
  L2A 产品为地表反射率（同样量化到 DN），按 ρ = DN / 10000 直接使用。
  无 XML 系数时给出 warning，不静默套用其它传感器的系数。
"""
import os
import re

# 产品命名解析：GF1_PMS1_E109.4_N38.5_20260901_L1A0000123456
#                 GF2_PMS2_E109_N38_20260901_L1A0000654321
#                 GF6_WFV1_E109_N38_20260901_L2A0000123456
NAME_RE = re.compile(
    r"(GF[126])[A-Z]?_"
    r"(PMS[1-9]?|WFV[1-9]?)_"
    r"E[\d.]+_N[\d.]+_"
    r"(\d{8})_"                       # 成像日期 YYYYMMDD
    r"(L[12][A-Z]?)\d*",              # 级别 L1A / L2A 等
    re.I)

# 光谱波段映射：高分波段号 -> 逻辑波段（与 Landsat 相反，务必优先匹配）
BAND_MAP = {"b1": "blue", "b2": "green", "b3": "red", "b4": "nir",
            "b5": "nir2", "b6": "swir1", "b7": "swir2"}
PAN_NAME = "pan"


# 高景一号 SuperView-1：SV1-02_20170401_L1B0000012345_...
# 变体：SVN1-01 / SV-2 / SV2-02；级别 L1B / L2A / L3 等
SV_NAME_RE = re.compile(
    r"\b(SV[NC]?[-]?\d{1,2}(?:[-]\d{1,2})?)"  # SV1 / SV1-02 / SVN1-01 / SV-2 / SV2
    r"[_](\d{8})_"                            # 日期
    r"(L[123][A-Z]?)\d*",                     # 级别
    re.I)


def parse_name(name: str) -> dict:
    """解析高分或高景产品名，返回 {satellite, sensor, date, level, series}"""
    base = os.path.basename(str(name or ""))
    m = NAME_RE.search(base)
    if m:
        sat, sensor, d, level = m.groups()
        return {"satellite": sat.upper().replace("GF", "GF-"),
                "sensor": sensor.upper(),
                "date": f"{d[:4]}-{d[4:6]}-{d[6:]}",
                "level": level.upper(), "series": "gf"}
    m = SV_NAME_RE.search(base)
    if m:
        sat, d, level = m.groups()
        sat = sat.upper().replace("SVN", "SV")   # SVN1 -> SV1
        sat = re.sub(r"^SV-?(\d)", r"SV-\1", sat)  # SV1 / SV-2 -> SV-1 / SV-2
        sat = sat.replace("--", "-")
        return {"satellite": sat, "sensor": "PMS",
                "date": f"{d[:4]}-{d[4:6]}-{d[6:]}",
                "level": level.upper(), "series": "superview"}
    return {}


def is_gf(name: str) -> bool:
    """是否为本模块支持的国产高分辨率光学产品（高分或高景）"""
    base = os.path.basename(str(name or ""))
    return bool(NAME_RE.search(base) or SV_NAME_RE.search(base))


def band_of(filename: str) -> str | None:
    """高分文件名 -> 逻辑波段名；非高分文件返回 None。

    只认明确带高分产品前缀的文件，避免跟 Landsat 的 _B2.TIF 规则冲突。
    """
    base = os.path.basename(str(filename or ""))
    # 高分 GF1/2/6 与高景 SV1/SV2/SVN1 产品前缀
    if not re.match(r"^(GF[126]|SV[N]?[-]?\d)", base, re.I):
        return None
    # 多光谱波段：..._B1.tif / ...-B1.tif / MSS1_B1.tif
    m = re.search(r"[_-]B([1-8])\.(tif|tiff|jp2)$", base, re.I)
    if m:
        return BAND_MAP.get("b" + m.group(1))
    # 全色：..._PAN.tif / ...-PAN.tif
    if re.search(r"[_-]PAN\.(tif|tiff|jp2)$", base, re.I):
        return PAN_NAME
    return None


def read_gf_xml(root: str) -> dict:
    """扫描产品目录中的 XML，提取辐射定标系数与成像参数。

    高分不同产品 XML 结构不统一（GF1/2 多为 *.xml 或 *.meta.xml），
    这里用宽松的标签名匹配：Gain / Offset / Quant / SunElevation / Satellite。
    """
    import xml.etree.ElementTree as ET
    out = {}
    for dirpath, _, files in os.walk(root):
        for fn in files:
            if not fn.lower().endswith(".xml"):
                continue
            try:
                tree = ET.parse(os.path.join(dirpath, fn))
            except Exception:
                continue
            text = " ".join(e.text.strip() for e in tree.iter()
                            if e.text and e.text.strip())
            hit = False
            for e in tree.iter():
                tag = re.sub(r"\{.*\}", "", e.tag).lower()
                val = (e.text or "").strip()
                if not val:
                    continue
                if tag in ("gain", "calibrationgain", "absgain"):
                    out.setdefault("gain", val); hit = True
                elif tag in ("offset", "calibrationoffset", "bias"):
                    out.setdefault("offset", val); hit = True
                elif tag in ("quant", "quantization", "quantizationbits"):
                    out.setdefault("quant", val); hit = True
                elif "sun" in tag and "elev" in tag:
                    out.setdefault("sun_elevation", val); hit = True
                elif "center" in tag and "lon" in tag:
                    out.setdefault("center_lon", val); hit = True
                elif "center" in tag and "lat" in tag:
                    out.setdefault("center_lat", val); hit = True
            if hit:
                out["xml"] = fn
    return out


def info() -> dict:
    """数据源说明（前端 /api/gf/info 展示）"""
    return {
        "name": "国产高分系列 GF-1 / GF-2 / GF-6",
        "provider": "中国资源卫星应用中心（CRESDA）",
        "url": "https://data.cresda.cn",
        "policy": "注册账号 → 检索 → 订单申请 → 审核通过后下载；无公开免鉴权检索 API",
        "access": "本地导入：在 CRESDA 下载产品 ZIP 后，用「指数处理 → 上传官方产品 ZIP」导入",
        "sensors": {
            "GF-1 PMS": "全色 2m / 多光谱 8m（B1蓝 B2绿 B3红 B4近红 + PAN）",
            "GF-1 WFV": "16m 宽幅（B1蓝 B2绿 B3红 B4近红）",
            "GF-2 PMS": "全色 1m / 多光谱 4m（B1蓝 B2绿 B3红 B4近红 + PAN）",
            "GF-6 PMS": "全色 2m / 多光谱 8m（B1蓝 B2绿 B3红 B4近红 + PAN）",
            "GF-6 WFV": "16m 宽幅 8 波段（B1-B4 同前，B5-B8 扩展）",
        },
        "calibration": "L1A：ρ = DN/10000 × gain + offset（系数取自产品 XML）；"
                       "L2A：ρ = DN/10000（地表反射率）",
        "limits": [
            "高分无 SWIR 波段，RSEI 湿度分量不可用；NDVI/SAVI/EVI/FVC 可正常反演",
            "L1A 正射校正需要 DEM，本系统无 DEM；若需严格几何校正请导入已正射的 L2 产品",
            "GF-2 全色 1m 与多光谱 4m 的融合（全色锐化）需外部预处理，本系统按多光谱原分辨率计算",
        ],
        "recommended_indices": ["NDVI", "SAVI", "FVC", "EVI", "BSI"],
        "superview": {
            "name": "高景一号 SuperView-1（四维高景）",
            "provider": "中国四维测绘技术有限公司，航天世景全球独家分发",
            "resolution": "全色 0.5m / 多光谱 2m（11bit 量化）",
            "bands": "B1蓝 450-520nm / B2绿 520-590nm / B3红 630-690nm / "
                     "B4近红 770-890nm + PAN；无红边/SWIR/热红外",
            "product_name": "SV1-02_20170401_L1B0000012345_...（变体 SVN1-01 / SV-2）",
            "levels": "L1B 系统几何校正（DN，需定标）/ L2A 正射+融合（地表反射率）",
            "distribution": "商业运营，无公开检索 API；联系航天世景采购/下载后本地导入",
            "note": "波段号与高分一致（B1=蓝…B4=近红），复用同一导入通道与定标逻辑",
        },
    }
