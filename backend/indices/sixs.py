"""6S 辐射传输引擎（Second Simulation of the Satellite Signal in the Solar Spectrum）

本模块把 6SV 1.1 可执行文件包装成「查表 + 逐像元反演」的大气校正器，
架构对齐 LaSRC / FLAASH / Sen2Cor 的标准做法：

    光谱响应加权 → 6S 计算 TOA↔地表反射率关系 → 由影像自身反演气溶胶光学厚度
    → 逐像元反演地表反射率

为什么这样做比「路径辐射扣除」专业：
  · 6S 逐 2.5 nm 做气体吸收（H2O / O3 / CO2 / O2 / CH4 / NO2 / CO）的带内平均，
    而不是拿中心波长近似；
  · Rayleigh 与气溶胶的多次散射、相函数、球反照率由辐射传输方程求解，
    不是单次散射近似；
  · 反演用 6S 输出的解析系数（xa, xb, xc）：
        L        = ρ_toa·E_s·cos(θs)/π
        y        = xa·L − xb
        ρ_surf   = y / (1 + xc·y)
    其中 xc 就是大气的球反照率，等价于 SOS 形式的 A + B·ρ/(1 − C·ρ)。

光谱响应（SRF）数据见 `data/srf.json`：Landsat 8/9 OLI 取自 6S 源码内嵌的
官方 RSR，Sentinel-2A MSI 取自 ESA COPE-GSEG-EOPG-TN-15-0007（1 nm）。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import tempfile

import numpy as np

from . import preprocess as pp

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.normpath(os.path.join(_HERE, "..", ".."))
_BIN = os.path.join(_ROOT, "tools", "sixs", "bin")
_SRF_PATH = os.path.join(_HERE, "data", "srf.json")
_LUT_DIR = os.path.join(_ROOT, "data", "cache", "sixs")

# 查表缓存版本：改动 parse() 解析字段或系数换算后 +1，旧缓存自动失效
CACHE_VER = 2

GRID_LO, GRID_STEP = 0.25, 0.0025

# 气溶胶光学厚度网格（550 nm）：覆盖清洁到重度污染
AOD_GRID = (0.02, 0.05, 0.10, 0.16, 0.24, 0.34, 0.48, 0.66, 0.90, 1.20)

# 气溶胶模型 → 6S 的 iaer 编号（0 无 / 1 大陆 / 2 海洋 / 3 城市 / 4 自定义组分）
IAER = {"rural": 1, "continental": 1, "maritime": 2, "urban": 3, "desert": 4}
# 自定义组分的比例：dust-like, water-soluble, oceanic, soot
C4 = {"desert": (0.80, 0.19, 0.00, 0.01)}

_SRF_CACHE: dict = {}
_LUT_MEM: dict = {}
_EXE_CACHE = {"path": None, "checked": False}


class SixsError(RuntimeError):
    """6S 调用或解析失败"""


# ---------------- 可执行文件 ----------------
def exe_path() -> str | None:
    """定位 sixs 可执行文件（环境变量 SIXS_EXE > 内置 tools/sixs/bin）"""
    if _EXE_CACHE["checked"]:
        return _EXE_CACHE["path"]
    cand = []
    env = os.environ.get("SIXS_EXE")
    if env:
        cand.append(env)
    cand += [os.path.join(_BIN, "sixs.exe"), os.path.join(_BIN, "sixs")]
    path = next((p for p in cand if p and os.path.isfile(p)), None)
    _EXE_CACHE.update({"path": path, "checked": True})
    return path


def available() -> bool:
    return exe_path() is not None


def describe() -> dict:
    """引擎信息（写入报告，便于回溯用的到底是哪套辐射传输）"""
    p = exe_path()
    return {"engine": "6SV", "version": "1.1", "exe": p,
            "available": bool(p),
            "srf": "OLI: 6S LDCM.f / MSI: ESA COPE-GSEG-EOPG-TN-15-0007",
            "note": None if p else "未找到 sixs 可执行文件"}


# ---------------- 光谱响应 ----------------
def _srf_table() -> dict:
    if not _SRF_CACHE:
        try:
            with open(_SRF_PATH, "r", encoding="utf-8") as f:
                _SRF_CACHE.update(json.load(f))
        except Exception:
            _SRF_CACHE.update({})
    return _SRF_CACHE


def srf(source: str, key: str) -> dict | None:
    """某波段的光谱响应：{start: 起始网格索引, values: 相对响应, cwl: 中心波长}"""
    tab = _srf_table().get(source) or {}
    item = tab.get(key)
    if not item:
        return None
    return {"start": int(item["start"]), "values": list(item["values"]),
            "cwl": item.get("cwl")}


def band_edges(source: str, key: str) -> tuple[float, float] | None:
    s = srf(source, key)
    if not s:
        return None
    return (GRID_LO + s["start"] * GRID_STEP,
            GRID_LO + (s["start"] + len(s["values"]) - 1) * GRID_STEP)


# ---------------- 卡片与调用 ----------------
def _fmt(v: float) -> str:
    return f"{v:.6g}"


def build_card(source: str, key: str, geom: dict, atmo: dict, aero: dict,
               aod: float, elev_km: float = 0.0,
               surf_refl: float = 0.05, rapp: float = -0.1) -> str:
    """构造 6SV 输入卡片（user-defined 几何 + 自定义 SRF + 指定 AOD）"""
    s = srf(source, key)
    if not s:
        raise SixsError(f"缺少 {source}/{key} 的光谱响应数据")
    wlinf = GRID_LO + s["start"] * GRID_STEP
    wlsup = GRID_LO + (s["start"] + len(s["values"]) - 1) * GRID_STEP
    iaer = IAER.get(aero.get("model", "rural"), 1)
    lines = [
        "0",                                        # igeom = 0 用户自定义几何
        " ".join(_fmt(x) for x in (geom["sza"], geom["saz"], geom["vza"],
                                   geom["vaz"], geom["month"], geom["day"])),
        "8",                                        # idatm = 8 用户给定水汽/臭氧
        f"{_fmt(atmo['wv'])} {_fmt(atmo['o3'])}",
        str(iaer),
    ]
    if iaer == 4:
        lines.append(" ".join(f"{v:.3f}" for v in C4.get(aero.get("model"), (0.8, 0.19, 0, 0.01))))
    lines += [
        "0",                                        # v = 0 → 下一行给 550nm AOD
        _fmt(aod),
        _fmt(-abs(float(elev_km))),                 # xps：目标海拔（km，负值）
        "-1000",                                    # xpp：-1000 = 星载
        "1",                                        # iwave = 1 用户自定义光谱响应
        f"{wlinf:.4f} {wlsup:.4f}",
    ]
    vals = s["values"]
    for i in range(0, len(vals), 10):               # list-directed 跨行继续
        lines.append(" ".join(f"{v:.5f}" for v in vals[i:i + 10]))
    lines += [
        "0",                                        # inhomo = 0 均一地表
        "0",                                        # idirec = 0 朗伯
        "0",                                        # igroun = 0 给定反射率
        _fmt(surf_refl),
        "0",                                        # irapp = 0 做大气校正
        _fmt(rapp),                                 # <0 时按反射率解读
    ]
    return "\n".join(lines) + "\n"


def run_card(card: str) -> str:
    """执行 6S，返回标准输出文本"""
    exe = exe_path()
    if not exe:
        raise SixsError("未找到 sixs 可执行文件（可设置环境变量 SIXS_EXE）")
    try:
        p = subprocess.run([exe], input=card.encode("utf-8"), cwd=os.path.dirname(exe),
                           capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        raise SixsError(f"6S 调用失败：{e}") from e
    out = p.stdout.decode("utf-8", "ignore")
    if p.returncode != 0 or "atmospheric correction result" not in out:
        tail = (out or p.stderr.decode("utf-8", "ignore"))[-400:].strip()
        raise SixsError(f"6S 返回码 {p.returncode}：{tail}")
    return out


# ---------------- 输出解析 ----------------
_NUM = r"([-+]?\d+\.?\d*(?:[EeDd][-+]?\d+)?)"


def _grab(out: str, pattern: str, count: int = 1):
    m = re.search(pattern, out)
    if not m:
        return None
    vals = [float(x.replace("D", "E")) for x in m.groups()[:count] if x is not None]
    return vals if count > 1 else (vals[0] if vals else None)


def _row3(out: str, label: str):
    """取表格行里三个数值（rayleigh / aerosols / total）"""
    m = re.search(label + r"\s*:?\s*" + _NUM + r"\s+" + _NUM + r"\s+" + _NUM, out)
    if not m:
        return None
    return [float(x) for x in m.groups()]


def _floats(line: str) -> list[float]:
    return [float(x.replace("D", "E")) for x in re.findall(_NUM, line)]


def _block(out: str, marker: str, n: int) -> list[list[float]]:
    """从 marker 所在行起，连续取 n 行「三个数值」的表格行"""
    lines = out.splitlines()
    for i, ln in enumerate(lines):
        if re.search(marker, ln):
            rows = []
            for j in range(i, min(i + n + 1, len(lines))):
                v = _floats(lines[j])
                if len(v) >= 3:
                    rows.append(v[-3:])
                if len(rows) == n:
                    return rows
            return rows
    return []


GAS_LABELS = ("global", "water", "ozone", "co2", "oxygen", "ch4", "no2", "co")
SCA_LABELS = ("rayleigh", "aerosol", "total")


def parse(out: str) -> dict:
    """把 6S 文本输出解析成结构化参数"""
    rec: dict = {}
    coef = _row3(out, r"coefficients xa xb xc")
    if not coef:
        raise SixsError("未能从 6S 输出解析 xa/xb/xc")
    rec["xa"], rec["xb"], rec["xc"] = coef

    # 太阳辐照度：'int. sol. spect (in w/m2)' 的数值在下一行，该行两个值分别是
    #   带内等效带宽（µm）与带内积分辐照度（W/m²）
    # 反射率换算需要的是「带内平均光谱辐照度」（W·m⁻²·µm⁻¹），故二者相除。
    es = None
    lines = out.splitlines()
    for i, ln in enumerate(lines):
        if "int. sol. spect" in ln and i + 1 < len(lines):
            v = _floats(lines[i + 1])
            if len(v) >= 2 and v[0] > 0:
                rec["band_width"] = v[0]
                rec["es_integrated"] = v[1]
                es = v[1] / v[0]
            elif v:
                es = v[-1]
            break
    if not es:
        raise SixsError("未能从 6S 输出解析太阳辐照度")
    rec["es"] = es

    rec["spherical_albedo"] = (_row3(out, r"spherical albedo") or [None] * 3)[2]
    tau = _row3(out, r"optical depth total") or [None] * 3
    rec["rayleigh_tau"], rec["aerosol_tau"], rec["total_tau"] = tau
    rec["path_refl"] = (_row3(out, r"reflectance I") or [None] * 3)[2]
    rec["phase_total"] = (_row3(out, r"phase function I") or [None] * 3)[2]
    rec["ssa_total"] = (_row3(out, r"sing\. scat\. albedo") or [None] * 3)[2]

    gas = {}
    for name, row in zip(GAS_LABELS, _block(out, r"global gas\. trans\.", 8)):
        gas[name] = {"down": row[0], "up": row[1], "total": row[2]}
    rec["gas"] = gas
    sca = {}
    for name, row in zip(SCA_LABELS, _block(out, r"rayl\.\s+sca\.\s+trans\.", 3)):
        sca[name] = {"down": row[0], "up": row[1], "total": row[2]}
    rec["scattering"] = sca

    rec["input_refl"] = _grab(out, r"input apparent reflectance\s*:\s*" + _NUM)
    # RAPP 正演给出的卫星端表观反射率（与 input_refl 配对，可用于校验解析式）
    rec["apparent_refl"] = _grab(
        out, r"(?<!input )apparent reflectance\s+" + _NUM)
    # 6S 自带的「atmospherically corrected reflectance」反演结果。注意它用的是
    # 另一套约定，与 RAPP 的表观反射率并不自洽（同一场景会把 0.1 反成 0.04），
    # 因此只作参考，不用它校验我们的系数。
    rec["lambertian"] = _grab(out, r"Lambertian case\s*:\s*" + _NUM)
    return rec


# ---------------- 系数与反演 ----------------
def coefs(rec: dict, sza: float) -> dict:
    """把 6S 的 radiance 形式系数换成 SOS 形式 ρ_toa = A + B·ρ/(1 − C·ρ)

    y = xa·L − xb,  L = ρ_toa·E_s·cosθs/π
    ⇒ ρ_toa = A + B·ρ/(1 + C·ρ)，  A = xb/k, B = 1/k, C = −xc,  k = xa·E_s·cosθs/π
    """
    k = rec["xa"] * rec["es"] * max(math.cos(math.radians(sza)), 0.02) / math.pi
    return {"A": rec["xb"] / k, "B": 1.0 / k, "C": -rec["xc"], "k": k}


def toa_of(refl, coef: dict):
    """地表反射率 → 表观反射率（6S 解析式）"""
    r = np.asarray(refl, np.float32)
    return (coef["A"] + coef["B"] * r / (1.0 + coef["C"] * r)).astype(np.float32)


def invert(toa, rec: dict):
    """表观反射率 → 地表反射率（用 6S 的 xa/xb/xc 解析式）

        y = xa·L − xb,  L = ρ_toa·E_s·cosθs/π
        ρ_s = y / (1 + xc·y)
    """
    coef = rec["coef"]
    a = np.asarray(toa, np.float32)
    y = np.float32(coef["k"]) * a - np.float32(rec["xb"])
    with np.errstate(divide="ignore", invalid="ignore"):
        out = y / (1.0 + np.float32(rec["xc"]) * y)
    return out.astype(np.float32)


# ---------------- 查表 ----------------
def _lut_key(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]


def geom_of(scene_meta: dict, cfg: dict) -> dict:
    """场景几何：太阳天顶/方位角、观测天顶角（近星下）、成像月与年积日

    6S 用月/年积日计算日地距离，因此必须传真实日期，否则反射率整体偏差 d²。
    """
    se = (scene_meta or {}).get("sun_elevation")
    sza = 90.0 - float(se) if se else 40.0
    sza = min(max(sza, 1.0), 80.0)
    saz = float((scene_meta or {}).get("sun_azimuth") or 0.0)
    date = str((scene_meta or {}).get("date") or "")[:10]
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", date)
    date_is_default = False
    if m:
        # 6S 卡片第 2 行要的是「月 + 月内日」，不是年积日；
        # 误传年积日会让日地距离与太阳位置全错，反射率整体偏差 d²。
        month, day = int(m.group(2)), int(date[8:10])
    else:
        month, day = 7, 15
        date_is_default = True
    return {"sza": round(sza, 2), "saz": round(saz, 1), "vza": 0.0, "vaz": 0.0,
            "month": int(month), "day": int(day),
            "date_is_default": date_is_default,
            "warning": ("元数据缺成像日期，6S 几何默认 7 月 15 日："
                        "日地距离与太阳位置偏差可达约 3%（冬季更明显），"
                        "建议补全 MTL/元数据后重算") if date_is_default else None}


def geom_from(sun_elevation: float | None) -> dict:
    """只有太阳高度角时的最小几何（用于单波段兜底路径）"""
    sza = 90.0 - float(sun_elevation) if sun_elevation else 40.0
    return {"sza": round(min(max(sza, 1.0), 80.0), 2), "saz": 0.0, "vza": 0.0,
            "vaz": 0.0, "month": 7, "day": 15}


def atmo_of(cfg: dict) -> dict:
    am = pp.ATMO_MODELS.get(cfg.get("atmo"), pp.ATMO_MODELS["mls"])
    wv = float(cfg.get("wv") or 0.0) or float(am["wv"])
    return {"wv": wv, "o3": float(am["o3"])}


class Lut:
    """某景某波段的 6S 系数查表（按 AOD 网格）"""

    def __init__(self, source: str, key: str, geom: dict, atmo: dict,
                 aero: dict, elev: float, grid=AOD_GRID):
        self.source, self.key = source, key
        self.geom, self.atmo, self.aero = geom, atmo, aero
        self.elev, self.grid = float(elev), list(grid)
        self.rows: list[dict] = []
        self.meta: dict = {}

    # -- 构建/缓存 --
    def payload(self) -> dict:
        return {"v": CACHE_VER,
                "source": self.source, "key": self.key, "geom": self.geom,
                "atmo": self.atmo, "aero": self.aero, "elev": round(self.elev, 4),
                "grid": [round(a, 4) for a in self.grid]}

    def path(self) -> str:
        return os.path.join(_LUT_DIR, _lut_key(self.payload()) + ".json")

    def load(self) -> bool:
        p = self.path()
        if p in _LUT_MEM:
            self.rows, self.meta = _LUT_MEM[p]
            return True
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            self.rows, self.meta = d["rows"], d.get("meta") or {}
            _LUT_MEM[p] = (self.rows, self.meta)
            return True
        except Exception:
            return False

    def build(self, progress=None) -> "Lut":
        if self.load():
            return self
        rows = []
        for i, aod in enumerate(self.grid):
            card = build_card(self.source, self.key, self.geom, self.atmo,
                              self.aero, aod, self.elev)
            rec = parse(run_card(card))
            rec["aod"] = aod
            rec["coef"] = coefs(rec, self.geom["sza"])
            rows.append(rec)
            if progress:
                progress((i + 1) / len(self.grid))
        self.rows = rows
        self.meta = {"source": self.source, "band": self.key, "geom": self.geom,
                     "atmo": self.atmo, "aerosol": self.aero,
                     "elev": self.elev, "engine": describe()}
        try:
            os.makedirs(_LUT_DIR, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=_LUT_DIR, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"rows": rows, "meta": self.meta}, f)
            os.replace(tmp, self.path())
        except Exception:
            pass
        _LUT_MEM[self.path()] = (self.rows, self.meta)
        return self

    # -- 插值 --
    def at(self, aod: float) -> dict:
        """按 AOD 线性插值系数（系数随 AOD 平滑，插值误差 <0.3%）"""
        if not self.rows:
            raise SixsError("查表为空")
        g = [r["aod"] for r in self.rows]
        a_req = float(aod)
        a = float(min(max(a_req, g[0]), g[-1]))
        j = int(np.searchsorted(g, a, side="right") - 1)
        j = min(max(j, 0), len(g) - 2)
        a0, a1 = g[j], g[j + 1]
        w = 0.0 if a1 == a0 else (a - a0) / (a1 - a0)
        r0, r1 = self.rows[j], self.rows[j + 1]

        def lerp(field, sub=None):
            v0 = r0[sub][field] if sub else r0[field]
            v1 = r1[sub][field] if sub else r1[field]
            if v0 is None or v1 is None:
                return None
            return float(v0 + (v1 - v0) * w)

        out = {f: lerp(f) for f in ("xa", "xb", "xc", "es", "spherical_albedo",
                                    "rayleigh_tau", "aerosol_tau", "total_tau",
                                    "path_refl", "ssa_total")}
        out["aod"] = a
        if abs(a_req - a) > 1e-9:
            # 查表范围外不再静默截断：记录原始请求值与钳制标记供报告追溯
            out["aod_clamped"] = True
            out["aod_requested"] = round(a_req, 4)
            out["aod_clamp_note"] = (
                f"请求 AOD={a_req:.3f} 超出查表范围 [{g[0]:.3f}, {g[-1]:.3f}]，"
                f"已钳制到 {a:.3f}")
        out["coef"] = coefs(out, self.geom["sza"])
        out["gas"] = {k: {kk: float(r0["gas"][k][kk] + (r1["gas"][k][kk] - r0["gas"][k][kk]) * w)
                          for kk in r0["gas"][k]} for k in r0["gas"]} if r0.get("gas") else {}
        out["scattering"] = {k: {kk: float(r0["scattering"][k][kk]
                                           + (r1["scattering"][k][kk] - r0["scattering"][k][kk]) * w)
                                 for kk in r0["scattering"][k]}
                             for k in (r0.get("scattering") or {})}
        return out


def _lut_for(source, key, geom, atmo, aero, elev, progress=None) -> Lut:
    lut = Lut(source, key, geom, atmo, aero, elev)
    return lut.build(progress)


# ---------------- 气溶胶反演 ----------------
def retrieve_aod(luts: dict, toa: dict, dark_refl: dict, tol: float = 5e-4) -> dict:
    """由暗像元反演 550 nm 气溶胶光学厚度（dark target 方法）

    对每个可用波段，求使 6S 预测的 TOA 反射率等于实测暗像元 TOA 反射率的 AOD，
    取各波段反演值的中位数（蓝/红波段权重最高，与 MODIS/LaSRC 一致）。
    """
    est = {}
    for key, lut in luts.items():
        obs = toa.get(key)
        rho_d = dark_refl.get(key)
        if obs is None or rho_d is None or not np.isfinite(obs):
            continue
        g = [r["aod"] for r in lut.rows]
        model = [float(toa_of(rho_d, r["coef"])) for r in lut.rows]
        # 模型 TOA 随 AOD 单调递增 → 线性插值反解
        if not (min(model) <= obs <= max(model)):
            continue
        for j in range(len(g) - 1):
            if model[j] <= obs <= model[j + 1]:
                w = 0.0 if model[j + 1] == model[j] else (obs - model[j]) / (model[j + 1] - model[j])
                est[key] = float(g[j] + (g[j + 1] - g[j]) * w)
                break
    if not est:
        return {"aod": None, "bands": {}, "ok": False}
    weight = {"blue": 1.0, "red": 1.0, "green": 0.6, "nir": 0.3,
              "swir1": 0.2, "swir2": 0.1}
    vals, ws = [], []
    for k, v in est.items():
        w = weight.get(k, 0.2)
        vals.append(v)
        ws.append(w)
    order = np.argsort(vals)
    med = float(np.median(np.asarray(vals)[order]))
    # 用加权中位数压住个别波段离群
    acc, half = 0.0, sum(ws) / 2
    pick = med
    for i in order:
        acc += ws[i]
        if acc >= half:
            pick = float(vals[i])
            break
    return {"aod": round(pick, 4), "bands": {k: round(v, 4) for k, v in est.items()},
            "median": round(med, 4), "ok": True, "spread": round(float(max(vals) - min(vals)), 4)}


def dark_reference(toa: dict, swir_dark: float | None = None,
                   pct: float = 1.0) -> dict:
    """暗像元地表反射率假设（DDV：ρ_red≈ρ_swir1/2，ρ_blue≈ρ_red/2）

    缺 SWIR 时退化为固定暗目标 0.01（即经典 DOS 假设）。
    """
    base = swir_dark
    if base is None:
        s = toa.get("swir1")
        base = float(np.nanpercentile(s, max(pct, 2.0))) * 0.6 if s is not None else 0.02
    base = float(min(max(base, 0.01), 0.15))
    return {"swir1": round(base, 4), "swir2": round(base * 1.4, 4),
            "red": round(base * 0.5, 4), "blue": round(base * 0.25, 4),
            "green": round(base * 0.35, 4), "nir": round(base * 1.2, 4),
            "basis": "TOA 暗像元（初值）"}


DDV_RATIO = {"red": 0.5, "blue": 0.25, "green": 0.35, "nir": 1.2, "swir2": 1.4}
DDV_CAP = 0.15          # SWIR1 地表反射率超过此值 → 判为「无浓密植被」，退回固定暗目标


def ddv_mask(arrs: dict, min_frac: float = 0.005):
    """浓密植被暗像元掩膜（NDVI 高分位且 NDVI>0.45）

    MODIS/LaSRC 的暗目标法只在浓密植被上成立；亮地表（荒漠、城市、雪）
    没有可用的暗端元，必须显式识别出来，避免反演出虚假气溶胶。
    """
    red, nir = arrs.get("red"), arrs.get("nir")
    if red is None or nir is None:
        return None
    r = np.asarray(red, np.float32)
    n = np.asarray(nir, np.float32)
    with np.errstate(divide="ignore", invalid="ignore"):
        ndvi = (n - r) / (n + r)
    ok = np.isfinite(ndvi)
    if ok.sum() < 200:
        return None
    th = max(float(np.percentile(ndvi[ok], 90)), 0.45)
    m = ok & (ndvi >= th)
    # 云防护：薄卷云/云边缘的 NDVI 也可很高但 TOA 极亮，会把暗目标观测
    # 拉高、反演出偏大 AOD（MODIS DT 法要求蓝光亮度检验）。剔除蓝光
    # 前 40% 亮的候选点，保留相对较暗的浓密植被。
    blue = arrs.get("blue")
    if blue is not None:
        b = np.asarray(blue, np.float32)
        okb = ok & np.isfinite(b)
        if int(okb.sum()) >= 200:
            m &= b <= np.percentile(b[okb], 60)
    if m.sum() < max(100, int(ok.sum() * min_frac)):
        return None
    return m


def dark_from_surface(surf: dict, swir_dark: float | None = None,
                      pct: float = 5.0, mask=None) -> dict:
    """由当前校正结果反推暗像元地表反射率（DDV 自洽迭代用）

    优先用浓密植被掩膜内的 SWIR1 地表反射率中位数；没有掩膜时退回 SWIR1 低分位。
    若连最暗的像元都在 0.15 以上（荒漠/城市/雪），说明不存在浓密植被，
    DDV 比例不成立 —— 返回「无浓密植被」标记，由上层改用默认/外部 AOD。
    """
    s = surf.get("swir1")
    rho = swir_dark
    basis = "外部 SWIR 暗像元"
    if rho is None and s is not None:
        v = np.asarray(s, np.float32)
        if mask is not None:
            sel = v[mask]
            sel = sel[np.isfinite(sel)]
            if sel.size >= 50:
                rho = float(np.median(sel))
                basis = "DDV 浓密植被端元"
        if rho is None:
            v = v[np.isfinite(v)]
            if v.size >= 50:
                rho = float(np.percentile(v, max(pct, 1.0)))
                basis = f"SWIR1 低分位（P{max(pct, 1.0):.0f}）"
    if rho is None:
        out = {"swir1": 0.02, "basis": "固定暗目标（无 SWIR）"}
        for k, r in DDV_RATIO.items():
            out[k] = round(0.02 * r, 4)
        return out
    if rho > DDV_CAP and swir_dark is None:
        out = {"swir1": 0.02, "basis": "无浓密植被（回退固定暗目标）"}
        for k, r in DDV_RATIO.items():
            out[k] = round(0.02 * r, 4)
        return out
    rho = float(min(max(rho, 0.01), DDV_CAP))
    out = {"swir1": round(rho, 4), "basis": basis}
    for k, r in DDV_RATIO.items():
        out[k] = round(min(rho * r, 0.35), 4)
    return out


def _solve_aod_iter(luts: dict, arrs: dict, pct: float,
                    swir_dark: float | None, iters: int = 4) -> tuple:
    """迭代暗目标法反演 AOD（自洽：地表反射率 ↔ 气溶胶光学厚度）

    初值 0.15 → 校正 → 取暗端元地表反射率 → 重解 AOD → 阻尼更新，
    收敛判据 0.01。这是 MODIS/LaSRC 暗目标法的最小实现。
    """
    aod = 0.15
    hist, rec = [], {}

    def _fallback(note: str) -> tuple:
        return 0.15, {"aod": 0.15, "ok": False, "bands": {},
                      "iterations": hist,
                      "dark_reference": dark_from_surface({}, swir_dark, pct),
                      "note": note}

    def _obs_in(mask) -> dict:
        """观测 TOA 暗目标只在 DDV 掩膜像元上取分位（与 dark 同像元集合）"""
        out = {}
        for k, arr in arrs.items():
            if k not in luts:
                continue
            v = np.asarray(arr, np.float32)[mask]
            v = v[np.isfinite(v)]
            if v.size >= 16:
                out[k] = float(np.percentile(v, max(pct, 2.0)))
        return out

    mask = ddv_mask(arrs)
    if mask is None:
        return _fallback("该景缺少浓密植被暗像元（DDV 掩膜像元不足），气溶胶无法由影像自身"
                         "反演，已采用默认 AOD=0.15（建议手动指定 AOD 或改用外部气溶胶产品）")
    for _ in range(max(iters, 1)):
        surf = {k: invert(arrs[k], luts[k].at(aod)) for k in arrs if k in luts}
        # 自洽迭代：按更新后的地表反射率重算 DDV 掩膜，obs 与 dark 必须
        # 取自同一像元集合，否则 AOD 会被非暗目标像元系统拉偏。
        mask_new = ddv_mask(surf)
        if mask_new is None:
            return _fallback("迭代中按地表反射率重算的 DDV 掩膜像元不足，暗目标假设失效，"
                             "已采用默认 AOD=0.15（建议手动指定 AOD）")
        mask = mask_new
        obs = _obs_in(mask)
        dark = dark_from_surface(surf, swir_dark, pct, mask)
        if "无浓密植被" in str(dark.get("basis", "")):
            # 亮地表场景：暗目标法没有物理基础，硬反演只会得到虚假 AOD
            return _fallback("该景缺少浓密植被暗像元（SWIR 暗目标过亮），气溶胶无法由影像"
                             "自身反演，已采用默认 AOD=0.15（建议手动指定 AOD）")
        got = retrieve_aod(luts, obs, dark)
        if not got.get("ok"):
            break
        rec = {**got, "dark_reference": dark, "ddv_px": int(mask.sum())}
        new = float(got["aod"])
        hist.append(round(new, 4))
        if abs(new - aod) <= 0.01:
            aod = new
            break
        aod = 0.5 * aod + 0.5 * new
    rec = {**rec, "iterations": hist, "ok": bool(hist)}
    if not rec["ok"] and not rec.get("note"):
        rec["note"] = ("各波段暗像元反解的 AOD 相互矛盾（离散度过大），"
                       "已采用兜底 AOD=0.15，建议手动指定 AOD 或改用外部气溶胶产品")
    return round(float(aod), 4), rec


# ---------------- 对外接口 ----------------
def atcorr_band(arr, source: str, key: str, geom: dict, atmo: dict, aero: dict,
                elev: float, aod: float | None = None,
                dark: float = 0.02, progress=None) -> tuple:
    """单波段大气校正：返回 (地表反射率, 记录)"""
    lut = _lut_for(source, key, geom, atmo, aero, elev, progress)
    if aod is None:
        got = retrieve_aod({key: lut},
                           {key: float(np.nanpercentile(arr, 2.0))}, {key: dark})
        aod = got.get("aod") or 0.15
    rec = lut.at(aod)
    a = np.asarray(arr, np.float32)
    surf = invert(a, rec)
    valid = np.isfinite(a)
    neg_m = valid & (surf < 0)
    neg_px = int(neg_m.sum())
    neg = float(neg_px / max(int(valid.sum()), 1) * 100)
    # 负反射率保留：6S 反演的负值说明该像元过校正（气溶胶偏高），
    # 截断为 0 会破坏 NDVI/MNDWI 的分母并掩盖校正质量信息。
    surf = surf.astype(np.float32)
    surf[~valid | ~np.isfinite(surf)] = np.nan
    out = {"method": "6s", "aod": round(float(aod), 4),
                  "xa": round(rec["xa"], 6), "xb": round(rec["xb"], 6),
                  "xc": round(rec["xc"], 6), "es": round(rec["es"], 3),
                  "neg_pct": round(neg, 2), "neg_px": neg_px,
                  "neg_kept": bool(neg_px),
                  "coef": {k: round(float(v), 6) for k, v in rec["coef"].items()},
                  "rt": {"aod550": round(float(aod), 4),
                         "spherical_albedo": round(float(rec["spherical_albedo"]), 4),
                         "rayleigh_tau": round(float(rec["rayleigh_tau"]), 4),
                         "aerosol_tau": round(float(rec["aerosol_tau"]), 4),
                         "tau": round(float(rec["total_tau"]), 4),
                         "path": round(float(rec["path_refl"]), 4),
                         "t_down": round(float(rec["scattering"]["total"]["down"]), 4),
                         "t_up": round(float(rec["scattering"]["total"]["up"]), 4),
                         "sun_zenith": geom["sza"],
                         "vis": round(3.912 / max(float(rec["total_tau"]), 1e-3), 2),
                         "aerosol_model": aero.get("model"), "elev": elev},
                  "gas": rec.get("gas"),
                  "aod_clamped": bool(rec.get("aod_clamped")),
                  "aod_requested": rec.get("aod_requested")}
    if neg > 1.0:
        out["warning"] = (f"6S 反演后 {neg:.1f}% 像元为负反射率（已保留用于指数计算，"
                          "预览着色才截断到 0），提示 AOD 可能偏高")
    return surf, out


def diagnose(source: str, keys, geom: dict, atmo: dict, aero: dict,
             elev: float = 0.0, aod: float = 0.15, progress=None) -> dict:
    """只算大气参数、不改数值（用于 L2 产品的「大气影响量级」诊断）

    L2 产品已是地表反射率，再反演会造成二次校正；这里给出 6S 在给定 AOD 下
    的路径辐射、上/下行透过率、球反照率与气体吸收，供判断大气影响大小。
    """
    bands = {}
    for i, key in enumerate(keys):
        lut = _lut_for(source, key, geom, atmo, aero, elev,
                       (lambda f, i=i: progress((i + f) / max(len(keys), 1)))
                       if progress else None)
        r = lut.at(aod)
        bands[key] = {
            "aod550": round(float(r["aod"]), 4),
            "path_reflectance": round(float(r["path_refl"]), 4),
            "spherical_albedo": round(float(r["spherical_albedo"]), 4),
            "rayleigh_tau": round(float(r["rayleigh_tau"]), 4),
            "aerosol_tau": round(float(r["aerosol_tau"]), 4),
            "total_tau": round(float(r["total_tau"]), 4),
            "t_down": round(float(r["scattering"]["total"]["down"]), 4),
            "t_up": round(float(r["scattering"]["total"]["up"]), 4),
            "t_gas": round(float(r["gas"]["global"]["total"]), 4),
            "t_water": round(float(r["gas"].get("water", {}).get("total", 1.0)), 4),
            "t_ozone": round(float(r["gas"].get("ozone", {}).get("total", 1.0)), 4),
            "es": round(float(r["es"]), 2),
        }
    return {"aod550": round(float(aod), 4), "bands": bands, "geom": geom,
            "atmo": atmo, "aerosol": aero, "elev": elev,
            "engine": describe(), "applied": False}


def atcorr(arrs: dict, source: str, geom: dict, atmo: dict, aero: dict,
           elev: float, aod: float | None = None, pct: float = 1.0,
           swir_dark: float | None = None, progress=None) -> tuple:
    """多波段大气校正（共享同一次 AOD 反演）

    arrs: {波段: TOA 反射率}
    返回 ({波段: 地表反射率}, 汇总记录)
    """
    luts, toa_dark = {}, {}
    for i, key in enumerate(arrs):
        # 进度回调要绑定当前波段序号：默认参数在**定义时**求值，
        # 直接引用循环外不存在的名字会立刻 NameError（曾经写成 i=i 但
        # 循环变量是 key，传了 progress 就崩）。
        luts[key] = _lut_for(source, key, geom, atmo, aero, elev,
                             (lambda f, _i=i: progress(
                                 (_i + f) / len(arrs), "6S 查表…"))
                             if progress else None)
        toa_dark[key] = float(np.nanpercentile(arrs[key], max(pct, 2.0)))
    if aod is None:
        aod, aod_rec = _solve_aod_iter(luts, arrs, pct, swir_dark)
        dark = aod_rec.get("dark_reference") or dark_reference(toa_dark, swir_dark, pct)
    else:
        dark = dict(dark_from_surface({}, swir_dark))
        # 固定 AOD 时暗端元只是参考量，不参与反演，标注清楚避免误读
        dark["basis"] = "手动指定 AOD（未做暗像元反演）"
        aod_rec = {"aod": aod, "ok": True, "bands": {}, "fixed": True,
                   "iterations": [], "dark_reference": dark}
    out, recs = {}, {}
    for key, arr in arrs.items():
        lut = luts[key]
        rec = lut.at(aod)
        a = np.asarray(arr, np.float32)
        valid = np.isfinite(a)
        surf = invert(a, rec)
        neg_m = valid & (surf < 0)
        neg_px = int(neg_m.sum())
        neg = float(neg_px / max(int(valid.sum()), 1) * 100)
        # 保留负反射率：过校正像元是 AOD/地表假设的诊断信号，NDVI/MNDWI
        # 可正确处理负值；回写 0 会制造假的低反射率平台。
        surf = surf.astype(np.float32)
        surf[~valid | ~np.isfinite(surf)] = np.nan
        out[key] = surf
        recs[key] = {"method": "6s", "aod": round(float(aod), 4),
                     "xa": round(rec["xa"], 6), "xb": round(rec["xb"], 6),
                     "xc": round(rec["xc"], 6), "es": round(rec["es"], 3),
                     "neg_pct": round(neg, 2), "neg_px": neg_px,
                     "neg_kept": bool(neg_px),
                     "aod_clamped": bool(rec.get("aod_clamped")),
                     "aod_requested": rec.get("aod_requested"),
                     "coef": {k: round(float(v), 6) for k, v in rec["coef"].items()},
                     "toa_dark": round(float(toa_dark[key]), 4),
                     "dark_surface": dark.get(key),
                     "rt": {"aod550": round(float(aod), 4),
                            "spherical_albedo": round(float(rec["spherical_albedo"]), 4),
                            "rayleigh_tau": round(float(rec["rayleigh_tau"]), 4),
                            "aerosol_tau": round(float(rec["aerosol_tau"]), 4),
                            "tau": round(float(rec["total_tau"]), 4),
                            "path": round(float(rec["path_refl"]), 4),
                            "t_down": round(float(rec["scattering"]["total"]["down"]), 4),
                            "t_up": round(float(rec["scattering"]["total"]["up"]), 4),
                            "sun_zenith": geom["sza"],
                            "vis": round(3.912 / max(float(rec["total_tau"]), 1e-3), 2),
                            "aerosol_model": aero.get("model"), "elev": elev},
                     "gas": rec.get("gas")}
    for k, r in recs.items():
        if r["neg_pct"] > 1.0:
            r["warning"] = (f"{k} 波段反演后负反射率 {r['neg_pct']:.1f}%"
                            "（已保留用于计算，预览才截断），提示 AOD 可能偏高")
    # AOD 查表钳制信息向上汇总到报告，避免静默使用端点值
    clamped = [k for k, r in recs.items() if r.get("aod_clamped")]
    if clamped:
        aod_rec = {**aod_rec, "aod_clamped": True,
                   "aod_requested": recs[clamped[0]].get("aod_requested"),
                   "aod_clamp_bands": clamped,
                   "note": (aod_rec.get("note") or "")
                   + f"；请求 AOD 超出查表范围，已在 {'/'.join(clamped)} 波段钳制到端点"}
    summary = {"method": "6s", "applied": True, "aod": round(float(aod), 4),
               "aod_rec": aod_rec, "dark_reference": dark, "geom": geom,
               "atmo": atmo, "aerosol": aero, "elev": elev,
               "engine": describe()}
    return out, {"bands": recs, **summary}
