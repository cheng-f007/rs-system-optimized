"""指数处理调度：场景 -> 指数流水线

统一承担：波段网格对齐、反射率定标、云掩膜、参数校验、批处理与进度上报。
"""
import csv
import json
import os
import shutil
import time
from urllib.parse import quote

import numpy as np
from rasterio.enums import Resampling
from rasterio.transform import Affine, array_bounds
from rasterio.warp import reproject, transform_bounds
from rasterio.windows import Window, from_bounds

from ..config import get_results_root, get_scene
from . import normalize, preprocess, registry, sixs
from .geom import bbox_of, mask_for_grid
from .lst import run_lst
from .ndvi_fvc import run_evi, run_fvc, run_ndvi, run_savi
from .rsei import run_rsei
from .tvdi import run_tvdi
from .urban import run_ibi, run_ndbi, run_utfvi
from .utils import (align_to_grid, build_cloud_mask, dilate, downsample_rgb,
                    read_band_grid, read_profile, results_base, s2_boa_offset,
                    save_png, stats)
from .water_soil import run_bsi, run_ndwi

RUNNERS = {"NDVI": run_ndvi, "FVC": run_fvc, "SAVI": run_savi, "EVI": run_evi,
           "NDWI": run_ndwi, "BSI": run_bsi, "LST": run_lst,
           "TVDI": run_tvdi, "RSEI": run_rsei,
           "NDBI": run_ndbi, "IBI": run_ibi, "UTFVI": run_utfvi}

THERMAL_REQUIRED = {"LST", "TVDI", "UTFVI"}


def _max_px(gopts: dict) -> int:
    try:
        return int(float((gopts or {}).get("max_px") or 0))
    except (TypeError, ValueError):
        return 0


class SceneCtx:
    """一次计算所需的全部上下文：统一网格 + 掩膜 + 定标"""

    def __init__(self, scene: dict, profile: dict, bbox, gopts: dict,
                 params: dict | None = None, clip: dict | None = None,
                 adjust: dict | None = None, full_scene: bool = False):
        self.scene = scene
        self.profile = profile
        self.bbox = bbox
        self.opts = gopts
        self.params = params or {}
        self.clip = clip or None
        self.adjust = adjust or None    # {波段: (gain, bias)} 相对辐射归一化系数
        # 整景重试模式：计算期只应用云掩膜、不并入边界掩膜（保留整景像元供
        # TVDI 特征空间拟合/RSEI PCA 使用），输出期再按边界裁剪、统计分母仍
        # 用边界内像元数。self.inside 在两种模式下都会被 _clip_mask() 计算。
        self.full_scene = bool(full_scene)
        self.max_px = _max_px(gopts)
        self.source = scene.get("source", "sentinel")
        self.paths = {k: p for k, p in (scene.get("bands") or {}).items()
                      if os.path.exists(p)}
        self.offset = s2_boa_offset(scene) if self.source == "sentinel" else 0.0
        # ---- 预处理：先读元数据，再按产品级别逐景自动匹配 ----
        self.meta = preprocess.read_meta(scene)
        self.level = preprocess.detect_level(scene, self.meta)
        self.pp_recommend = preprocess.recommend_preprocess(
            scene, self.meta, sixs_available=None)
        auto = str(gopts.get("pp_auto", "0")).strip().lower() in ("1", "true", "yes", "on")
        self.pp_auto = auto
        self.pp_source = "auto" if auto else "manual"
        pp_opts = dict(gopts)
        if auto:
            # 逐景覆盖，且不修改外部共享的 gopts（批次里可能混合 L1/L2）
            pp_opts["preprocess"] = self.pp_recommend["mode"]
            pp_opts["pp_method"] = self.pp_recommend["method"]
        self.pp = preprocess.clean_cfg(pp_opts)
        self.pp_bands: dict = {}       # {波段: 定标/校正记录}
        self._swir_ref = None          # SWIR 参考 DOS 的暗像元缓存（None=未算）
        self._swir_key = ("swir1" if "swir1" in self.paths
                          else ("swir2" if "swir2" in self.paths else None))
        self._raw: dict = {}
        self._refl: dict = {}
        self._sixs_rec: dict | None = None   # 6S 多波段协同反演记录（惰性）
        self._sixs_done = False
        self.shape = (int(profile["height"]), int(profile["width"]))
        self.inside = None          # 边界内 True（未裁剪时 None）
        self.cloud_mask = None      # 云/无效像元 True
        self.cloud_errors: list[str] = []   # 云掩膜读取/构建失败，写入质量预警
        self.mask = self._build_mask()

    # ---------- 掩膜 ----------
    def _clip_mask(self):
        """按边界多边形栅格化：True=边界内（逐像元判定，非外包矩形）"""
        if not self.clip:
            return None
        gj = self.clip.get("geojson") if isinstance(self.clip, dict) else self.clip
        if not gj:
            return None
        at = bool(self.clip.get("all_touched", False))
        try:
            inside = mask_for_grid(gj, self.profile["transform"], self.shape,
                                   self.profile.get("crs"), all_touched=at)
        except ValueError as e:
            raise RuntimeError(f"边界裁剪失败：{e}")
        self.inside = inside
        return inside

    def _build_cloud(self):
        strategy = self.opts.get("mask", "cloud")
        if strategy == "none":
            return None
        key = "qa" if self.source == "landsat" else "scl"
        path = self.paths.get(key)
        if not path:
            return None
        try:
            raw, tr = read_band_grid(path, self.bbox, raw=True, max_px=self.max_px)
            bad = build_cloud_mask(self.source, raw, strategy)
            m = align_to_grid(bad, tr, self.profile["transform"], self.shape,
                              fill=True)
            self.cloud_mask = dilate(m, self.opts.get("dilate", 0))
            return self.cloud_mask
        except Exception as e:
            # 不静默吞异常：计算继续，但必须在结果质量与 stats.json 里说明
            # 本轮没有做云剔除，避免用户把云污染结果当成干净结果。
            self.cloud_errors.append(
                f"云掩膜波段读取失败（{type(e).__name__}: {e}），本次未做云剔除；"
                "请检查 QA/SCL 波段是否齐全可读")
            return None

    def _build_mask(self):
        # 无论哪种模式都先栅格化边界：_clip_mask() 会设置 self.inside，
        # 供输出裁剪与 total_px 统计分母使用。
        inside = self._clip_mask()
        cloud = self._build_cloud()
        if self.full_scene:
            # 整景重试：计算期不并入边界掩膜，只保留云掩膜，让全局统计
            # （TVDI 干湿边/RSEI 主成分）用整景像元，避免边界内样本不足失败。
            return cloud
        if inside is None:
            return cloud
        if cloud is None:
            return ~inside
        return cloud | ~inside

    # ---------- 波段 ----------
    def raw(self, key: str) -> np.ndarray:
        if key not in self._raw:
            path = self.paths.get(key)
            if not path:
                raise KeyError(key)
            arr, tr = read_band_grid(path, self.bbox, max_px=self.max_px)
            if arr.shape != self.shape:
                # 连续反射率（20m SWIR/红边等升到 10m）用双线性，消除块状台阶；
                # SCL/QA 等分类波段仍走最近邻，保持类别值不被插值出来。
                rs = "nearest" if key in ("scl", "qa") else "bilinear"
                arr = align_to_grid(arr, tr, self.profile["transform"],
                                    self.shape, resampling=rs)
            if self.mask is not None:
                arr[self.mask] = np.nan
            self._raw[key] = arr
        return self._raw[key]

    def refl(self, key: str) -> np.ndarray:
        if key not in self._refl:
            if (self.pp.get("method") == "6s" and self.level == "L1"
                    and key in preprocess.REFLECTIVE):
                # 6S 需要多波段共用同一次气溶胶反演：一次性处理全部波段
                self._apply_6s()
                if key in self._refl:
                    return self._refl[key]
            out, rec = preprocess.apply(self.raw(key), key, self.source,
                                        self.level, self.meta, self.pp,
                                        self.offset, self._pp_swir_dark(),
                                        self._swir_key or "swir1")
            self.pp_bands[key] = rec
            adj = (self.adjust or {}).get(key)
            if adj:      # 相对辐射归一化：线性拉齐到参考期基准
                g, b = float(adj[0]), float(adj[1])
                out = out.astype(np.float32) * np.float32(g) + np.float32(b)
                out[~np.isfinite(out)] = np.nan
                rec["normalized"] = True
            self._refl[key] = out
            # 内存释放：反射率已生成，原始 DN 波段不再需要（大影像下
            # raw+refl 双份保存会占 3-4GB）；需要时 raw() 会重新读取
            self._raw.pop(key, None)
        return self._refl[key]

    def _apply_6s(self):
        """6S 专业大气校正：全部反射波段共用一次 AOD 反演"""
        if self._sixs_done:
            return
        self._sixs_done = True
        keys = [k for k in preprocess.REFLECTIVE if k in self.paths]
        if not keys:
            return
        toa, crecs = {}, {}
        for k in keys:
            toa[k], crecs[k] = preprocess.calibrate(self.raw(k), k, self.source,
                                                    self.level, self.meta, self.offset)
        try:
            geom = sixs.geom_of(self.meta, self.pp)
            surf, rec = sixs.atcorr(toa, self.source, geom, sixs.atmo_of(self.pp),
                                    {"model": self.pp.get("aerosol")},
                                    self.pp.get("elev", 0.0),
                                    aod=self.pp.get("aod"),
                                    pct=self.pp.get("pct", 1.0),
                                    swir_dark=self._pp_swir_dark())
        except Exception as e:      # 6S 不可用/失败：回退到内置 RT
            self._sixs_rec = {"error": str(e), "fallback": "6S 调用失败，已回退内置方法"}
            for k in keys:
                out, crec = preprocess.apply(self.raw(k), k, self.source,
                                             self.level, self.meta,
                                             {**self.pp, "method": "rt"}, self.offset,
                                             self._pp_swir_dark(),
                                             self._swir_key or "swir1")
                crec["atcorr"] = {**(crec.get("atcorr") or {}),
                                  "fallback": "6S 调用失败，已回退简化辐射传输 RT"}
                self.pp_bands[k] = crec
                self._refl[k] = out
            return
        for k, arr in surf.items():
            brec = {**crecs[k], "mode": "atcorr", "applied": True,
                    "atcorr": rec["bands"][k]}
            adj = (self.adjust or {}).get(k)
            if adj:
                g, b = float(adj[0]), float(adj[1])
                arr = arr.astype(np.float32) * np.float32(g) + np.float32(b)
                arr[~np.isfinite(arr)] = np.nan
                brec["normalized"] = True
            self.pp_bands[k] = brec
            self._refl[k] = arr
            self._raw.pop(k, None)   # 内存释放：raw DN 波段不再需要
        self._sixs_rec = rec

    def _pp_swir_dark(self):
        """SWIR 参考 DOS 用的暗像元反射率（首次调用时按 SWIR 波段估算并缓存）

        注意：必须先把 DN 定标成反射率再取分位，否则拿 DN（数千量级）当反射率
        外推，结果永远被「不超过本波段暗目标」的上限截断，与普通 DOS 无异。
        """
        if self.pp.get("method") != "dos_swir" or not self._swir_key:
            return None
        if self._swir_ref is None:
            try:
                refl, _ = preprocess.calibrate(self.raw(self._swir_key),
                                               self._swir_key, self.source,
                                               self.level, self.meta, self.offset)
                self._swir_ref = preprocess.dark_level(
                    refl, self.pp.get("pct", 1.0))
            except Exception:
                self._swir_ref = None
        return self._swir_ref

    def st(self) -> np.ndarray:
        if "st" not in self._refl:
            self._refl["st"] = preprocess.thermal(self.raw("st"), self.level,
                                                  self.meta, self.source)
            self._raw.pop("st", None)    # 内存释放
        return self._refl["st"]

    # ---------- 热红外无有效像元诊断 ----------
    def _st_unmasked(self):
        """诊断专用：读取未应用云/边界掩膜的 ST 定标结果（不缓存、不改 st()）。

        与 st() 共用同一套读取/对齐/热红外定标路径，仅跳过 `arr[self.mask]=np.nan`。
        返回 None 表示波段缺失或读取失败。
        """
        path = self.paths.get("st")
        if not path:
            return None
        try:
            arr, tr = read_band_grid(path, self.bbox, max_px=self.max_px)
            if arr.shape != self.shape:
                arr = align_to_grid(arr, tr, self.profile["transform"],
                                    self.shape, resampling="bilinear")
            return preprocess.thermal(arr, self.level, self.meta, self.source)
        except Exception:
            return None

    def st_nodata_detail(self) -> dict:
        """ST 整幅无有效像元时的根因诊断（LST/TVDI/RSEI 共用）。

        旧代码统一抛「可能整幅被云掩膜剔除」，实为猜测：真因还可能是边界
        裁剪全剔除、产品级别误判或 DN 定标越界。这里用未掩膜的原始定标
        结果作对照，把三类根因分开并给出可自助排查的建议。
        """
        strat = self.opts.get("mask", "cloud")
        unmasked = self._st_unmasked()
        uvp = None
        if unmasked is not None and unmasked.size:
            uvp = round(float(np.isfinite(unmasked).mean() * 100), 2)
        maskpct = self.mask_pct
        detail = {"mask_strategy": strat, "unmasked_valid_pct": uvp,
                  "mask_pct": maskpct, "level": self.level,
                  "source": self.source}

        # A. 源数据/定标：即使不掩膜也无有效像元
        if uvp is None or uvp < 0.01:
            detail["cause"] = "source_or_calibration"
            if self.source == "sentinel":
                detail["message"] = (
                    "哨兵-2 无热红外波段，LST/TVDI 需 Landsat 8/9 C2 L2 的 ST_B10。"
                    "请切换数据源或上传含 ST_B10 的 Landsat 官方产品包。")
            else:
                detail["message"] = (
                    "热红外波段（ST_B10）定标后无有效像元：读取到的 DN 经定标后"
                    "全部落在 180–400K 物理范围之外，常见于产品级别识别错误"
                    "（L1 误判为 L2）或波段映射到了非热红外文件。")
            detail["suggestion"] = (
                "确认上传的是 Landsat C2 L2 官方产品包，并在预处理报告核对级别与波段映射。")
            return detail

        # B. 边界裁剪剔除全部
        if self.inside is not None and (not self.inside.any() or (self.total_px or 0) == 0):
            detail["cause"] = "clip_all"
            detail["message"] = (
                "边界裁剪范围内没有可用于地表温度计算的像元：边界与影像范围可能不重叠，"
                "或边界坐标系不是 WGS84 经纬度。")
            detail["suggestion"] = (
                "确认边界落在影像覆盖内且为经纬度坐标，或改用整景（不裁剪）计算。")
            return detail

        # C. 云掩膜剔除全部（未掩膜有值、掩膜后无值）
        detail["cause"] = "mask_all"
        if maskpct is not None and maskpct >= 99.5:
            detail["message"] = f"云掩膜剔除了本景 {maskpct}% 的像元，导致地表温度无有效像元。"
        else:
            detail["message"] = (
                f"应用掩膜后地表温度无有效像元，但未掩膜数据本身有效（有效像元 {uvp}%）。")
        detail["suggestion"] = (
            "可将云掩膜策略改为「关闭(none)」后重试（结果可能含云），"
            "或改用少云的 Landsat 场景；若有边界裁剪，请确认边界未整体落在云区。")
        return detail

    def st_nodata_error(self) -> RuntimeError:
        """构造带根因诊断与可操作建议的 RuntimeError。"""
        d = self.st_nodata_detail()
        parts = [d["message"]]
        bits = []
        if d.get("unmasked_valid_pct") is not None:
            bits.append(f"未掩膜有效像元 {d['unmasked_valid_pct']}%")
        bits.append(f"掩膜策略 {d['mask_strategy']}")
        if d.get("mask_pct") is not None:
            bits.append(f"掩膜剔除 {d['mask_pct']}%")
        parts.append("诊断：" + "，".join(bits) + "。")
        parts.append("建议：" + d["suggestion"])
        return RuntimeError(" ".join(parts))

    def p(self, index: str) -> dict:
        return registry.clean_params(index, self.params.get(index))

    def pp_summary(self) -> dict:
        """预处理摘要（写进结果 stats.json，供界面与历史记录展示）"""
        mode = self.pp.get("mode", "product")
        applied = mode != "product"
        bands = {}
        for k, rec in self.pp_bands.items():
            item = {"gain": rec.get("gain"), "bias": rec.get("bias"),
                    "method": rec.get("method"), "level": rec.get("level"),
                    "coef_source": rec.get("coef_source")}
            for key in ("radiance_mean", "toa_check", "rad_gain", "rad_bias"):
                if rec.get(key) is not None:
                    item[key] = rec[key]
            if rec.get("atcorr"):
                item["atcorr"] = rec["atcorr"]
            if rec.get("normalized"):
                item["normalized"] = True
            bands[k] = item
        mode_label = preprocess.MODES.get(mode, mode)
        if self.level == "L1" and mode == "product":
            # L1 产品只有 TOA 反射率：沿用产品值即「未做大气校正的 TOA」，
            # 原标签「沿用产品自带反射率」容易被误读为地表反射率。
            mode_label = "沿用 L1 表观反射率（TOA，未做大气校正）"
        return {"mode": mode, "level": self.level,
                "mode_label": mode_label,
                "auto": self.pp_auto,
                "selection_source": self.pp_source,
                "recommend": self.pp_recommend,
                "level_basis": self.pp_recommend.get("basis"),
                "applied": applied,
                "method": self.pp.get("method"),
                "method_label": preprocess.METHODS.get(self.pp.get("method"), ""),
                "pct": self.pp.get("pct"),
                "alpha": self.pp.get("alpha"),
                "vis": self.pp.get("vis"),
                "atmo": self.pp.get("atmo"),
                "atmo_label": preprocess.ATMO_MODELS.get(
                    self.pp.get("atmo"), {}).get("label"),
                "aerosol": self.pp.get("aerosol"),
                "aerosol_label": preprocess.AEROSOL_MODELS.get(
                    self.pp.get("aerosol"), {}).get("label"),
                "elev": self.pp.get("elev"),
                "aod": self.pp.get("aod"),
                "aod_mode": ("L2 不反演（仅诊断）"
                             if self.level == "L2" and self.pp.get("method") == "6s"
                             else ("手动指定" if self.pp.get("aod") is not None
                                   else "自动反演（暗像元）")),
                "wv": self.pp.get("wv") or None,
                "sixs": self._sixs_rec,
                "sun_elevation": (self.meta or {}).get("sun_elevation"),
                "meta_source": os.path.basename(self.meta.get("path") or "")
                or "内置系数",
                "bands": bands}

    @property
    def mask_pct(self) -> float | None:
        """云掩膜比例（裁剪时以边界内像元为分母）"""
        if self.cloud_mask is None:
            return None
        ref = self.cloud_mask if self.inside is None else self.cloud_mask[self.inside]
        if ref.size == 0:
            return None
        return round(float(ref.mean() * 100), 1)

    @property
    def total_px(self) -> int | None:
        """统计分母：边界内像元数（未裁剪时为 None，用影像总像元）"""
        return None if self.inside is None else int(self.inside.sum())


def check_scene(scene: dict, index: str, params: dict | None = None):
    if index not in RUNNERS:
        raise RuntimeError(f"不支持的指数: {index}")
    spec = registry.SPECS.get(index, {})
    missing = [k for k in spec.get("needs", []) if k not in (scene.get("bands") or {})]
    if missing and index == "RSEI":
        allow_3 = registry.clean_params("RSEI", params).get("allow_no_heat", True)
        missing = [m for m in missing if not (m == "st" and allow_3)]
    if missing:
        names = {"red": "红光", "nir": "近红外", "blue": "蓝", "green": "绿",
                 "swir1": "短波红外1", "swir2": "短波红外2", "st": "地表温度(ST_B10)"}
        raise RuntimeError(
            f"{index} 需要波段 " + "、".join(names.get(m, m) for m in missing) +
            "，当前场景缺失。哨兵-2 无热红外波段，LST/TVDI 请使用 Landsat C2 L2。")
    if index in THERMAL_REQUIRED and "st" not in (scene.get("bands") or {}):
        raise RuntimeError(f"{index} 需要地表温度波段（ST_B10），请使用 Landsat 8/9 C2 L2")


def _intersect_bbox(a, b):
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    if x1 >= x2 or y1 >= y2:
        raise RuntimeError("指定的空间范围与边界文件没有交集")
    return [x1, y1, x2, y2]


def _label(scene: dict) -> str:
    """提示文案用的场景名：优先产品名，回退内部场景号"""
    return str(scene.get("name") or scene.get("scene_id") or "")


def _prepare(scene: dict, bbox=None, gopts=None, params=None,
             clip: dict | None = None, adjust: dict | None = None,
             full_scene: bool = False) -> SceneCtx:
    bands = scene.get("bands") or {}
    if not bands:
        raise RuntimeError(
            f"场景 {_label(scene)[:44]} 未注册波段，请重新下载或上传")
    missing = [k for k, p in bands.items() if not os.path.exists(p)]
    if missing:
        raise RuntimeError(
            f"场景 {_label(scene)[:44]} 的波段文件已丢失（{', '.join(missing)}），"
            "请在「指数处理」页删除该场景后重新下载")
    ref = bands.get("red") or next(iter(bands.values()))
    bbox_eff = bbox
    if clip:
        cb = clip.get("bbox")
        if not cb:
            try:
                cb = bbox_of(clip["geojson"])
            except Exception as e:
                raise RuntimeError(f"边界解析失败：{e}")
            clip["bbox"] = cb
        bbox_eff = _intersect_bbox(list(bbox), cb) if bbox else list(cb)
    try:
        profile = read_profile(ref, bbox_eff, max_px=_max_px(gopts or {}))
    except RuntimeError:
        if clip:
            raise RuntimeError(
                f"边界与影像范围没有交集（{_label(scene)[:32]} 可能不覆盖该边界），"
                "请确认场景范围或改用其他景")
        raise
    return SceneCtx(scene, profile, bbox_eff, gopts or {}, params or {}, clip,
                    adjust, full_scene=full_scene)


def _quality(info: dict) -> dict:
    """结果可信度预警：云掩膜过多、有效像元偏少、数值几乎无起伏"""
    warns = []
    s = info.get("stats") or {}
    pct = info.get("cloud_mask_pct")
    vp = s.get("valid_pct")
    if pct is not None and pct >= 50:
        warns.append(f"云/无效像元被掩膜 {pct}%，结果仅代表少部分区域")
    elif pct is not None and pct >= 30:
        warns.append(f"云掩膜剔除 {pct}%，注意空间代表性")
    if vp is not None and vp < 40:
        warns.append(f"有效像元仅 {vp}%，建议改用更宽松的掩膜策略或扩大范围")
    std = s.get("std")
    if std is not None and s.get("mean") is not None and std < 1e-4:
        warns.append("数值几乎无变化（标准差极小），可能是均匀地表或掩膜过度")
    return {"level": "warn" if warns else "ok", "warnings": warns}


def _annotate(info: dict, ctx: SceneCtx) -> dict:
    """把掩膜比例、裁剪边界、参数、质量预警等上下文信息写回结果与 stats.json"""
    pct = ctx.mask_pct
    if pct is not None:
        info["cloud_mask_pct"] = pct
    info["mask_strategy"] = ctx.opts.get("mask", "cloud")
    info["preprocess"] = ctx.pp_summary()
    if ctx.max_px:
        info["max_px"] = ctx.max_px
        # 降采样触发时明确标注估算口径，避免面积/统计被误读为原分辨率
        q = info.setdefault("quality", {"level": "ok", "warnings": []})
        msg = ("本次按最大像元数降采样计算（max_px=%s），面积与统计为重采样估算值"
               % ctx.max_px)
        if msg not in q["warnings"]:
            q["warnings"].append(msg)
            q["level"] = "warn"
    if ctx.clip and ctx.inside is not None:
        px = info.get("pixel_area_km2") or 0
        info["clip"] = {
            "aoi_id": ctx.clip.get("aoi_id") or "",
            "name": ctx.clip.get("name") or "边界文件",
            "area_km2": ctx.clip.get("area_km2"),
            "bbox": ctx.clip.get("bbox"),
            "pixels": ctx.total_px,
            "raster_area_km2": round(float(ctx.total_px or 0) * px, 3) if px else None,
            "all_touched": bool(ctx.clip.get("all_touched", False)),
        }
    info["quality"] = _quality(info)
    # 整景重试：把计算模式与兜底标记写进结果，供前端结果卡片显示。
    if info.get("full_scene_retry") or getattr(ctx, "full_scene", False):
        info["full_scene_retry"] = True
        q = info["quality"]
        tag = ("整景重试：整景计算后按边界裁剪输出，以保留完整统计样本"
               + ("；边界内按原云掩膜无有效像元，已自动关闭云掩膜兜底（结果可能含云，请结合目视判读）"
                  if info.get("fallback_no_mask") else ""))
        if tag not in q["warnings"]:
            q["warnings"].append(tag)
        q["level"] = "warn"
    for msg in getattr(ctx, "cloud_errors", []):
        if msg not in info["quality"]["warnings"]:
            info["quality"]["warnings"].append(msg)
        info["quality"]["level"] = "warn"
    for rec in ctx.pp_bands.values():
        msg = (rec.get("atcorr") or {}).get("warning")
        if msg and msg not in info["quality"]["warnings"]:
            info["quality"]["warnings"].append(msg)
            info["quality"]["level"] = "warn"
    if info.get("mask_strategy") == "none":
        # 关闭云掩膜时解释剩余空值来源，避免误认为掩膜未生效或计算出错
        fill = max((float(b.get("nodata_pct") or 0) for b in ctx.pp_bands.values()),
                   default=0.0)
        sat = max((float(b.get("range_clip_pct") or 0) for b in ctx.pp_bands.values()),
                  default=0.0)
        vp = (info.get("stats") or {}).get("valid_pct")
        invalid = (100.0 - float(vp)) if vp is not None else 0.0
        if invalid > 0.01:
            why = []
            if fill > 0:
                why.append(f"产品填充像元（DN≤0）约 {fill:.2f}%")
            if sat > 0:
                why.append(f"饱和/超界无效像元约 {sat:.2f}%")
            warns = info["quality"]["warnings"]
            warns.append(
                "云掩膜已关闭：剩余 {:.2f}% 空值来自无效像元（{}），非计算错误"
                .format(invalid, "；".join(why) or "非有限值"))
    sp = os.path.join(os.path.dirname(info["tif"]), "stats.json")
    try:
        with open(sp, "r", encoding="utf-8") as f:
            saved = json.load(f)
        for k in ("cloud_mask_pct", "mask_strategy", "params", "quality",
                  "max_px", "clip", "preprocess",
                  "full_scene_retry", "fallback_no_mask", "retry_note"):
            if k in info:
                saved[k] = info[k]
        with open(sp, "w", encoding="utf-8") as f:
            json.dump(saved, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return info


def compute_array(scene_id: str, index: str, bbox=None,
                  params: dict | None = None, gopts: dict | None = None,
                  adjust: dict | None = None, clip: dict | None = None):
    """计算指数栅格（不落盘），返回 (array, profile)

    adjust: {波段: (gain, bias)}，给定时对反射率做相对辐射归一化后再算指数
    clip:   边界裁剪上下文（{"geojson", "bbox", ...}），给定时边界外像元置 NoData
    """
    scene = get_scene(scene_id)
    if not scene:
        raise RuntimeError(f"场景 {scene_id} 不存在，请先下载或上传")
    index = index.upper()
    check_scene(scene, index, params)
    gopts = registry.clean_global(gopts)
    ctx = _prepare(scene, bbox, gopts, params, clip, adjust)
    info = RUNNERS[index](ctx, save=False)
    # 附带统计口径信息：total_px=边界内像元数（裁剪时 stats 分母），
    # cloud_pct=云掩膜比例（时序/差值质量门槛用）。下划线前缀为内部约定。
    prof = dict(ctx.profile)
    prof["_total_px"] = ctx.total_px
    prof["_cloud_pct"] = ctx.mask_pct
    prof["_downsampled"] = bool(ctx.max_px and ctx.total_px is None)
    return info.pop("arr"), prof


# ---------------- 预处理预览（辐射定标 / 大气校正的效果核对） ----------------
PREVIEW_MAX_PX = 4_000_000      # 预览最多读取的像元数（全幅降采样，几秒内出图）
PREVIEW_SIDE = 1024


def _stretch(a: np.ndarray, lo_pct: float = 2.0, hi_pct: float = 98.0,
             gamma: float = 0.85) -> np.ndarray:
    """反射率拉伸到 0–255（2%–98% 分位，gamma 提亮暗部）"""
    v = np.isfinite(a)
    if not v.any():
        return np.zeros(a.shape, np.uint8)
    lo, hi = np.percentile(a[v], [lo_pct, hi_pct])
    if hi - lo < 1e-6:
        hi = lo + 1e-6
    t = np.clip((a - lo) / (hi - lo), 0, 1) ** gamma
    t[~v] = 0
    return (t * 255).astype(np.uint8)


def _true_color(refl: dict) -> np.ndarray | None:
    """真彩色合成（R=红 G=绿 B=蓝），缺波段时自动退化"""
    r = refl.get("red")
    if r is None:
        return None
    g = refl.get("green") if refl.get("green") is not None else r
    b = refl.get("blue") if refl.get("blue") is not None else g
    return np.dstack([_stretch(r), _stretch(g), _stretch(b)])


def _compare_png(before: dict, after: dict, path: str) -> bool:
    """左：定标后（未做大气校正）　右：预处理结果　→ 一张对比图"""
    rb, ra = _true_color(before), _true_color(after)
    if rb is None and ra is None:
        return False
    rb = rb if rb is not None else ra
    ra = ra if ra is not None else rb
    rb = downsample_rgb(rb, PREVIEW_SIDE)
    ra = downsample_rgb(ra, PREVIEW_SIDE)
    h = min(rb.shape[0], ra.shape[0])
    w = min(rb.shape[1], ra.shape[1])
    sep = np.full((h, 4, 3), 235, np.uint8)
    save_png(np.hstack([rb[:h, :w], sep, ra[:h, :w]]), path)
    return True


def _spectra(before: dict, after: dict, source: str, pct: float = 2.0) -> dict | None:
    """取样三个端元（植被/水体/亮地表）的波谱，供前端画「光谱曲线校验」图

    对齐 ENVI / Sen2Cor 的结果检查方式：校正后植被曲线应在蓝光最低、
    红光吸收、近红外抬升；水体近红外应接近 0。
    """
    red, nir = before.get("red"), before.get("nir")
    if red is None or nir is None:
        return None
    with np.errstate(divide="ignore", invalid="ignore"):
        ndvi = (nir - red) / (nir + red)
    ok = np.isfinite(ndvi)
    if ok.sum() < 100:
        return None
    v = ndvi[ok]
    hi = float(np.percentile(v, 98))
    lo = float(np.percentile(v, 2))
    masks = {}
    m = np.zeros_like(ok)
    m[ok] = v >= hi
    masks["vegetation"] = m
    m2 = np.zeros_like(ok)
    m2[ok] = v <= lo
    masks["water"] = m2
    bright_th = float(np.percentile(nir[np.isfinite(nir)], 99)) if np.isfinite(nir).any() else None
    if bright_th is not None:
        m3 = np.zeros_like(ok)
        m3[ok] = np.isfinite(nir)[ok] & (nir[ok] >= bright_th)
        masks["bright"] = m3

    lams = preprocess.LAMBDA.get(source, preprocess.LAMBDA["landsat"])
    keys = [k for k in sorted(before, key=lambda k: lams.get(k, 9))]
    out = {"wavelengths": [lams.get(k) for k in keys], "bands": keys}

    def mean_of(arr, mask):
        if arr is None:
            return None
        sel = arr[mask]
        sel = sel[np.isfinite(sel)]
        return round(float(sel.mean()), 4) if sel.size else None

    for name, mask in masks.items():
        out[name] = {
            "before": [mean_of(before.get(k), mask) for k in keys],
            "after": [mean_of(after.get(k), mask) for k in keys],
        }
    return out


def preprocess_preview(scene_id: str, bbox=None, gopts: dict | None = None,
                       update=None) -> dict:
    """跑一遍预处理并给出报告 + 前后对比图（不改动已有结果）"""
    update = update or (lambda p, m="": None)
    scene = get_scene(scene_id)
    if not scene:
        raise RuntimeError(f"场景 {scene_id} 不存在，请先下载或上传")
    gopts = registry.clean_global(gopts)
    try:
        cur = int(float(gopts.get("max_px") or 0))
    except (TypeError, ValueError):
        cur = 0
    gopts["max_px"] = str(min(cur, PREVIEW_MAX_PX) if cur else PREVIEW_MAX_PX)

    update(0.05, "读取波段…")
    ctx = _prepare(scene, bbox, gopts)
    if not any(k in ctx.paths for k in preprocess.REFLECTIVE):
        raise RuntimeError("该场景没有可用于预处理的反射率波段")

    update(0.25, "辐射定标…")
    before, after, recs = {}, {}, {}
    band_keys = [k for k in preprocess.REFLECTIVE if k in ctx.paths]
    for key in band_keys:
        before[key], _ = preprocess.calibrate(ctx.raw(key), key, ctx.source, ctx.level,
                                              ctx.meta, ctx.offset)
    sixs_diag = None
    if ctx.pp.get("method") == "6s" and ctx.level == "L1":
        update(0.35, "6S 查表与气溶胶反演…")
        ctx._sixs_done = False
        ctx._apply_6s()
        after = {k: ctx._refl[k] for k in band_keys if k in ctx._refl}
        recs = ctx.pp_bands
        if not after:                      # 6S 失败时走回退路径
            for key in band_keys:
                after[key], recs[key] = preprocess.apply(
                    ctx.raw(key), key, ctx.source, ctx.level, ctx.meta,
                    {**ctx.pp, "method": "rt"}, ctx.offset,
                    ctx._pp_swir_dark(), ctx._swir_key or "swir1")
    else:
        for key in band_keys:
            after[key], recs[key] = preprocess.apply(ctx.raw(key), key, ctx.source,
                                                     ctx.level, ctx.meta, ctx.pp,
                                                     ctx.offset,
                                                     ctx._pp_swir_dark(),
                                                     ctx._swir_key or "swir1")
        if ctx.pp.get("method") == "6s" and ctx.pp.get("mode") != "product":
            # L2 产品不做反演，只给出 6S 的大气影响量级诊断
            # （product 模式不改数值，也没必要花时间建 6S 查表）
            try:
                sixs_diag = sixs.diagnose(ctx.source, band_keys,
                                          sixs.geom_of(ctx.meta, ctx.pp),
                                          sixs.atmo_of(ctx.pp),
                                          {"model": ctx.pp.get("aerosol")},
                                          ctx.pp.get("elev", 0.0), 0.15)
            except Exception as e:
                sixs_diag = {"error": str(e)}
    ctx.pp_bands = recs
    update(0.7, "统计与出图…")

    bands = []
    for key in before:
        b = stats(before[key])
        a = stats(after[key])
        rec = recs.get(key) or {}
        arec = rec.get("atcorr") or {}
        rt = arec.get("rt") or {}
        bands.append({
            "band": key,
            "wavelength": (preprocess.LAMBDA.get(ctx.source, {}) or {}).get(key),
            "before": {k: b.get(k) for k in ("min", "mean", "max", "p50")},
            "after": {k: a.get(k) for k in ("min", "mean", "max", "p50")},
            "delta_mean": (round(float(a.get("mean") or 0) - float(b.get("mean") or 0), 4)
                           if a.get("mean") is not None and b.get("mean") is not None
                           else None),
            "gain": rec.get("gain"), "bias": rec.get("bias"),
            "coef_source": rec.get("coef_source"),
            "method": rec.get("method"),
            "atcorr_method": arec.get("method"),
            "radiance_mean": rec.get("radiance_mean"),
            "rad_gain": rec.get("rad_gain"), "rad_bias": rec.get("rad_bias"),
            "toa_check": rec.get("toa_check"),
            "subtract": arec.get("subtract"),
            "neg_pct": arec.get("neg_pct"),
            "capped": arec.get("capped"),
            "estimate": arec.get("estimate"),
            "path": rt.get("path"), "t_down": rt.get("t_down"), "t_up": rt.get("t_up"),
            "tau": rt.get("tau"),
            "aod": arec.get("aod"),
            "xa": arec.get("xa"), "xb": arec.get("xb"), "xc": arec.get("xc"),
            "spherical_albedo": rt.get("spherical_albedo"),
            "toa_dark": arec.get("toa_dark"),
            "dark_surface": arec.get("dark_surface"),
        })

    summary = ctx.pp_summary()
    desc = preprocess.describe(scene, ctx.meta)
    spectra = _spectra(before, after, ctx.source)
    out_dir = os.path.join(results_base(scene), "PREPROCESS")
    os.makedirs(out_dir, exist_ok=True)
    png = os.path.join(out_dir, "preprocess.png")
    try:
        if not _compare_png(before, after, png):
            png = None
    except Exception:
        png = None

    # 结果体检：负值比例（过校正指标）+ 植被光谱形态（欠校正指标）
    neg_max = max([b["neg_pct"] for b in bands if b.get("neg_pct") is not None],
                  default=0.0)
    keys = (spectra or {}).get("bands") or []
    v_after = ((spectra or {}).get("vegetation") or {}).get("after") or []
    v_before = ((spectra or {}).get("vegetation") or {}).get("before") or []

    def _band(vals, name):
        try:
            return vals[keys.index(name)]
        except (ValueError, IndexError):
            return None

    blue_a, green_a = _band(v_after, "blue"), _band(v_after, "green")
    blue_b, green_b = _band(v_before, "blue"), _band(v_before, "green")
    diag = {"neg_pct_max": round(float(neg_max), 2),
            "vegetation_blue": blue_a, "vegetation_green": green_a,
            "vegetation_blue_before": blue_b, "vegetation_green_before": green_b}
    # 植被光谱形态是「欠校正」的判据：健康植被应低蓝高绿，校正后蓝/绿比应下降。
    # 只给 after 无法判断方向，故同时给出前后比值及其相对变化。
    if None not in (blue_a, green_a, blue_b, green_b):
        try:
            r_after = float(blue_a) / max(float(green_a), 1e-9)
            r_before = float(blue_b) / max(float(green_b), 1e-9)
            diag["vegetation_blue_green_ratio"] = {
                "before": round(r_before, 4), "after": round(r_after, 4),
                "change_pct": round((r_after - r_before) / max(r_before, 1e-9) * 100, 1)}
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    if blue_a is not None and green_a is not None:
        diag["blue_over_green"] = bool(blue_a > green_a)

    warnings = []
    sixs_rec = summary.get("sixs") or {}
    if not summary.get("applied"):
        warnings.append("当前为「沿用产品自带反射率」：左右两图一致，"
                        "如需重新定标/校正请选择「辐射定标」或「+大气校正」")
    if summary.get("mode") == "calib" and summary.get("level") == "L2":
        warnings.append("L2 产品已含辐射定标与大气校正，"
                        "「仅辐射定标」的数值与产品反射率相同")
    if summary.get("mode") == "atcorr" and summary.get("level") == "L2":
        warnings.append("L2 产品已含官方大气校正，此处属残余校正："
                        "会整体压暗各波段（暗地表也被压低）；两期对比时请对全部景"
                        "使用相同参数，避免制造假变化")
    if summary.get("method") == "6s":
        if not sixs.available():
            warnings.append("未找到 6S 可执行文件（tools/sixs/bin/sixs.exe）："
                            "本次已回退简化方法，补齐 sixs.exe 与依赖 DLL 即可启用专业校正")
        elif summary.get("level") == "L2" and summary.get("mode") != "product":
            acted = ("数值仍用暗像元残余校正"
                     if summary.get("mode") == "atcorr"
                     else "数值仍是产品自带反射率")
            warnings.append("6S 反演需要 TOA 反射率，该景是 L2 地表反射率，"
                            f"{acted}；「6S 大气诊断」只用于说明该景大气影响量级，"
                            "想要 6S 全流程请下载 L1（L1TP / L1C）产品")
        elif sixs_rec.get("error"):
            warnings.append(f"6S 调用失败并已回退：{sixs_rec['error']}")
        else:
            aod = sixs_rec.get("aod")
            rec = sixs_rec.get("aod_rec") or {}
            if aod is not None and rec.get("fixed"):
                warnings.append(f"6S 使用手动指定的 AOD₅₅₀={aod:.3f}："
                                "校正精度取决于该值，可从 AERONET / MODIS 气溶胶产品获取")
            elif rec.get("ok") is False:
                # 反演失败时 aod 是默认/兜底值，不能报成「自反演」结果
                warnings.append(rec.get("note") or
                                f"6S 气溶胶反演未收敛，已采用兜底 AOD₅₅₀={aod:.3f}")
            elif aod is not None:
                tip = f"6S 自反演 550 nm 气溶胶光学厚度 AOD={aod:.3f}"
                if rec.get("spread") and rec["spread"] > 0.15:
                    tip += (f"（各波段反演值离散 {rec['spread']:.2f}，"
                            "暗像元假设可能不成立，建议手动指定 AOD）")
                warnings.append(tip)
            elif rec.get("note"):
                warnings.append(str(rec["note"]))
    if summary.get("level") == "L1" and summary.get("method") != "6s":
        warnings.append("L1 产品只有 TOA 反射率：建议选「6S 辐射传输」"
                        "反演地表反射率后再算指数，精度优于简化 RT / DOS")
    if summary.get("method") == "rt" and summary.get("level") == "L2":
        warnings.append("辐射传输（RT）只能用于 TOA 反射率；该景是 L2 地表反射率，"
                        "已自动回退为暗像元残余校正")
    if summary.get("method") == "dos_swir":
        capped = [b for b in bands if b.get("capped")]
        if capped and len(capped) == len([b for b in bands if b.get("subtract") is not None]):
            warnings.append("该景缺少足够暗的 SWIR 目标（暗像元偏亮），"
                            "SWIR 外推值被上限截住并回退为逐波段 DOS，两种方法结果相同")
    if neg_max > 10:
        warnings.append(f"负反射率像元占 {neg_max:.1f}%（>10%），属明显过校正："
                        "可增大 AOD / 能见度、减小暗像元分位，或降低地面高程后重试")
    elif neg_max > 3:
        warnings.append(f"负反射率像元占 {neg_max:.1f}%，轻度过校正；"
                        "如需更平滑可微调 AOD / 能见度 / 暗像元分位")
    if diag.get("blue_over_green"):
        warnings.append("植被端元蓝光仍高于绿光（大气散射未扣净）："
                        "可增大 AOD（气溶胶更多）或改用 6S / SWIR 参考 DOS")

    report = {
        "scene_id": scene_id,
        "name": scene.get("name") or scene_id,
        "date": scene.get("date") or "",
        "source": ctx.source,
        "level": summary.get("level"),
        "product": desc.get("product"),
        "meta_source": summary.get("meta_source"),
        "sun_elevation": desc.get("sun_elevation"),
        "scene_lat": desc.get("scene_lat"),
        "mode": summary.get("mode"),
        "mode_label": summary.get("mode_label"),
        "pp_auto": summary.get("auto"),
        "selection_source": summary.get("selection_source"),
        "level_basis": summary.get("level_basis"),
        "selection_note": (
            "自动匹配：" + str((summary.get("recommend") or {}).get("reason") or "")
            if summary.get("auto") else "手动选择：按界面设置执行。"),
        "applied": summary.get("applied"),
        "method": summary.get("method"),
        "method_label": summary.get("method_label"),
        "method_used": next((b.get("atcorr_method") for b in bands
                             if b.get("atcorr_method")), None),
        "pct": summary.get("pct"),
        "alpha": summary.get("alpha"),
        "vis": summary.get("vis"),
        "atmo": summary.get("atmo"),
        "atmo_label": summary.get("atmo_label"),
        "aerosol": summary.get("aerosol"),
        "aerosol_label": summary.get("aerosol_label"),
        "elev": summary.get("elev"),
        "aod": summary.get("aod"),
        "aod_mode": summary.get("aod_mode"),
        "wv": summary.get("wv"),
        "sixs": summary.get("sixs"),
        "sixs_diagnostic": sixs_diag,
        "sixs_engine": sixs.describe(),
        "recommend": {"atmo": desc.get("recommend_atmo"),
                      "vis": desc.get("recommend_vis")},
        "rt": next((b for b in (recs.values()) if (b.get("atcorr") or {}).get("rt")),
                   {}).get("atcorr", {}).get("rt"),
        "spectra": spectra,
        "diagnostics": diag,
        "note": desc.get("note"),
        "bands": bands,
        "warnings": warnings,
        "preview": (f"/api/preprocess/image/{quote(str(scene_id), safe='')}"
                    if png else None),
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "max_px": ctx.max_px,
    }
    try:
        with open(os.path.join(out_dir, "preprocess.json"), "w",
                  encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    update(1.0, "预处理完成")
    return report


def preprocess_report(scene_id: str) -> dict | None:
    """读取上次保存的预处理报告（没有则返回 None）"""
    scene = get_scene(scene_id)
    if not scene:
        return None
    path = os.path.join(results_base(scene), "PREPROCESS", "preprocess.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def preprocess_image_path(scene_id: str) -> str | None:
    scene = get_scene(scene_id)
    if not scene:
        return None
    path = os.path.join(results_base(scene), "PREPROCESS", "preprocess.png")
    return path if os.path.exists(path) else None


def _resize_to(arr, shape):
    """纯数组下标的最近邻拉伸：仅用于无地理参考的合成数据兜底。

    真实影像请走 ``_align_pair``（按 transform/crs 对齐，避免错位）。
    """
    th, tw = shape
    if arr.shape == (th, tw):
        return arr
    ih = (np.arange(th) * arr.shape[0] / th).astype(int).clip(0, arr.shape[0] - 1)
    iw = (np.arange(tw) * arr.shape[1] / tw).astype(int).clip(0, arr.shape[1] - 1)
    return arr[np.ix_(ih, iw)]


def _profile_bounds(profile: dict) -> tuple:
    return array_bounds(int(profile["height"]), int(profile["width"]),
                        profile["transform"])


def _align_pair(arr_a, profile_a, arr_b, profile_b) -> tuple:
    """把 B 期栅格按地理坐标对齐到 A 期网格，返回 (a_crop, b_on_a, profile_a')

    物理依据：差值必须在同一地理像元上进行。按数组下标拉伸会把不同地理位置
    的像元相减，在两景 bbox / 分辨率 / CRS 不同时产生系统性假变化。
    处理顺序：先取两景 bbox 交集，再裁 A 到交集，最后把 B 双线性重采样到
    A 的交集网格（连续指数用双线性，避免最近邻造成的块状错位）。
    """
    ba, bb = _profile_bounds(profile_a), _profile_bounds(profile_b)
    crs_a, crs_b = profile_a.get("crs"), profile_b.get("crs")
    if crs_a is not None and crs_b is not None and crs_a != crs_b:
        bb = transform_bounds(crs_b, crs_a, *bb)
    x1, y1 = max(ba[0], bb[0]), max(ba[1], bb[1])
    x2, y2 = min(ba[2], bb[2]), min(ba[3], bb[3])
    if x1 >= x2 or y1 >= y2:
        raise RuntimeError("两景空间范围没有交集，无法计算差值")

    h0, w0 = int(profile_a["height"]), int(profile_a["width"])
    win = from_bounds(x1, y1, x2, y2, transform=profile_a["transform"])
    win = win.round_offsets().round_lengths().intersection(
        Window(0, 0, w0, h0))
    r0, c0 = int(win.row_off), int(win.col_off)
    h, w = int(win.height), int(win.width)
    if h < 1 or w < 1:
        raise RuntimeError("两景交集不足一个像元，无法计算差值")
    a_crop = np.asarray(arr_a)[r0:r0 + h, c0:c0 + w]
    tr_a = profile_a["transform"] * Affine.translation(c0, r0)
    prof = {**profile_a, "height": h, "width": w, "transform": tr_a}

    dst = np.full((h, w), np.nan, np.float32)
    b_src = np.asarray(arr_b)
    same = (b_src.shape == (h, w)
            and np.allclose(tuple(profile_b["transform"])[:6],
                            tuple(tr_a)[:6], atol=1e-9)
            and crs_a == crs_b)
    if same:
        dst = b_src.astype(np.float32, copy=False)
    elif crs_a is not None and crs_b is not None:
        reproject(source=b_src, destination=dst,
                  src_transform=profile_b["transform"], src_crs=crs_b,
                  dst_transform=tr_a, dst_crs=crs_a,
                  resampling=Resampling.bilinear,
                  src_nodata=np.nan, dst_nodata=np.nan,
                  init_dest_nodata=True)
    else:
        # 无地理参考时的兜底：按仿射变换双线性对齐（仍优于纯下标拉伸）
        dst = align_to_grid(b_src, profile_b["transform"], tr_a, (h, w),
                            fill=np.nan, resampling="bilinear")
    return a_crop, dst, prof


def diff_pair(scene_a: dict, scene_b: dict, index: str, bbox=None,
              params: dict | None = None, gopts: dict | None = None,
              norm: str = "none", clip: dict | None = None) -> tuple:
    """两期差值（B − A），可选相对辐射归一化与边界裁剪

    返回 (diff, profile_a, 归一化信息)：差值栅格采用 A 期（裁剪到两景交集后）
    的 transform/crs，保证返回数组与 profile 严格对应。
    """
    index = index.upper()
    norm = (norm or "none").lower()
    gopts = registry.clean_global(gopts)
    info = {"mode": "none", "applied": False, "note": ""}

    adjust = None
    if norm in ("pif", "hist"):
        if index in THERMAL_REQUIRED or index == "LST":
            info = {"mode": norm, "applied": False,
                    "note": "LST 只用热红外波段，反射率归一化对它无影响，已按原值相减"}
        else:
            info = normalize.fit_pair(scene_a, scene_b, bbox, norm)
            adjust = normalize.factors(info)

    arr_a, profile_a = compute_array(scene_a["scene_id"], index, bbox, params,
                                     gopts, clip=clip)
    arr_b, profile_b = compute_array(scene_b["scene_id"], index, bbox, params,
                                     gopts, adjust, clip=clip)
    if not (profile_a.get("transform") and profile_b.get("transform")):
        # 合成/无地理参考数据：保留旧的下标拉伸行为
        a_crop, b_on_a, profile = arr_a, _resize_to(arr_b, arr_a.shape), profile_a
    else:
        a_crop, b_on_a, profile = _align_pair(arr_a, profile_a, arr_b, profile_b)
    return (b_on_a - a_crop).astype("float32"), profile, info


def _clean_index_dir(scene: dict, name: str):
    """清理失败留下的半成品指数目录，避免重跑前被误当作有效结果"""
    d = os.path.join(results_base(scene), name)
    try:
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass


def _no_valid_in_clip(info: dict | None) -> bool:
    """整景模式下 emit 已按边界裁剪：stats.valid_pct<=0 即边界内无有效像元"""
    if not info:
        return True
    vp = (info.get("stats") or {}).get("valid_pct")
    return vp is None or float(vp) <= 0


def _full_scene_attempt(scene: dict, name: str, bbox, gopts, params,
                        clip: dict | None, mask_override: str | None = None):
    """按整景模式跑一个指数，返回 (info, err, ctx)。

    mask_override 用于兜底时强制关闭云掩膜（mask=none）。
    """
    go = dict(gopts or {})
    if mask_override is not None:
        go["mask"] = mask_override
    ctx = _prepare(scene, bbox, go, params, clip, full_scene=True)
    try:
        info = RUNNERS[name](ctx, save=True)
        return info, None, ctx
    except Exception as e:
        return None, e, ctx


def _full_scene_failure(name: str, ctx, err, last_err, base_mask: str) -> RuntimeError:
    """兜底后仍无有效像元：给出带诊断与建议的明确异常（先兜底再提示）"""
    if ctx is not None and getattr(ctx, "st_nodata_detail", None):
        try:
            d = ctx.st_nodata_detail()
            parts = [f"{name} 整景重试失败：整景计算并关闭云掩膜兜底后，"
                     "边界范围内仍无有效像元。"]
            if d.get("message"):
                parts.append("诊断：" + d["message"])
            if d.get("suggestion"):
                parts.append("建议：" + d["suggestion"])
            return RuntimeError(" ".join(parts))
        except Exception:
            pass
    detail = str(last_err or err or "未知原因")
    return RuntimeError(
        f"{name} 整景重试失败：整景计算并关闭云掩膜兜底后边界范围内仍无有效像元。"
        f"原始原因：{detail}。请确认边界落在影像覆盖内、坐标系为 WGS84 经纬度，"
        "且边界范围内存在非云的有效地表。")


def _run_one_full_scene(scene: dict, indices: list, bbox, gopts, params,
                        update, p0: float, p1: float,
                        clip: dict | None = None) -> list:
    """整景重试模式：整景计算→输出按边界裁剪；边界内无有效像元时自动
    关闭云掩膜兜底重试，兜底后仍无则抛出带诊断的异常（先兜底再提示）。"""
    out = []
    total = max(len(indices), 1)
    base_mask = (gopts or {}).get("mask", "cloud")
    for j, name in enumerate(indices):
        update(p0 + (p1 - p0) * j / total,
               f"{_label(scene)[:32]} · 整景计算 {name} …")
        info, err, ctx = _full_scene_attempt(scene, name, bbox, gopts, params, clip)
        last_err = err
        if err is not None or _no_valid_in_clip(info):
            # 先兜底：关闭云掩膜重试（原本已是 none 则无意义，跳过）
            if base_mask != "none":
                _clean_index_dir(scene, name)
                fb_info, fb_err, fb_ctx = _full_scene_attempt(
                    scene, name, bbox, gopts, params, clip, mask_override="none")
                if fb_err is None and not _no_valid_in_clip(fb_info):
                    info, err, ctx = fb_info, None, fb_ctx
                    info["fallback_no_mask"] = True
                    info["retry_note"] = (
                        "首次整景计算后边界范围内无有效像元（可能被云掩膜剔除），"
                        "已自动关闭云掩膜重试；结果可能含云，请结合质量提示与目视判读。")
                else:
                    last_err = err or fb_err
                    info, ctx = fb_info or info, fb_ctx or ctx
        if err is not None or _no_valid_in_clip(info):
            _clean_index_dir(scene, name)
            raise _full_scene_failure(name, ctx, err, last_err, base_mask)
        info["params"] = registry.clean_params(name, (params or {}).get(name))
        info["full_scene_retry"] = True
        out.append(_annotate(info, ctx))
    update(p1, "完成")
    return out


def _run_one(scene: dict, indices: list, bbox, gopts, params, update,
             p0: float, p1: float, clip: dict | None = None) -> list:
    out = []
    total = max(len(indices), 1)
    ctx = None
    for j, name in enumerate(indices):
        update(p0 + (p1 - p0) * j / total, f"{_label(scene)[:32]} · 计算 {name} …")
        if ctx is None:
            ctx = _prepare(scene, bbox, gopts, params, clip)
        try:
            info = RUNNERS[name](ctx, save=True)
        except Exception:
            # 落盘中途失败会留下缺 stats.json/符号化文件的半成品目录，
            # 重跑前会被误当作有效结果；清掉整个指数目录再抛出
            results_base_ = results_base(scene)
            d = os.path.join(results_base_, name)
            try:
                if os.path.isdir(d):
                    shutil.rmtree(d, ignore_errors=True)
            except Exception:
                pass
            raise
        info["params"] = registry.clean_params(name, (params or {}).get(name))
        out.append(_annotate(info, ctx))
    update(p1, "完成")
    return out


def run_indices(scene_ids, indices: list, bbox=None, gopts: dict | None = None,
                params: dict | None = None, clip: dict | None = None,
                full_scene_retry: bool = False, update=None) -> list:
    """批量计算：scene_ids 可为单个字符串或列表，返回全部结果（含失败项）

    clip: {"geojson": {...}, "bbox": [...], "name": "...", "aoi_id": "..."}
          给定时按边界多边形精确裁剪（边界外置 NoData）
    full_scene_retry: 整景重试模式——计算期只应用云掩膜（跳过边界掩膜），整景
          算完再按边界裁剪输出；边界内无有效像元时自动关云掩膜兜底再提示。

    注意：任务线程按 fn(*args, update) 调用，update 必须保持在最后一位。
    """
    update = update or (lambda p, m="": None)
    if isinstance(scene_ids, str):
        scene_ids = [scene_ids]
    ids = [s for s in scene_ids if s]
    if not ids:
        raise RuntimeError("未指定场景")
    indices = [i.upper() for i in indices]
    if not indices:
        raise RuntimeError("未指定指数")

    gopts = registry.clean_global(gopts)
    plan = []          # [(scene, [可用指数])]
    errors = []
    for sid in ids:
        scene = get_scene(sid)
        if not scene:
            errors.append({"scene_id": sid, "error": "场景不存在或已被删除"})
            continue
        usable = []
        for name in indices:
            try:
                check_scene(scene, name, (params or {}).get(name))
                usable.append(name)
            except RuntimeError as e:
                errors.append({"scene_id": sid, "index": name, "error": str(e)})
        if usable:
            plan.append((scene, usable))

    if not plan:
        detail = errors[0]["error"] if errors else "无可用场景"
        raise RuntimeError(detail)

    runner = _run_one_full_scene if full_scene_retry else _run_one
    results = []
    n = len(plan)
    for i, (scene, usable) in enumerate(plan):
        try:
            res = runner(scene, usable, bbox, gopts, params, update,
                         i / n, (i + 1) / n, clip)
            results.extend(res)
        except Exception as e:
            errors.append({"scene_id": scene["scene_id"], "error": f"{type(e).__name__}: {e}"})
    if errors:
        for e in errors:
            results.append(e)
    if not any("tif" in r for r in results):
        raise RuntimeError(errors[0]["error"] if errors else "计算失败")
    csv_path = write_summary_csv(results)
    tail = f"，汇总表 {os.path.basename(csv_path)}" if csv_path else ""
    update(1.0, "全部完成" + tail)
    return results


def _pp_text(pp: dict | None) -> str:
    """CSV 里的预处理说明"""
    if not pp:
        return ""
    if not pp.get("applied"):
        return "产品自带反射率"
    text = str(pp.get("mode_label") or pp.get("mode") or "")
    if pp.get("mode") == "atcorr":
        text += f"（{pp.get('method')} {pp.get('pct')}%）"
    return text


def _fmt_classes(classes) -> str:
    out = []
    for c in (classes or []):
        area = c.get("area_km2")
        out.append(f"{c.get('label')}:{c.get('pct')}%"
                   + (f"({area}km²)" if area is not None else ""))
    return "; ".join(out)


def write_summary_csv(results: list, tag: str = "") -> str | None:
    """把一批结果汇总成 CSV（UTF-8 BOM，Excel 直接可读）"""
    rows = [r for r in results if r.get("tif")]
    if not rows:
        return None
    root = get_results_root()
    try:
        os.makedirs(root, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(root, f"summary_{stamp}{('_' + tag) if tag else ''}.csv")
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["场景", "日期", "指数", "单位", "最小值", "均值", "最大值",
                        "标准差", "P50", "有效像元%", "有效面积(km²)", "云掩膜%",
                        "裁剪边界", "质量提示", "参数", "预处理", "分级明细",
                        "TIF 路径"])
            for r in rows:
                s = r.get("stats") or {}
                params = r.get("params") or {}
                w.writerow([
                    r.get("scene_id"), r.get("scene_date") or "", r.get("index"),
                    r.get("unit") or "",
                    s.get("min"), s.get("mean"), s.get("max"), s.get("std"),
                    s.get("p50"), s.get("valid_pct"), s.get("area_km2"),
                    r.get("cloud_mask_pct"),
                    ((r.get("clip") or {}).get("name") or "整景"),
                    " | ".join((r.get("quality") or {}).get("warnings") or []),
                    " ".join(f"{k}={v}" for k, v in params.items()),
                    _pp_text(r.get("preprocess")),
                    _fmt_classes(r.get("classes")), r.get("tif"),
                ])
        return path
    except Exception:
        return None


def summarize(arr: np.ndarray) -> dict:
    return stats(arr)


def results_dir(scene_id: str) -> str:
    """场景结果目录（与下载目录/产品名一致；历史结果仍在旧目录时沿用旧目录）"""
    return results_base(get_scene(scene_id) or {"scene_id": scene_id})
