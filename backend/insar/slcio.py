"""SLC（单视复数影像）读取与元数据解析

支持的影像文件：
  1) 复数 GeoTIFF（CFloat32/CFloat64，LT-1 L1A SLC 官方格式）
  2) 双通道 GeoTIFF（band1=实部 I、band2=虚部 Q）
  3) 复数 NPZ（本地验证用）
元数据：优先解析产品自带的 .meta.xml，缺失时回退到内置 L 波段典型参数。
"""
import os
import re
import xml.etree.ElementTree as ET

import numpy as np
import rasterio
from affine import Affine
from rasterio.windows import Window

# L 波段（1.26 GHz）典型参数：元数据缺失时兜底
DEFAULT_META = {
    "wavelength": 0.2384057,     # m（C 波段哨兵为 0.0556，L 波段穿透性更强）
    "prf": 1600.0,               # 脉冲重复频率 Hz
    "range_res": 3.0,            # m
    "incidence": 35.0,           # deg
    "heading": -170.0,           # deg（升轨约 -170°，降轨约 +10°）
}

# .meta.xml 里常见标签 → 语义字段的模糊匹配（小写、去下划线后子串匹配）
_KEY_HINTS = {
    "wavelength": ("wavelength", "centralfreq", "carrierfreq", "radarfreq"),
    "prf": ("prf", "pulsequperancefrequency", "pulsefrequency"),
    "incidence": ("incidenceangle", "incidence"),
    "heading": ("heading", "flightdirection", "azimuthangle"),
    "range_res": ("rangeresolution", "rangesample"),
}


_LIGHT_SPEED = 2.99792458e8


def _num(v):
    try:
        return float(re.findall(r"[-+]?\d+\.?\d*(?:[eE][-+]?\d+)?", str(v))[0])
    except Exception:
        return None


def _warn_meta(meta: dict, msg: str):
    """解析不确定时显式记录告警（由 pipeline 写入 report notes），不静默兜底"""
    meta.setdefault("warnings", []).append(msg)


def _resolve_wavelength(tag: str, value: float) -> tuple:
    """按「标签语义 + 物理范围」联合判定单位，返回 (λ[m], 告警或 None)

    SAR 合理波长 0.01~1 m（X≈0.03 / C≈0.056 / L≈0.24），雷达频率 1e6~1e11 Hz。
    - 频率标签：按量级判 Hz / GHz / MHz，λ = c/f；
    - 波长标签：按量级判 m / mm / µm / nm；若数值落入雷达频率量级
      （历史数据常把 1.26e9 Hz 误标为 wavelength），按 Hz 换算并显式告警；
    - 推得波长不在雷达波段时忽略并告警，保留 DEFAULT_META 兜底但可追溯。
    """
    t = tag.lower()
    is_freq = "freq" in t
    is_wave = ("wavelength" in t or "lambda" in t)
    if not (is_freq or is_wave):
        return None, None
    if is_freq:
        if 1e6 <= value < 1e11:
            freq, unit = value, "Hz"
        elif 1.0 <= value < 100:
            freq, unit = value * 1e9, "GHz"
        elif 100 <= value < 1e6:
            freq, unit = value * 1e6, "MHz"
        else:
            return None, f"频率 {tag}={value} 超出雷达常用范围，已忽略"
        lam = _LIGHT_SPEED / freq
    else:
        if 1e-3 <= value < 1.0:
            lam, unit = value, "m"
        elif 1 <= value < 1e3:
            lam, unit = value * 1e-3, "mm"
        elif 1e3 <= value < 1e6:
            lam, unit = value * 1e-6, "µm"
        elif 1e6 <= value < 1e8:
            lam, unit = value * 1e-9, "nm"
        elif 1e8 <= value <= 1e11:
            lam = _LIGHT_SPEED / value
            return lam, (f"标签 {tag}={value:g} 标为波长但量级符合频率(Hz)，"
                         f"已按 f={value:g}Hz 换算 λ={lam:.6f}m")
        else:
            return None, f"波长 {tag}={value} 无法按 m/mm/µm/nm 合理解释，已忽略"
    if not (0.01 <= lam <= 1.0):
        return None, (f"由 {tag}={value}({unit}) 推得 λ={lam:.6g}m "
                      "不在雷达波段 0.01~1m，已忽略")
    return lam, None


def parse_meta_xml(path: str) -> dict:
    """尽量把 .meta.xml 的数值字段抓成扁平 dict（键转小写）"""
    out = {}
    try:
        root = ET.parse(path).getroot()
    except Exception:
        return out

    def walk(node):
        for child in node:
            tag = re.sub(r"[\s{}]", "", child.tag.split("}")[-1]).lower()
            text = (child.text or "").strip()
            if text and len(text) < 80:
                out.setdefault(tag, text)
            if len(list(child)):
                walk(child)
    walk(root)
    return out


def scene_meta(root_dir: str, product_name: str | None = None) -> dict:
    """收集一景 SLC 的元数据：.meta.xml + 产品名 + 内置兜底"""
    meta = dict(DEFAULT_META)
    # 产品名信息：LT1A_MONO_KRN_STRIP1_007176_E116.4_N41.1_20230624_SLC_HH_S2A_id
    if product_name:
        parsed = parse_product_name(product_name)
        meta.update({k: v for k, v in parsed.items() if v is not None})
    # 扫描目录下的 .meta.xml / .xml（跳过 rpc / incidence / Check）
    best = None
    for dirpath, _, files in os.walk(root_dir or "."):
        for fn in files:
            low = fn.lower()
            if low.endswith(".xml") and "meta" in low:
                best = os.path.join(dirpath, fn)
                break
        if best:
            break
    if best:
        flat = parse_meta_xml(best)
        meta["xml_fields"] = {k: str(v) for k, v in flat.items()
                              if k in _KEY_HINTS or "orbit" in k or "satellite" in k}
        for tag, val in flat.items():
            t = tag.lower()
            v = _num(val)
            if v is None:
                continue
            lam_m, warn = _resolve_wavelength(t, v)
            if lam_m is not None:
                meta["wavelength"] = lam_m
            if warn:
                _warn_meta(meta, warn)
        for field, hints in _KEY_HINTS.items():
            if field == "wavelength":
                continue                      # 上面已按单位分别处理
            for tag, val in flat.items():
                t = tag.lower()
                if any(h in t for h in hints):
                    v = _num(val)
                    if v is not None:
                        meta[field] = v
                        break
    if meta.get("wavelength"):
        meta["wavelength"] = float(meta["wavelength"])
    return meta


def parse_product_name(name: str) -> dict:
    """解析 LT-1 产品命名：
    卫星_单双星_接收站_成像模式_圈号_经_纬_日期_产品类型_极化_级别_产品号
    例：LT1B_MONO_KRN_STRIP1_007176_E116.4_N41.1_20230624_SLC_HH_S2A_0000139636
    """
    out = {"satellite": None, "mode": None, "station": None, "beam": None,
           "orbit_no": None, "lon": None, "lat": None, "date": None,
           "product_type": None, "pol": None, "level": None, "serial": None}
    parts = re.split(r"[_\.]", name)
    for p in parts:
        u = p.upper()
        if u.startswith("LT1"):
            out["satellite"] = u
        elif u in ("MONO", "BIST"):
            out["mode"] = u
        elif u in ("MYN", "KAS", "SAY", "MDJ", "KRN", "TRM", "SAT"):
            out["station"] = u
        elif re.fullmatch(r"STRIP[1-5]|SCAN|SLID[1-4]|SPOT[1-2]", u):
            out["beam"] = u
        elif re.fullmatch(r"\d{6}", p):
            out["orbit_no"] = p
        elif re.fullmatch(r"[EW]\d{1,3}", u):
            out["lon"] = float(u[1:]) * (-1 if u[0] == "W" else 1)
        elif re.fullmatch(r"[NS]\d{1,2}", u):
            out["lat"] = float(u[1:]) * (-1 if u[0] == "S" else 1)
        elif re.fullmatch(r"\d{8}", p):
            out["date"] = f"{p[:4]}-{p[4:6]}-{p[6:]}"
        elif u in ("SLC", "MLC", "GRD"):
            out["product_type"] = u
        elif u in ("HH", "VV", "HV", "VH") and not out["pol"]:
            out["pol"] = u
        elif re.fullmatch(r"S\d[A-Z]*", u):
            out["level"] = u
        elif re.fullmatch(r"\d{9,}", p):
            out["serial"] = p
    return out


def _stream_block_avg(src, out_shape: tuple, is_complex: bool) -> np.ndarray:
    """窗口分块读 + 逐块复均值降采样：避免整幅 SLC 驻留内存。

    复均值 = 按整数倍多视，保留相位。逐块读入的窗口高度按元素预算自适应，
    单块内存恒定（约 16 MB/波段），与影像幅宽无关；块间无重叠，输出与
    ``_block_avg`` 的语义完全一致（丢弃不能凑成整块的尾部行列）。
    """
    h, w = out_shape
    H, W = src.height, src.width
    hs, ws = max(1, H // h), max(1, W // w)
    h2, w2 = h * hs, w * ws
    out = np.empty((h, w), np.complex64)
    # 每次读入约 2e6 个复元素（≈16 MB），再切成若干输出行块
    src_rows_per_read = max(hs, 2_000_000 // max(w2, 1))
    out_rows_per_read = max(1, src_rows_per_read // hs)
    for r0 in range(0, h, out_rows_per_read):
        r1 = min(h, r0 + out_rows_per_read)
        window = Window(0, r0 * hs, w2, (r1 - r0) * hs)
        if is_complex:
            block = src.read(1, window=window)
        else:
            i = src.read(1, window=window)
            q = src.read(2, window=window)
            block = i + 1j * q
        block = np.asarray(block, np.complex64)
        out[r0:r1] = block.reshape(r1 - r0, hs, w, ws).mean(axis=(1, 3))
    return out


def _read_complex(src, out_shape: tuple) -> np.ndarray:
    """从 rasterio 数据集读出 complex64（兼容复数 GeoTIFF 与双通道 IQ GeoTIFF）

    按窗口分块读，不再 ``src.read(1)`` 整幅载入；返回数组与元数据不变。
    """
    dtype = np.dtype(src.dtypes[0])
    if dtype.kind == "c":
        return _stream_block_avg(src, out_shape, is_complex=True)
    if src.count >= 2 and dtype.kind == "f":
        return _stream_block_avg(src, out_shape, is_complex=False)
    raise RuntimeError(
        f"影像 dtype={src.dtypes} 不是复数 SLC；InSAR 需要复数影像，"
        "GRD/幅度产品无法干涉")


def _block_avg(arr: np.ndarray, out_shape: tuple) -> np.ndarray:
    """块复平均降采样（等价于按整数倍多视：复均值保留相位）"""
    h, w = out_shape
    H, W = arr.shape
    hs, ws = max(1, H // h), max(1, W // w)
    h2, w2 = h * hs, w * ws
    a = arr[:h2, :w2]
    z = a.reshape(h, hs, w, ws).mean(axis=(1, 3))
    return z.astype(np.complex64)


def read_slc(path: str, max_side: int | None = 2048) -> tuple:
    """读取复数 SLC，返回 (complex64 数组, profile dict)

    超过 max_side 时按块复平均降采样 —— 对复数而言这正是「多视」：
    平均保留相位信息，只是降低分辨率、抑制斑点。
    """
    with rasterio.open(path) as src:
        dtype = np.dtype(src.dtypes[0])
        if dtype.kind != "c" and not (src.count >= 2 and dtype.kind == "f"):
            raise RuntimeError(
                f"{os.path.basename(path)} 不含复数数据（dtype={src.dtypes}）；"
                "InSAR 需要 SLC 复数影像，GRD 幅度产品无法干涉")
        scale = 1
        if max_side and max(src.width, src.height) > max_side:
            scale = int(np.ceil(max(src.width, src.height) / max_side))
        out_shape = (max(1, src.height // scale), max(1, src.width // scale))
        slc = _read_complex(src, out_shape)
        # 降采样后每个输出像元覆盖 scale 个原始像元：按实际比例放大像元尺寸，
        # 保持地理范围不变（原来直接置 None 会让输出 GeoTIFF 丢失定位）。
        if scale == 1:
            transform = src.transform
        else:
            transform = src.transform * Affine.scale(
                src.width / slc.shape[1], src.height / slc.shape[0])
        profile = {"width": slc.shape[1], "height": slc.shape[0],
                   "transform": transform,
                   "crs": src.crs, "nodata": src.nodata,
                   "src_width": src.width, "src_height": src.height,
                   "downscale": scale}
    slc[~np.isfinite(slc)] = 0
    return slc, profile
