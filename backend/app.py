import copy
import json as _json
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date as _date
from logging.handlers import RotatingFileHandler
from typing import Literal

import numpy as np
import rasterio
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from .config import (AOI_TTL, DATA_DIR, DOWNLOAD_DIR, FORMATS, FRONTEND_DIR,
                     RESULTS_DIR, UPLOAD_DIR, aoi_cache_info, credential_states,
                     drop_aoi, get_default_format, get_download_root,
                     get_results_root, get_scene, load_aoi, load_credentials,
                     load_scenes, normalize_dir, remove_scene, save_aoi,
                     save_credentials, set_default_format, set_download_root,
                     set_results_root)
from .downloader import jobs, landsat, sentinel
from .downloader.archive import extract_archive
from .indexer import register_scene
from .indices import geom as aoi_geom
from .indices import registry
from .indices import normalize as norm_mod
from .indices.pipeline import (compute_array, diff_pair, preprocess_image_path,
                              preprocess_preview, preprocess_report,
                              results_dir, run_indices)
from .indices.utils import (DIVERGE_RAMP, colorize, downsample_rgb, pixel_area_km2,
                            result_url, results_base, save_png, save_result)
from . import history as hist
from . import coverage as coverage_mod
from . import spatial_match as spatial_match_mod
from . import mining
from . import eco
from . import buildings
from . import importer
from . import scheduler as sched
from .tasks import (create_task, get_task, list_tasks, recover_tasks,
                    register_task_factory, request_cancel, retry_task,
                    set_finish_hook, shutdown as shutdown_tasks)

# ---------------- 日志：统一配置 + 敏感信息脱敏 + 轮转（写在 data/ 外的 logs/） ----------------
LOG_DIR = os.path.join(os.path.dirname(DATA_DIR), "logs")
os.makedirs(LOG_DIR, exist_ok=True)


class _RedactFilter(logging.Filter):
    """屏蔽日志中的 token / password / Authorization 等敏感值"""

    _PAT = re.compile(
        r"(?i)\b(token|password|passwd|authorization|secret|api[_-]?key)\b"
        r"(\s*[:=]\s*|\s+)([^\s,;]+)")

    @classmethod
    def _scrub(cls, value):
        if not isinstance(value, str):
            return value
        return cls._PAT.sub(lambda m: f"{m.group(1)}{m.group(2)}***", value)

    def filter(self, record):
        try:
            record.msg = self._scrub(str(record.msg))
            if record.args:
                record.args = tuple(self._scrub(v) for v in record.args) \
                    if isinstance(record.args, tuple) else self._scrub(record.args)
        except Exception:
            pass
        return True


logger = logging.getLogger("rs-system")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    _fh = RotatingFileHandler(os.path.join(LOG_DIR, "rs-system.log"),
                              maxBytes=10 * 1024 * 1024, backupCount=3,
                              encoding="utf-8")
    _fh.setFormatter(_fmt)
    _fh.addFilter(_RedactFilter())
    logger.addHandler(_fh)
    _sh = logging.StreamHandler()
    _sh.setFormatter(_fmt)
    _sh.addFilter(_RedactFilter())
    logger.addHandler(_sh)


# ---------------- 轻量本地认证（默认宽松，RS_AUTH=1 才强制） ----------------
_AUTH_ENABLED = os.environ.get("RS_AUTH", "").strip().lower() in (
    "1", "true", "yes", "on")
_TOKEN_PATH = os.path.join(DATA_DIR, ".local_token")
_LOCAL_TOKEN = ""


def _init_local_token() -> str:
    """生成/读取本地访问 token（权限 0o600），供严格模式校验"""
    global _LOCAL_TOKEN
    try:
        if os.path.exists(_TOKEN_PATH) and os.path.getsize(_TOKEN_PATH) > 0:
            with open(_TOKEN_PATH, "r", encoding="utf-8") as f:
                _LOCAL_TOKEN = f.read().strip()
        if not _LOCAL_TOKEN:
            _LOCAL_TOKEN = secrets.token_urlsafe(32)
            tmp = _TOKEN_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(_LOCAL_TOKEN)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, _TOKEN_PATH)
    except Exception as e:
        logger.warning("本地 token 初始化失败：%s", e)
    return _LOCAL_TOKEN


@asynccontextmanager
async def lifespan(app: FastAPI):
    """统一启动/关闭钩子（替代 deprecated 的 on_event）"""
    _init_local_token()
    recover_tasks()          # 重启恢复：未完成的任务标记 interrupted，不自动重跑
    sched.start()
    logger.info("RS-System 已启动（strict_auth=%s）", _AUTH_ENABLED)
    yield
    shutdown_tasks(wait=True)
    logger.info("RS-System 已关闭")


app = FastAPI(title="RS-System", version="1.1", lifespan=lifespan)

# 任务结束即写回历史记录（下载 / 指数处理）
set_finish_hook(hist.on_task_finish)


@app.middleware("http")
async def _local_auth(request: Request, call_next):
    """严格模式：/api/* 仅允许本机 Host + 有效 token；默认模式直接放行"""
    if _AUTH_ENABLED and request.url.path.startswith("/api/"):
        host = (request.url.hostname or "").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            return JSONResponse(status_code=403, content={"detail": "仅允许本机访问"})
        supplied = request.headers.get("x-local-token") \
            or request.cookies.get("local_token")
        if not supplied or not secrets.compare_digest(str(supplied), _LOCAL_TOKEN):
            return JSONResponse(status_code=401,
                                content={"detail": "缺少或无效的 X-Local-Token"})
    return await call_next(request)


class SettingsIn(BaseModel):
    sentinel_username: str | None = None
    sentinel_password: str | None = None
    landsat_username: str | None = None
    landsat_token: str | None = None


@app.get("/api/settings")
def get_settings():
    """只回状态标志：密码/令牌不再以任何形式（含掩码）下发到前端"""
    c = load_credentials()
    st = credential_states()
    return {
        "sentinel_username": c.get("sentinel_username", ""),
        "landsat_username": c.get("landsat_username", ""),
        "sentinel_password": "", "landsat_token": "",
        "sentinel_password_set": st["sentinel_password_set"],
        "landsat_token_set": st["landsat_token_set"],
        "sentinel_username_env": st["sentinel_username_env"],
        "sentinel_password_env": st["sentinel_password_env"],
        "landsat_username_env": st["landsat_username_env"],
        "landsat_token_env": st["landsat_token_env"],
    }


@app.post("/api/settings")
def set_settings(s: SettingsIn):
    from .config import CRED_ENV
    creds = load_credentials()
    ignored = []
    for k, v in s.model_dump().items():
        if v is None or v == "":
            continue
        if (os.environ.get(CRED_ENV.get(k, "")) or "").strip():
            ignored.append(k)
            continue
        creds[k] = v
    save_credentials(creds)
    return {"ok": True, "ignored_env_fields": ignored}


# ---------------- 检索 ----------------
class SearchIn(BaseModel):
    source: Literal["sentinel", "landsat"]
    bbox: list[float] = Field(..., min_length=4, max_length=4)  # [minLon, minLat, maxLon, maxLat]
    start: str                       # YYYY-MM-DD
    end: str                         # YYYY-MM-DD
    max_cloud: float = Field(20.0, ge=0, le=100)
    min_coverage: float = Field(100.0, ge=0, le=100)  # 影像范围对边界的最低覆盖度 %，默认 100
    limit: int = Field(50, ge=1, le=100)
    level: str | None = Field(None, max_length=8)  # L1/L2（Landsat）、L1C/L2A（Sentinel）


@app.post("/api/search")
def api_search(q: SearchIn):
    if len(q.bbox) != 4:
        raise HTTPException(400, "bbox 需为 [minLon, minLat, maxLon, maxLat]")
    x1, y1, x2, y2 = q.bbox
    if not (-180 <= x1 < x2 <= 180 and -90 <= y1 < y2 <= 90):
        raise HTTPException(400, "坐标范围不合法")
    d1, d2 = _parse_day(q.start, "开始日期"), _parse_day(q.end, "结束日期")
    if d1 > d2:
        raise HTTPException(400, f"开始日期（{d1}）不能晚于结束日期（{d2}）")
    if (d2 - d1).days > 366 * 5:
        raise HTTPException(400, "时间跨度超过 5 年，请缩小范围后重试")
    q.start, q.end = d1.isoformat(), d2.isoformat()
    level = (q.level or "L2").upper()
    used_fallback = False       # 是否走了 Planetary Computer 备用通道
    try:
        if q.source == "sentinel":
            items = sentinel.search(q.bbox, q.start, q.end, q.max_cloud, q.limit,
                                    level=level)
        elif q.source == "landsat":
            # 主通道：USGS M2M；账号不可用（登录失败 / 未配置）时自动切 Planetary Computer
            try:
                client = landsat.M2MClient()
                client.login()
                try:
                    items = client.search(q.bbox, q.start, q.end, q.max_cloud,
                                          q.limit, level=level)
                finally:
                    client.logout()
            except Exception as e:
                logger.warning("[landsat] M2M 检索不可用，改用备用通道：%s", e)
                used_fallback = True
                try:
                    items = landsat.search_planet(q.bbox, q.start, q.end,
                                                  q.max_cloud, q.limit, level=level)
                except Exception as e2:
                    raise RuntimeError(f"Landsat 检索失败（主通道与备用通道均不可用）："
                                       f"USGS M2M — {e}；备用通道 — {e2}")
                for it in items:
                    it["note"] = "备用通道（Planetary Computer）检索结果"
        else:
            raise HTTPException(400, "source 必须为 sentinel 或 landsat")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))
    # 结果被条数上限截断时告知前端（否则用户会误以为时间范围内只有这些）
    # 空间覆盖度：影像范围与边界的矩形交集面积占边界面积的比例（%）
    # 默认要求 100% 全覆盖；影像无范围信息时不剔除，标注 None 由前端显示「未知」
    total_before = len(items)
    items, removed = coverage_mod.filter_by_coverage(items, q.bbox, q.min_coverage)
    truncated = 1 if total_before >= int(q.limit) else 0
    headers = {
        "X-Search-Limit": str(int(q.limit)),
        "X-Search-Truncated": str(truncated),
        "X-Search-Range": f"{q.start}~{q.end}",
        "X-Search-Min-Coverage": str(q.min_coverage),
        "X-Search-Removed-Coverage": str(removed),
    }
    # L1 + 备用通道：公共镜像的 landsat-c2-l1 只有 Landsat 1-5（1972-2013），
    # 不含 L8/9 的 L1。明确告知用户根因，避免只显示"无结果"造成困惑。
    if q.source == "landsat" and level == "L1" and used_fallback:
        headers["X-Search-Hint"] = "landsat-l1-fallback"
    return JSONResponse(content=items, headers=headers)


def _parse_day(s: str, label: str):
    s = (s or "").strip()[:10]
    try:
        return _date.fromisoformat(s)
    except Exception:
        raise HTTPException(400, f"{label}格式不正确（应为 YYYY-MM-DD）：{s or '空'}")


# ---------------- 快视图代理 ----------------
@app.get("/api/browse/sentinel/{product_id}")
def api_browse_sentinel(product_id: str):
    """代理 CDSE 官方快视图（带 Token 鉴权，前端无需凭据）"""
    try:
        data = sentinel.fetch_quicklook(product_id)
    except Exception as e:
        raise HTTPException(500, f"获取快视图失败: {e}")
    return Response(content=data, media_type="image/jpeg")


@app.get("/api/browse/landsat/{product_name:path}")
def api_browse_landsat(product_name: str, size: str = "full"):
    """代理 Landsat 快视图（Planetary Computer 匿名预览）。

    USGS M2M 的 landsatlook 快视图已强制跳转 ERS 登录页，浏览器匿名访问会裂图；
    这里由服务端改用 PC 的 preview.png 生成真彩色预览，前端无需凭据即可显示。
    size=thumb 时 PC 服务端缩放至 256px（图册列表用，加载快 2 倍）；
    size=full 时下载原图本地压到 1024px（灯箱/地图叠加用）。
    """
    size = size if size in ("thumb", "full") else "full"
    try:
        data = landsat.fetch_quicklook(product_name, size=size)
    except Exception as e:
        logger.warning("[landsat] 快视图获取失败（%s, %s）：%s", product_name, size, e)
        raise HTTPException(404, f"该景暂无可用快视图：{e}")
    # fetch_quicklook 已压成 JPEG（Pillow 不可用时回退原始 PNG）
    media = "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    return Response(content=data, media_type=media)


# ---------------- 下载 ----------------
class DownloadIn(BaseModel):
    source: str
    product_id: str
    format: str | None = None      # bands / tif / full（None 用系统默认）
    dest: str | None = None        # 本次下载的保存根目录（None 用系统默认）
    name: str | None = None        # 可选：产品名/场景名（仅用于历史记录展示）
    date: str | None = None        # 可选：成像日期（仅用于历史记录展示）


@app.post("/api/download")
def api_download(d: DownloadIn):
    fmt = (d.format or get_default_format(d.source)).lower()
    if fmt not in FORMATS.get(d.source, {}):
        raise HTTPException(400, f"{d.source} 不支持下载格式：{fmt}")
    dest = None
    if d.dest:
        try:
            dest = normalize_dir(d.dest)
        except ValueError as e:
            raise HTTPException(400, f"保存路径不可用：{e}")
    if d.source == "sentinel":
        fn, args = jobs.download_sentinel, (d.product_id, fmt, dest)
    elif d.source == "landsat":
        # 产品名（displayId）一并传下去：备用通道用它定位同一个场景
        fn, args = jobs.download_landsat, (d.product_id, fmt, dest, d.name)
    else:
        raise HTTPException(400, "source 必须为 sentinel 或 landsat")
    payload = d.model_dump()
    payload["format"] = fmt
    payload["dest"] = dest or get_download_root()
    task_id = create_task("download", payload, fn, *args)
    entry_id = hist.add("download", payload, task_id=task_id)
    return {"task_id": task_id, "format": fmt, "dest": payload["dest"],
            "history_id": entry_id}


# ---------------- 存储设置与目录浏览 ----------------
class StorageIn(BaseModel):
    download_root: str | None = None
    results_root: str | None = None
    sentinel_format: str | None = None
    landsat_format: str | None = None


def _disk(path: str) -> dict:
    try:
        du = shutil.disk_usage(path)
        return {"free": du.free, "total": du.total}
    except Exception:
        return {"free": 0, "total": 0}


@app.get("/api/storage")
def api_storage():
    root = get_download_root()
    rroot = get_results_root()
    return {"download_root": root, "default_root": DOWNLOAD_DIR,
            "results_root": rroot, "default_results_root": RESULTS_DIR,
            "formats": FORMATS,
            "defaults": {"sentinel": get_default_format("sentinel"),
                         "landsat": get_default_format("landsat")},
            "writable": os.access(root, os.W_OK), **_disk(root),
            "results_writable": os.access(rroot, os.W_OK),
            "results_disk": _disk(rroot)}


@app.post("/api/storage")
def api_set_storage(s: StorageIn):
    try:
        root = set_download_root(s.download_root) if s.download_root else get_download_root()
        rroot = set_results_root(s.results_root) if s.results_root else get_results_root()
        if s.sentinel_format:
            set_default_format("sentinel", s.sentinel_format)
        if s.landsat_format:
            set_default_format("landsat", s.landsat_format)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "download_root": root, "results_root": rroot,
            "defaults": {"sentinel": get_default_format("sentinel"),
                         "landsat": get_default_format("landsat")}}


def _drives() -> list:
    if os.name != "nt":
        return ["/"]
    import string
    out = []
    for c in string.ascii_uppercase:
        p = f"{c}:\\"
        if os.path.exists(p):
            out.append(p)
    return out


# 目录选择器需要跨磁盘浏览（功能需求），不能简单限制在数据根内；这里采用
# 「敏感系统目录拒绝列表 + 可选 RS_FS_ALLOW_ROOTS 白名单」的折中方案。
def _sensitive_dirs() -> tuple:
    home = os.path.expanduser("~")
    raw = ("/etc", "/proc", "/sys", "/dev", "/boot", "/var/log",
           os.path.join(home, ".ssh"), os.path.join(home, ".aws"),
           os.path.join(home, ".gnupg"), "C:\\Windows\\System32")
    return tuple(os.path.realpath(p) for p in raw)


_SENSITIVE_DIRS = _sensitive_dirs()


def _guard_fs_path(path: str, what: str = "路径") -> str:
    """校验浏览/导入路径：可选白名单 + 拒绝敏感系统目录，返回 realpath"""
    real = os.path.realpath(os.path.abspath(
        os.path.expanduser((path or "").strip().strip('"'))))
    allow = os.environ.get("RS_FS_ALLOW_ROOTS", "")
    if allow:
        roots = [os.path.realpath(p.strip()) for p in allow.split(os.pathsep)
                 if p.strip()]
        if roots and not any(real == r or real.startswith(r + os.sep)
                             for r in roots):
            raise HTTPException(403, f"{what}不在允许的目录范围内")
    norm = real.replace("\\", "/").lower()
    for d in _SENSITIVE_DIRS:
        dn = d.replace("\\", "/").rstrip("/").lower()
        if norm == dn or norm.startswith(dn + "/"):
            raise HTTPException(403, f"出于安全原因不允许访问该{what}")
    if ("/.ssh" in norm or "/.aws" in norm or "/.gnupg" in norm):
        raise HTTPException(403, f"出于安全原因不允许访问该{what}")
    return real


@app.get("/api/fs/list")
def api_fs_list(path: str = ""):
    """目录浏览（用于选择下载保存路径）"""
    cur = _guard_fs_path((path or "").strip().strip('"') or get_download_root(),
                         "目录")
    if not os.path.isdir(cur):
        parent = os.path.dirname(cur.rstrip("\\/"))
        cur = _guard_fs_path(parent if os.path.isdir(parent)
                             else get_download_root(), "目录")
    dirs = []
    try:
        with os.scandir(cur) as it:
            for e in it:
                try:
                    if e.is_dir() and not e.name.startswith((".", "$")):
                        dirs.append({"name": e.name, "path": e.path})
                except OSError:
                    continue
    except OSError as e:
        raise HTTPException(400, f"无法读取目录：{e}")
    dirs.sort(key=lambda d: d["name"].lower())
    parent = os.path.dirname(cur.rstrip("\\/")) or cur
    return {"path": cur, "parent": parent, "dirs": dirs, "drives": _drives(),
            "writable": os.access(cur, os.W_OK), **_disk(cur)}


class MkdirIn(BaseModel):
    parent: str
    name: str


@app.post("/api/fs/mkdir")
def api_fs_mkdir(m: MkdirIn):
    name = (m.name or "").strip()
    if not name or any(ch in name for ch in '\\/:*?"<>|'):
        raise HTTPException(400, "文件夹名不合法（不能包含 \\ / : * ? \" < > |）")
    # 父目录同样要走黑名单校验：/api/fs/list 已校验浏览路径，
    # 但此处此前直接 normalize_dir(m.parent)，可在 /etc、~/.ssh 等
    # 黑名单目录建文件夹，绕过安全约束。
    try:
        safe_parent = _guard_fs_path((m.parent or "").strip().strip('"'), "父目录")
        if not os.path.isdir(safe_parent):
            raise HTTPException(400, "父目录不存在")
        p = normalize_dir(os.path.join(safe_parent, name))
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"path": p}



# ---------------- 临时边界文件（KML / KMZ / GeoJSON） ----------------
# 边界只在本次运行期间临时使用，不写入磁盘；服务重启 / TTL 到期 / 主动移除即释放。
@app.post("/api/aoi")
async def api_aoi_upload(file: UploadFile = File(...)):
    """上传边界文件，解析为多边形并在内存中临时保留；返回面积、外包框与预览几何"""
    name = os.path.basename(file.filename or "边界")
    data = await file.read()
    if not data:
        raise HTTPException(400, "文件为空")
    if len(data) > 40 * 1024 * 1024:
        raise HTTPException(400, "边界文件过大（超过 40 MB），请先简化/裁剪")
    try:
        parsed = aoi_geom.parse_aoi(data, name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    meta = {"id": uuid.uuid4().hex[:12],
            "name": os.path.splitext(name)[0] or "边界",
            "file": name,
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "bbox": parsed["bbox"],
            "area_km2": parsed["area_km2"],
            "vertices": parsed["vertices"],
            "parts": parsed["parts"]}
    save_aoi(meta, parsed["geojson"])           # 仅内存缓存，不落盘
    try:
        preview = aoi_geom.preview_geojson(parsed["geojson"])
    except Exception:
        preview = parsed["geojson"]
    # 不回传原始几何，前端只需要预览与外包框，减少内存与网络占用
    return {**meta, "preview": preview, "temp": True,
            "expires_in": AOI_TTL, "cache": aoi_cache_info()}


def _load_aoi_or_400(aoi_id: str) -> dict:
    rec = load_aoi(aoi_id)
    if not rec:
        raise HTTPException(
            400, "临时边界已过期或已释放（边界不落盘，重启服务后需重新上传）")
    return rec


@app.get("/api/aoi/{aoi_id}")
def api_aoi_get(aoi_id: str):
    rec = _load_aoi_or_400(aoi_id)
    out = {k: v for k, v in rec.items() if k not in ("geojson", "created_ts")}
    try:
        out["preview"] = aoi_geom.preview_geojson(rec["geojson"])
    except Exception:
        out["preview"] = rec["geojson"]
    return out


@app.delete("/api/aoi/{aoi_id}")
def api_aoi_drop(aoi_id: str):
    """用完即弃：主动释放临时边界占用的内存"""
    return {"ok": True, "released": drop_aoi(aoi_id)}


def _resolve_clip(clip: dict | None) -> dict | None:
    """把请求里的 clip 参数解析成带完整几何的裁剪上下文"""
    if not clip:
        return None
    if not isinstance(clip, dict):
        raise HTTPException(400, "clip 参数格式不正确")
    if clip.get("aoi_id"):
        rec = _load_aoi_or_400(str(clip["aoi_id"]))
        return {"aoi_id": rec["id"], "name": rec.get("name") or "边界",
                "geojson": rec["geojson"], "bbox": rec.get("bbox"),
                "area_km2": rec.get("area_km2"),
                "all_touched": bool(clip.get("all_touched", False))}
    if clip.get("geojson"):
        try:
            parsed = aoi_geom.parse_aoi(
                _json.dumps(clip["geojson"]).encode("utf-8"), "inline.geojson")
        except ValueError as e:
            raise HTTPException(400, f"边界几何不合法：{e}")
        return {"name": clip.get("name") or "内联边界",
                "geojson": parsed["geojson"], "bbox": parsed["bbox"],
                "area_km2": parsed["area_km2"],
                "all_touched": bool(clip.get("all_touched", False))}
    raise HTTPException(400, "clip 需提供 aoi_id（已上传边界）或 geojson")


def _clip_bbox(clip_ctx: dict | None) -> list | None:
    """取边界的矩形外包框（用于归一化采样等只接受 bbox 的环节）"""
    if not clip_ctx:
        return None
    cb = clip_ctx.get("bbox")
    if not cb:
        try:
            cb = aoi_geom.bbox_of(clip_ctx["geojson"])
        except Exception as e:
            raise HTTPException(400, f"边界解析失败：{e}")
    return list(cb)


def _clip_note(clip_ctx: dict | None) -> str:
    if not clip_ctx:
        return ""
    name = clip_ctx.get("name") or "边界文件"
    area = clip_ctx.get("area_km2")
    return f"；已按边界「{name}」精确裁剪" + (f"（{area} km²）" if area else "")


# ---------------- 上传 ----------------
# 影像整包支持的归档后缀：ZIP / 纯 TAR / gzip TAR（Landsat C2 官方整包为 .tar）
# 统一定义，供后缀白名单与 scene_id 提取共用，避免两处逻辑漂移。
SCENE_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar", ".zip")
# 长的放前面，保证 ".tar.gz" 先于 ".tar"/".gz" 被剥离
_SCENE_STEM_RE = re.compile(r"(\.tar\.gz|\.tgz|\.tar|\.zip)$", re.I)


def _scene_archive_stem(name: str) -> str | None:
    """从上传文件名剥离受支持的归档后缀，返回 scene_id（stem）。

    返回 None 表示后缀不在白名单内。对 "A.tar.gz" 完整剥离为 "A"，
    不会只去掉 ".gz" 而残留 ".tar"。
    """
    low = name.lower()
    if not any(low.endswith(s) for s in SCENE_ARCHIVE_SUFFIXES):
        return None
    return _SCENE_STEM_RE.sub("", name)


def _guess_source(name: str) -> str:
    from .downloader import gf
    if gf.is_gf(name):
        return "gf"
    if "MSIL2A" in name or name.startswith("S2"):
        return "sentinel"
    return "landsat"


@app.post("/api/upload")
async def api_upload(file: UploadFile = File(...)):
    # 安全：先净化文件名，防止 "..zip" 之类构造使 out_dir 指向 UPLOAD_DIR 之外
    name = os.path.basename(file.filename or "")
    stem = _scene_archive_stem(name)
    if stem is None:
        raise HTTPException(400,
                            "请上传包含波段的影像整包（.zip/.tar/.tar.gz/.tgz，"
                            "Landsat/S2 官方产品包）")
    if (not stem or stem in (".", "..")
            or not re.match(r"^[A-Za-z0-9_.\-]+$", stem)):
        raise HTTPException(400, "文件名不合法（仅允许字母、数字、_ . -）")
    upload_root = os.path.realpath(UPLOAD_DIR)
    out_dir = os.path.realpath(os.path.join(upload_root, stem))
    if os.path.commonpath([upload_root, out_dir]) != upload_root:
        raise HTTPException(400, "解压目标路径不合法")
    # 临时文件用随机名，避免并发覆盖与路径注入
    fd, tmp = tempfile.mkstemp(prefix="rs-upload-", suffix=".zip")
    try:
        with os.fdopen(fd, "wb") as fout:
            while chunk := await file.read(16 * 1024 * 1024):
                fout.write(chunk)
        if os.path.isdir(out_dir):
            shutil.rmtree(out_dir)
        os.makedirs(out_dir)
        try:
            # 统一解压器：Zip Slip + 解压炸弹（大小 / 条目数 / 压缩比）防护
            extract_archive(tmp, out_dir)
        except Exception as e:
            raise HTTPException(400, f"解压失败：{e}")
        date = ""
        m = re.search(r"_(\d{8})T?_", name)
        if not m:
            m = re.search(r"(\d{8})T", stem)
        if m:
            d = m.group(1)
            date = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        # 上传文件名可能不含产品名（如 sv_test.zip），解压后从目录内容探测真实来源
        src = _guess_source(stem)
        if src == "landsat":
            from .downloader import gf as gf_probe
            for dirpath, _, files in os.walk(out_dir):
                for fn in files:
                    if gf_probe.is_gf(fn):
                        src = "gf"
                        break
                if src == "gf":
                    break
        try:
            scene = register_scene(scene_id=stem, source=src,
                                   date=date, cloud=None, root=out_dir,
                                   name=stem if src != "gf" else None)
        except RuntimeError as e:
            shutil.rmtree(out_dir, ignore_errors=True)
            raise HTTPException(400, str(e))
        return scene
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _scene_id_of(scene) -> str | None:
    """从单文件端点返回值中提取 scene_id，兼容 dict / 其它结构。"""
    if isinstance(scene, dict):
        return scene.get("scene_id")
    return None


@app.post("/api/upload/batch")
async def api_upload_batch(files: list[UploadFile] = File(...)):
    """批量上传影像 ZIP 场景包。逐个复用 /api/upload 的单文件逻辑，
    部分失败不影响其他文件；统计成功/失败并回传各自原因。"""
    ok, failed = [], []
    for f in files:
        try:
            scene = await api_upload(f)
            ok.append({"filename": f.filename, "scene_id": _scene_id_of(scene)})
        except HTTPException as e:
            failed.append({"filename": f.filename, "error": e.detail})
        except Exception as e:
            failed.append({"filename": f.filename, "error": f"{type(e).__name__}: {e}"})
    return {"ok": ok, "failed": failed, "total": len(files)}


# ---------------- 上传已处理好的 TIF ----------------
def _tif_summary_and_preview(tif_path: str) -> dict:
    """读取 TIF（超大数据自动降采样），返回统计并生成预览 PNG"""
    with rasterio.open(tif_path) as src:
        scale = max(1, max(src.width, src.height) // 4096)
        arr = src.read(1, out_shape=(src.height // scale, src.width // scale)).astype(np.float32)
        nodata = src.nodata
        if nodata is not None:
            arr[np.isclose(arr, nodata)] = np.nan
        # 常见无效填充值
        arr[(arr <= -3e38) | (arr >= 3e38)] = np.nan
    # 只替换末尾扩展名：全路径 replace 会让 stem 含 ".tif" 的路径错乱
    png_path = os.path.splitext(tif_path)[0] + "_preview.png"
    save_png(downsample_rgb(colorize(arr), 1024), png_path)
    valid = np.isfinite(arr)
    if valid.any():
        v = arr[valid]
        s = {"min": round(float(v.min()), 4), "max": round(float(v.max()), 4),
             "mean": round(float(v.mean()), 4), "std": round(float(v.std()), 4),
             "valid_pct": round(float(valid.mean() * 100), 1)}
    else:
        s = {"valid_pct": 0.0}
    return s


@app.post("/api/upload-tif")
async def api_upload_tif(files: list[UploadFile] = File(...)):
    """上传已处理好的 TIF 结果文件，生成预览与统计，归入 UPLOADED 分组"""
    scene_id = "UPLOADED"
    base = os.path.join(get_results_root(), scene_id)
    out = []
    for f in files:
        name = os.path.basename(f.filename or "")
        if not name.lower().endswith((".tif", ".tiff")):
            raise HTTPException(400, f"{name} 不是 TIF 文件，仅支持 .tif/.tiff")
        stem = re.sub(r"\.tiff?$", "", name, flags=re.I)
        try:
            _safe_comp(stem, "文件名")
        except HTTPException:
            raise HTTPException(400, f"{name} 文件名不合法")
        idx_dir = os.path.join(base, stem)
        os.makedirs(idx_dir, exist_ok=True)
        tif_path = os.path.join(idx_dir, f"{stem}.tif")
        with open(tif_path, "wb") as fout:
            while chunk := await f.read(16 * 1024 * 1024):
                fout.write(chunk)
        try:
            s = _tif_summary_and_preview(tif_path)
        except Exception as e:
            os.remove(tif_path)
            raise HTTPException(400, f"{name} 读取失败：{e}")
        info = {"scene_id": scene_id, "index": stem, "tif": tif_path,
                "preview_fs": tif_path.replace(".tif", "_preview.png"),
                "preview": result_url(scene_id, stem, "preview"),
                "stats": s}
        with open(os.path.join(idx_dir, "stats.json"), "w", encoding="utf-8") as fj:
            _json.dump(info, fj, ensure_ascii=False, indent=2)
        out.append(info)
    return out


# ---------------- 国产高分（GF-1/2/6）数据源说明 ----------------
from .downloader import gf as gf_mod


@app.get("/api/gf/info")
def api_gf_info():
    """高分系列数据源说明：分发渠道、传感器、波段映射、定标方式与限制"""
    return gf_mod.info()


# ---------------- 陆探一号（LT-1）检索助手 ----------------
# CRESDA 无公开免鉴权检索接口（Vue SPA + WAF + 实名审核 + 人工下单），
# 故不提供在线目录检索；本接口把用户输入的 AOI/时间/重叠度组织成一份
# 「官网检索引导」清单，一键跳转 CRESDA 检索页，由用户在官网完成检索下单。
class LutanAssistIn(BaseModel):
    bbox: list[float] = Field(..., min_length=4, max_length=4)
    start: str
    end: str
    max_cloud: float = Field(20.0, ge=0, le=100)
    min_coverage: float = Field(100.0, ge=0, le=100)


@app.post("/api/lutan/assist")
def api_lutan_assist(q: LutanAssistIn):
    """生成 CRESDA 官网检索引导（非在线检索 API，条件仅本地提示）"""
    x1, y1, x2, y2 = q.bbox
    if not (-180 <= x1 < x2 <= 180 and -90 <= y1 < y2 <= 90):
        raise HTTPException(400, "bbox 需为 [minLon, minLat, maxLon, maxLat] 且范围合法")
    d1, d2 = _parse_day(q.start, "开始日期"), _parse_day(q.end, "结束日期")
    if d1 > d2:
        raise HTTPException(400, "开始日期不能晚于结束日期")
    if (d2 - d1).days > 366 * 5:
        raise HTTPException(400, "时间跨度超过 5 年，请缩小范围")
    return {
        "cresda_url": "https://data.cresda.cn/#/mapSearch",
        "guidance": (
            "陆探一号（LT-1）为 L 波段 SAR，全天时全天候、云量不适用。"
            "CRESDA 无公开检索 API，请在打开的官网页面按下列条件检索、订购；"
            "审核通过后下载产品 ZIP，回到本系统「InSAR 形变」页导入即可用于干涉处理。"
        ),
        "checklist": [
            {"label": "空间范围", "value": f"{x1:.4f}, {y1:.4f}, {x2:.4f}, {y2:.4f}",
             "hint": "在官网地图框选大致同一区域（LT-1 按景分发，无法精确到任意 AOI）"},
            {"label": "时间范围", "value": f"{d1.isoformat()} ~ {d2.isoformat()}",
             "hint": "在官网设置成像时间；双星协同重访快，可缩小范围精选"},
            {"label": "载荷 / 产品", "value": "LT-1 / L1A SLC",
             "hint": "选 L1 单视复数产品；干涉优先同波束同极化（STRIP1/2）"},
            {"label": "云量", "value": "不适用（SAR 全天时全天候）",
             "hint": "官网若显示云量项可忽略；微波可穿透云层"},
            {"label": "最低重叠度", "value": f"{q.min_coverage}%",
             "hint": "仅本地记录：请保证目标区落在影像覆盖内、同名波束以获取高相干"},
        ],
        "note": "本助手不自动检索或下载，条件不会写入官网；结果需在官网下单后导入本系统。",
    }


# ---------------- SHP × 边界 空间匹配（自动匹配表单） ----------------
# 前端用 shpjs 把 SHP/ZIP 转 GeoJSON 提交；服务端只做几何，不解析二进制 SHP。
class SpatialMatchIn(BaseModel):
    features: dict                       # FeatureCollection（来自 shpjs）
    clip: dict                           # {"aoi_id": ...} 或 {"geojson": ...}（复用 _resolve_clip）
    basis: Literal["feature", "boundary"] = "feature"
    min_coverage: float = Field(80.0, ge=0, le=100)
    limit: int = Field(200, ge=1, le=2000)


@app.post("/api/spatial-match")
def api_spatial_match(q: SpatialMatchIn):
    """逐要素计算与检索边界的覆盖度，筛出匹配要素形成表单（结果内存缓存供导出）"""
    clip_ctx = _resolve_clip(q.clip)
    if not clip_ctx or not clip_ctx.get("geojson"):
        raise HTTPException(400, "缺少检索边界（请先上传边界或提供 geojson）")
    try:
        result = spatial_match_mod.match_features(
            q.features, clip_ctx["geojson"], q.min_coverage, q.basis, q.limit)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, f"空间匹配失败：{type(e).__name__}: {e}")
    result["boundary"]["name"] = clip_ctx.get("name") or "检索边界"
    result["match_id"] = spatial_match_mod.save_match(result)
    return result


@app.get("/api/spatial-match/export")
def api_spatial_match_export(match_id: str, format: Literal["csv", "geojson"] = "csv"):
    """导出匹配表单：CSV（含 SHP 属性，BOM 兼容 Excel）或 GeoJSON（含覆盖率属性）"""
    rec = spatial_match_mod.load_match(match_id)
    if not rec:
        raise HTTPException(400, "匹配结果已过期或不存在，请重新执行匹配")
    headers = {"Cache-Control": "no-cache"}
    if format == "csv":
        content = spatial_match_mod.to_csv(rec)
        return Response(content=content, media_type="text/csv; charset=utf-8",
                        headers={**headers,
                                 "Content-Disposition": 'attachment; filename="spatial_match.csv"'})
    content = _json.dumps(spatial_match_mod.to_geojson(rec), ensure_ascii=False)
    return Response(content=content, media_type="application/geo+json; charset=utf-8",
                    headers={**headers,
                             "Content-Disposition": 'attachment; filename="spatial_match.geojson"'})


# ---------------- InSAR（陆探一号 LT-1） ----------------
from .downloader import lutan as lutan_mod
from .insar import pipeline as insar_mod
from .insar import sbas as insar_sbas_mod


@app.get("/api/insar/info")
def api_insar_info():
    """LT-1 数据源说明（成像模式、分发渠道、导入方式）"""
    return lutan_mod.info()


@app.get("/api/insar/scenes")
def api_insar_scenes():
    """SAR 场景列表 + 自动推荐的干涉对"""
    return {"scenes": insar_mod.list_sar_scenes(),
            "pairs": insar_mod.suggest_pairs()}


class InsarImportIn(BaseModel):
    path: str                     # 本地 ZIP / 解压目录
    dest: str | None = None       # ZIP 解压目标根目录（默认下载根目录）


@app.post("/api/insar/import")
def api_insar_import(p: InsarImportIn):
    try:
        src = _guard_fs_path(p.path, "导入路径")
        dest = _guard_fs_path(p.dest, "目标路径") if p.dest else None
        return lutan_mod.import_package(src, dest_root=dest)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"{type(e).__name__}: {e}")


@app.post("/api/insar/upload")
async def api_insar_upload(file: UploadFile = File(...)):
    """上传 LT-1 产品整包（.zip/.tar/.tar.gz/.tgz）并注册为 SAR 场景"""
    if not file.filename or not file.filename.lower().endswith(SCENE_ARCHIVE_SUFFIXES):
        raise HTTPException(400, "请上传 LT-1 产品包（.zip/.tar/.tar.gz/.tgz）")
    # mkstemp 避免并发同名上传互相覆盖；保留后缀供 import_package 识别格式
    suffix = os.path.splitext(file.filename)[1].lower()
    fd, tmp = tempfile.mkstemp(suffix=suffix, prefix="insar_up_")
    os.close(fd)
    with open(tmp, "wb") as f:
        while chunk := await file.read(16 * 1024 * 1024):
            f.write(chunk)
    try:
        return lutan_mod.import_package(tmp)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"{type(e).__name__}: {e}")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


@app.post("/api/insar/upload/batch")
async def api_insar_upload_batch(files: list[UploadFile] = File(...)):
    """批量上传 LT-1 产品 ZIP。逐个复用 /api/insar/upload 的单文件逻辑，
    部分失败不影响其他文件。"""
    ok, failed = [], []
    for f in files:
        try:
            scene = await api_insar_upload(f)
            ok.append({"filename": f.filename, "scene_id": _scene_id_of(scene)})
        except HTTPException as e:
            failed.append({"filename": f.filename, "error": e.detail})
        except Exception as e:
            failed.append({"filename": f.filename, "error": f"{type(e).__name__}: {e}"})
    return {"ok": ok, "failed": failed, "total": len(files)}


# 说明：LT-1「订单链接自动下载」能力已下线（CRESDA 无公开检索 API、
# 下载链接需实名审核，自动下载不稳定且不符数据政策）。数据获取改为：
# ① 检索助手 /api/lutan/assist 生成官网检索引导；② /api/insar/import 与
# /api/insar/upload 导入官方产品 ZIP/目录。历史 insar_download 任务在
# retry 接口明确拒绝，避免任务工厂缺失导致异常。


class InsarRunIn(BaseModel):
    master: str
    slave: str
    options: dict | None = None   # looks / filter_alpha / coh_min / max_side / detrend


@app.post("/api/insar/run")
def api_insar_run(p: InsarRunIn):
    if p.master == p.slave:
        raise HTTPException(400, "主从影像不能是同一景")
    opts = {k: v for k, v in (p.options or {}).items() if v is not None}
    payload = {"master": p.master, "slave": p.slave, "options": opts}
    task_id = create_task("insar", payload, insar_mod.run_pair,
                          p.master, p.slave, opts)
    entry_id = hist.add("insar", payload, task_id=task_id)
    return {"task_id": task_id, "history_id": entry_id}


# ---------------- SAR 双路线：DInSAR（单对） / SBAS（时间序列） ----------------
@app.get("/api/insar/routes")
def api_insar_routes():
    """SAR 处理的两条路线说明（供前端路线切换展示）"""
    return {"routes": [
        {"id": "dinsar", "name": "DInSAR 差分干涉",
         "desc": "两景 SLC 单对干涉：配准→干涉→滤波→解缠→LOS 形变。适合快速判读单次形变事件。",
         "min_scenes": 2, "endpoint": "/api/insar/run"},
        {"id": "sbas", "name": "SBAS 小基线集",
         "desc": "多景 SLC 构成小基线网络，最小二乘反演各期累积形变与平均速率。适合长时间序列监测。",
         "min_scenes": 3, "endpoint": "/api/insar/sbas/run"},
    ]}


class InsarSbasIn(BaseModel):
    scene_ids: list[str]
    options: dict | None = None   # t_base_max / bperp_max / closure_thr / coh_min / filter_alpha / max_side


@app.post("/api/insar/sbas/run")
def api_insar_sbas_run(p: InsarSbasIn):
    ids = [s for s in p.scene_ids if s]
    if len(ids) < 3:
        raise HTTPException(400, "SBAS 至少需要 3 景 SLC（建议 5 景以上）")
    if len(set(ids)) != len(ids):
        raise HTTPException(400, "scene_ids 存在重复场景，请去重")
    # 校验场景存在
    from .config import get_scene as _gs
    missing = [sid for sid in ids if not _gs(sid)]
    if missing:
        raise HTTPException(400, f"场景不存在：{missing[:3]}")
    opts = {k: v for k, v in (p.options or {}).items() if v is not None}
    payload = {"scene_ids": ids, "options": opts}
    task_id = create_task("insar_sbas", payload, insar_sbas_mod.run_sbas,
                          ids, opts)
    entry_id = hist.add("insar_sbas", payload, task_id=task_id)
    return {"task_id": task_id, "history_id": entry_id}


@app.get("/api/insar/sbas/report/{run_id}")
def api_insar_sbas_report(run_id: str):
    _safe_comp(run_id, "SBAS 结果标识")
    path = os.path.join(get_results_root(), run_id, "report.json")
    if not os.path.exists(path):
        raise HTTPException(404, "未找到该 SBAS 任务的报告")
    with open(path, "r", encoding="utf-8") as f:
        return {"report": _json.load(f)}


@app.get("/api/insar/sbas/series/{run_id}")
def api_insar_sbas_series(run_id: str, row: int | None = None,
                          col: int | None = None,
                          u: float | None = None, v: float | None = None):
    """逐像元形变时序：点速度图任意位置，取各期累积位移（mm）。

    坐标两种给法（前端用归一化坐标，避免预览 PNG 与栅格尺寸不一致）：
    - row / col：栅格像元行列
    - u / v：0–1 归一化位置，由栅格宽高换算成行列
    数据源是 SBAS 已落盘的多波段 displacement_timeseries.tif，只读 1×1 窗口。
    """
    _safe_comp(run_id, "SBAS 结果标识")
    base = os.path.join(get_results_root(), run_id)
    tif = os.path.join(base, "displacement_timeseries.tif")
    if not os.path.exists(tif):
        raise HTTPException(404, "该 SBAS 任务没有多期位移文件，请确认任务已完成")
    dates = []
    rep = os.path.join(base, "report.json")
    if os.path.exists(rep):
        try:
            with open(rep, "r", encoding="utf-8") as f:
                dates = _json.load(f).get("dates") or []
        except (OSError, ValueError):
            dates = []
    with rasterio.open(tif) as src:
        height, width = src.height, src.width
        if u is not None and v is not None:
            if not (0.0 <= u <= 1.0 and 0.0 <= v <= 1.0):
                raise HTTPException(400, "u/v 必须是 0–1 之间的归一化坐标")
            row = min(int(v * height), height - 1)
            col = min(int(u * width), width - 1)
        if row is None or col is None:
            raise HTTPException(400, "需提供 row/col 或 u/v 坐标")
        if not (0 <= row < height and 0 <= col < width):
            raise HTTPException(
                400, f"像元坐标超出范围：row∈[0,{height - 1}]，col∈[0,{width - 1}]")
        block = src.read(window=((row, row + 1), (col, col + 1)))[:, 0, 0].astype("float64")
        nd = src.nodata
    vals = []
    for val in block:
        if not np.isfinite(val) or (nd is not None and float(val) == float(nd)):
            vals.append(None)                      # JSON 不接受 NaN，统一给 null
        else:
            vals.append(round(float(val), 3))
    if len(dates) != len(vals):
        dates = [f"第{i + 1}期" for i in range(len(vals))]
    ok = [x for x in vals if x is not None]
    return {"row": row, "col": col, "width": width, "height": height,
            "unit": "mm", "dates": dates, "disp_mm": vals,
            "n_periods": len(vals), "valid_periods": len(ok),
            "range_mm": [min(ok), max(ok)] if ok else None}


@app.get("/api/insar/sbas/image/{run_id}/{name}")
def api_insar_sbas_image(run_id: str, name: str):
    _safe_comp(run_id, "SBAS 结果标识")
    _safe_comp(name, "SBAS 图像名")
    if not name.endswith(".png"):
        raise HTTPException(400, "仅支持 PNG 预览图")
    path = os.path.join(get_results_root(), run_id, name)
    if not os.path.exists(path):
        raise HTTPException(404, "预览图不存在")
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "no-cache"})


@app.get("/api/insar/report/{pair_id}")
def api_insar_report(pair_id: str):
    _safe_comp(pair_id, "InSAR 结果标识")
    path = os.path.join(get_results_root(), pair_id, "report.json")
    if not os.path.exists(path):
        raise HTTPException(404, "未找到该干涉对的报告")
    with open(path, "r", encoding="utf-8") as f:
        return {"report": _json.load(f)}


@app.get("/api/insar/image/{pair_id}/{name}")
def api_insar_image(pair_id: str, name: str):
    _safe_comp(pair_id, "InSAR 结果标识")
    _safe_comp(name, "InSAR 图像名")
    if not name.endswith(".png"):
        raise HTTPException(400, "仅支持 PNG 预览图")
    path = os.path.join(get_results_root(), pair_id, name)
    if not os.path.exists(path):
        raise HTTPException(404, "预览图不存在")
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "no-cache"})


# ---------------- 场景 ----------------
@app.get("/api/scenes")
def api_scenes():
    """场景列表（附带波段文件完整性标记、产品级别与预处理提示）"""
    return [scenes_with_level(s) for s in load_scenes()]


# 轻量缓存：/api/scenes 会对每景 read_meta（解析 MTL 文本），用短 TTL 进程缓存避免重复 IO
_meta_cache: dict = {}
_META_CACHE_TTL = 300
_META_CACHE_MAX = 256
_sixs_available_cache: bool | None = None


def _sixs_available() -> bool:
    """6S 可执行文件路径探测结果进程级缓存一次"""
    global _sixs_available_cache
    if _sixs_available_cache is None:
        from .indices import sixs as sixs_mod
        _sixs_available_cache = bool(sixs_mod.available())
    return _sixs_available_cache


def _read_meta_cached(scene: dict) -> dict:
    from .indices import preprocess as pp_mod
    key = (str(scene.get("scene_id") or ""), str(scene.get("root") or ""))
    bucket = int(time.time()) // _META_CACHE_TTL
    hit = _meta_cache.get(key)
    if hit and hit[0] == bucket:
        return hit[1]
    meta = pp_mod.read_meta(scene)
    if len(_meta_cache) >= _META_CACHE_MAX:
        _meta_cache.clear()
    _meta_cache[key] = (bucket, meta)
    return meta


def scenes_with_level(scene: dict) -> dict:
    """补上产品级别 L1/L2、产品名与 6S 引擎可用性（不写盘，只随接口返回）"""
    from .indices import preprocess as pp_mod
    d = dict(scene)
    if scene.get("kind") == "sar":
        # SAR 场景：只检查 SLC 文件在位，不走光学波段逻辑
        slc = (scene.get("sar") or {}).get("slc") or {}
        d["valid"] = bool(slc) and all(os.path.exists(p) for p in slc.values())
        d["level"] = "SLC"
        d["sixs_available"] = _sixs_available()
        d["pp_recommend"] = None          # SAR 不走光学预处理
        return d
    bands = scene.get("bands") or {}
    d["valid"] = bool(bands) and all(os.path.exists(p) for p in bands.values())
    try:
        meta = _read_meta_cached(scene)
        d["level"] = pp_mod.detect_level(scene, meta)
        d["pp_recommend"] = pp_mod.recommend_preprocess(
            scene, meta, sixs_available=_sixs_available())
        d["product"] = (meta.get("spacecraft") or meta.get("product_type")
                        or meta.get("level_hint") or "")
    except Exception:
        d.setdefault("level", scene.get("level") or "L2")
        d.setdefault("pp_recommend", None)
    d["sixs_available"] = _sixs_available()
    return d


@app.delete("/api/scenes/{scene_id}")
def api_delete_scene(scene_id: str):
    scene = get_scene(scene_id)
    if not scene:
        raise HTTPException(404, "场景不存在")
    remove_scene(scene_id)
    _meta_cache.clear()               # 场景删除后失效元数据缓存
    shutil.rmtree(scene["root"], ignore_errors=True)
    # 结果目录可能切换过；场景号/展示名两种目录都清理，避免残留占用空间
    names = {scene_id}
    if (scene.get("name") or "").strip() and scene["name"] != scene_id:
        names.add(scene["name"])
    for base in {get_results_root(), RESULTS_DIR}:
        for n in names:
            shutil.rmtree(os.path.join(base, n), ignore_errors=True)
    return {"ok": True}


# ---------------- 指数处理 ----------------
def _validate_index_list(v):
    """指数白名单（以 registry.ORDER 为唯一来源），统一转大写并去重"""
    if not isinstance(v, list):
        return v
    allowed = {str(x).upper() for x in registry.ORDER}
    out = []
    for item in v:
        name = str(item).upper()
        if name not in allowed:
            raise ValueError(f"不支持的指数：{item}")
        if name not in out:
            out.append(name)
    return out


class ProcessIn(BaseModel):
    scene_id: str | None = None
    scene_ids: list[str] | None = Field(None, max_length=24)
    indices: list[str] = Field(..., min_length=1, max_length=16)
    bbox: list[float] | None = Field(None, max_length=4)
    options: dict | None = None       # {"mask":.., "dilate":.., "params": {指数: {..}}}
    clip: dict | None = None          # 可选：{"aoi_id": "..."}，按边界多边形精确裁剪
    full_scene_retry: bool = False    # 整景重试：整景计算→按边界裁剪→无像元时兜底关云掩膜

    @field_validator("indices", mode="before")
    @classmethod
    def _check_indices(cls, v):
        return _validate_index_list(v)


@app.get("/api/indices")
def api_indices():
    """指数元数据（前端参数面板、分级方案、配色由此驱动）"""
    return registry.specs_payload()


# ---------------- 预处理（辐射定标 / 大气校正） ----------------
class PreprocessIn(BaseModel):
    scene_id: str | None = None
    scene_ids: list[str] | None = None
    bbox: list[float] | None = None
    options: dict | None = None


@app.post("/api/preprocess")
def api_preprocess(p: PreprocessIn):
    """跑一遍预处理，返回每波段定标/校正系数、前后统计与对比图"""
    # 预处理报告是单景的定标/校正明细：多景时明确拒绝，避免静默只处理首个
    # 让用户误以为全部完成。
    ids = [s for s in (p.scene_ids or []) if s]
    if len(ids) > 1:
        raise HTTPException(400, "预处理报告一次只支持一景，请逐个查看")
    sid = p.scene_id or next(iter(ids), None)
    if not sid:
        raise HTTPException(400, "请先在左侧勾选一个场景")
    gopts, _ = _split_options(p.options)
    try:
        return preprocess_preview(sid, tuple(p.bbox) if p.bbox else None, gopts)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"{type(e).__name__}: {e}")


@app.get("/api/preprocess/{scene_id}")
def api_preprocess_report(scene_id: str):
    """上次保存的预处理报告（没有则 report=null）"""
    _safe_comp(scene_id, "场景标识")
    return {"report": preprocess_report(scene_id)}


@app.get("/api/preprocess/image/{scene_id}")
def api_preprocess_image(scene_id: str):
    """预处理前后对比图（左：定标后　右：预处理结果）"""
    _safe_comp(scene_id, "场景标识")
    path = preprocess_image_path(scene_id)
    if not path:
        raise HTTPException(404, "预处理预览图不存在，请先运行预处理预览")
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "no-cache"})


def _split_options(options: dict | None):
    options = options or {}
    gopts = {k: v for k, v in options.items()
             if k in registry.GLOBAL_PARAMS and not isinstance(v, dict)}
    params = options.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    return gopts, params


@app.post("/api/process")
def api_process(p: ProcessIn):
    ids = [s for s in ([p.scene_id] if p.scene_id else []) + (p.scene_ids or []) if s]
    if not ids:
        raise HTTPException(400, "请先选择场景")
    seen, uniq = set(), []
    for s in ids:
        if s not in seen:
            seen.add(s)
            uniq.append(s)
    if not p.indices:
        raise HTTPException(400, "至少选择一个指数")
    gopts, params = _split_options(p.options)
    clip_ctx = _resolve_clip(p.clip)
    payload = p.model_dump()
    payload["scene_ids"] = uniq
    payload["clip"] = _clip_for_history(clip_ctx, p.clip)
    # 只留说明性参数：临时边界不落盘，历史里也不留 aoi_id/几何
    payload["clip_aoi"] = ({"name": clip_ctx.get("name"),
                            "area_km2": clip_ctx.get("area_km2"),
                            "bbox": clip_ctx.get("bbox"), "temp": True}
                           if clip_ctx else None)
    task_id = create_task("process", payload, run_indices, uniq, p.indices,
                          tuple(p.bbox) if p.bbox else None, gopts, params,
                          clip_ctx, p.full_scene_retry)
    entry_id = hist.add("process", payload, task_id=task_id)
    return {"task_id": task_id, "scenes": uniq, "indices": p.indices,
            "history_id": entry_id,
            "clip": ({"name": clip_ctx.get("name"),
                      "area_km2": clip_ctx.get("area_km2")} if clip_ctx else None)}


def _rect_clip(bbox: list, name: str = "边界矩形",
               area_km2: float | None = None) -> dict | None:
    """按外包框构造矩形裁剪上下文（临时边界已释放时用于重跑近似还原）"""
    try:
        x1, y1, x2, y2 = [float(v) for v in list(bbox)[:4]]
    except Exception:
        return None
    if not (x2 > x1 and y2 > y1):
        return None
    ring = [[x1, y1], [x2, y1], [x2, y2], [x1, y2], [x1, y1]]
    return {"name": name, "bbox": [x1, y1, x2, y2], "area_km2": area_km2,
            "geojson": {"type": "Polygon", "coordinates": [ring]},
            "all_touched": False, "approx": True}


def _clip_for_history(clip_ctx: dict | None, raw: dict | None) -> dict | None:
    """历史记录里只留边界的说明性参数（名称/面积/外包框），不存几何。
    边界本身是临时入参、不落盘，重跑时按外包矩形近似或重新上传边界。"""
    if not clip_ctx:
        return None
    return {"name": clip_ctx.get("name") or "边界文件",
            "area_km2": clip_ctx.get("area_km2"),
            "bbox": clip_ctx.get("bbox"),
            "temp": True}


@app.get("/api/results/{scene_id}")
def api_results(scene_id: str):
    out = []
    _safe_comp(scene_id, "场景标识")
    base = results_dir(scene_id)
    if os.path.isdir(base):
        for idx in sorted(os.listdir(base)):
            p = os.path.join(base, idx, "stats.json")
            if not os.path.exists(p):
                continue
            try:
                with open(p, "r", encoding="utf-8") as f:
                    it = _json.load(f)
            except Exception:
                continue
            # 结果根目录可切换，预览一律走接口，不复用历史里的静态路径
            it["preview"] = result_url(scene_id, it.get("index", idx), "preview")
            if it.get("class_preview"):
                it["class_preview"] = result_url(scene_id, it.get("index", idx), "class")
            it["out_dir"] = os.path.join(base, idx)
            out.append(it)
    return out


@app.get("/api/result-image/{scene_id}/{index_name}/{kind}")
def api_result_image(scene_id: str, index_name: str, kind: str = "preview"):
    """结果预览图（preview=着色预览，class=分级图）——跟随可配置的结果根目录"""
    suffix = {"preview": "_preview.png", "class": "_class.png"}.get(kind)
    if not suffix:
        raise HTTPException(404, "未知的图片类型")
    _safe_comp(scene_id, "场景标识")
    _safe_comp(index_name, "指数名")
    path = os.path.join(results_dir(scene_id), index_name,
                        f"{index_name}{suffix}")
    if not os.path.exists(path):
        raise HTTPException(404, "预览图不存在")
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "no-store"})


@app.get("/api/download-result/{scene_id}/{index_name}")
def api_download_result(scene_id: str, index_name: str):
    _safe_comp(scene_id, "场景标识")
    _safe_comp(index_name, "指数名")
    path = os.path.join(results_dir(scene_id), index_name, f"{index_name}.tif")
    if not os.path.exists(path):
        raise HTTPException(404, "结果不存在")
    # 导出文件名与检索到的产品名一致（Landsat 不再用旧版场景号）
    scene = get_scene(scene_id) or {}
    label = str(scene.get("name") or scene_id)
    return FileResponse(path, filename=f"{label}_{index_name}.tif")


SYM_SUFFIXES = ("_class.lyrx", "_class.qml", "_class.tif", ".clr",
                "_symbology.json")


@app.get("/api/result-file/{scene_id}/{index_name}/{fname}")
def api_result_file(scene_id: str, index_name: str, fname: str):
    """下载指数结果目录里的符号化文件（白名单后缀，防路径穿越）"""
    _safe_comp(scene_id, "场景标识")
    _safe_comp(index_name, "指数名")
    _safe_comp(fname, "文件名")
    if not fname.endswith(SYM_SUFFIXES) or fname[: len(index_name)] != index_name:
        raise HTTPException(400, "不支持的文件类型")
    path = os.path.join(results_dir(scene_id), index_name, fname)
    # 用 realpath + commonpath 约束在 index 目录内，防 junction/符号链接逃逸
    base = os.path.realpath(os.path.join(results_dir(scene_id), index_name))
    if os.path.commonpath([os.path.realpath(path), base]) != base:
        raise HTTPException(403, "只能访问结果目录内的文件")
    if not os.path.isfile(path):
        raise HTTPException(404, "文件不存在")
    media = "application/json" if fname.endswith(
        (".lyrx", ".json")) else "application/octet-stream"
    return FileResponse(path, media_type=media, filename=fname)


class RevealIn(BaseModel):
    path: str | None = None
    kind: str = "results"      # results | download


@app.post("/api/reveal")
def api_reveal(r: RevealIn):
    """在系统文件管理器中打开数据目录（仅允许数据根目录范围内）"""
    import subprocess
    import sys

    root = get_results_root() if r.kind != "download" else get_download_root()
    target = os.path.realpath(r.path or root)
    allowed = [os.path.realpath(p) for p in (root, get_results_root(),
                                             get_download_root(), DATA_DIR)]
    if not any(os.path.commonpath([target, a]) == a for a in allowed):
        raise HTTPException(403, "只能打开数据目录范围内的文件夹")
    if not os.path.isdir(target):
        raise HTTPException(404, "目录不存在")
    try:
        if sys.platform.startswith("win"):
            os.startfile(target)  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])
    except Exception as e:
        raise HTTPException(500, f"无法打开目录：{e}")
    return {"ok": True, "path": target}


@app.get("/api/summary/latest")
def api_summary_latest():
    """最近一次批处理生成的汇总 CSV（含下载链接）"""
    root = get_results_root()
    files = []
    if os.path.isdir(root):
        for n in os.listdir(root):
            if n.lower().startswith("summary_") and n.lower().endswith(".csv"):
                p = os.path.join(root, n)
                files.append((os.path.getmtime(p), p, n))
    if not files:
        return {"exists": False}
    files.sort(reverse=True)
    _, p, n = files[0]
    return {"exists": True, "name": n, "path": p,
            "url": f"/api/summary/file/{n}",
            "count": len(files)}


@app.get("/api/summary/file/{name}")
def api_summary_file(name: str):
    if not re.match(r"^summary_[\w\-.]+\.csv$", name, re.I):
        raise HTTPException(400, "文件名不合法")
    path = os.path.join(get_results_root(), name)
    if not os.path.exists(path):
        raise HTTPException(404, "汇总表不存在")
    return FileResponse(path, media_type="text/csv", filename=name)


# ---------------- 时序分析与差值 ----------------
def _baseline_fixed_params(index: str, scene_id: str) -> tuple[dict, str]:
    """从基准景已保存的结果里取出可复用的归一化区间 / 干湿边。

    返回 (params, note)。取不到时 params 为空、note 说明原因——不抛出，
    让时序分析继续用逐景模式跑完，但要把原因回报给用户。
    """
    import json as _json
    idx = str(index or "").upper()
    scene = get_scene(scene_id)
    if not scene:
        return {}, f"基准景 {scene_id} 不存在，已按逐景模式计算"
    path = os.path.join(results_base(scene), idx, "stats.json")
    if not os.path.isfile(path):
        return {}, (f"基准景 {scene_id} 尚无 {idx} 结果，请先处理该景再作基准；"
                    "本次按逐景模式计算")
    try:
        with open(path, encoding="utf-8") as f:
            meta = _json.load(f)
    except (OSError, ValueError) as e:
        return {}, f"基准景结果读取失败（{e}），本次按逐景模式计算"

    if idx == "RSEI":
        comp = meta.get("component_norm_range") or {}
        score = meta.get("score_norm_range") or meta.get("pc1_norm_range")
        order = [k for k in ("greenness", "wetness", "dryness", "heat") if k in comp]
        if not order or not score:
            return {}, "基准景结果缺少归一化区间，本次按逐景模式计算"
        return ({"norm_mode": "fixed",
                 "norm_comp_range": [comp[k] for k in order],
                 "norm_score_range": list(score)},
                f"已沿用基准景 {scene_id} 的固定区间（{len(order)} 个分量）")

    if idx == "TVDI":
        dry, wet, ndvi_r = (meta.get("dry_edge_coeff"), meta.get("wet_edge_coeff"),
                            meta.get("ndvi_range"))
        if not (dry and wet and ndvi_r):
            return {}, "基准景结果缺少干湿边系数，本次按逐景拟合"
        return ({"edge_mode": "fixed",
                 "edge_fixed": {"dry": list(dry), "wet": list(wet),
                                "ndvi": list(ndvi_r)}},
                f"已沿用基准景 {scene_id} 的固定干湿边")

    return {}, ""


class SeriesIn(BaseModel):
    scene_ids: list[str]
    index: str
    bbox: list[float] | None = None
    norm: str = "none"        # none | pif | hist（以最早一景为参考做相对辐射归一化）
    clip: dict | None = None  # 可选：{"aoi_id": "..."}，按边界多边形精确裁剪
    # 指数参数，应用到序列内每一景。做 RSEI/TVDI 跨期对比时在此传
    # norm_mode=fixed 与基准景区间（或 edge_mode=fixed），否则各景独立拉伸/拟合，
    # 曲线台阶里混入的是归一化漂移而非地表变化。
    params: dict | None = None
    baseline_scene_id: str | None = None   # 给定则自动从该景结果取基准区间/边线


@app.post("/api/timeseries")
def api_timeseries(q: SeriesIn):
    """多景同一区域指数均值序列（云像元已掩膜）

    norm 给定时，除参考景（最早一景）外，其余各景反射率先线性拉齐到参考景，
    使整条曲线处于同一辐射基准上（消除跨传感器/大气条件差异的台阶）。
    clip 给定时所有景按边界多边形精确裁剪，统计只计边界内像元。
    """
    if len(q.scene_ids) < 2:
        raise HTTPException(400, "时序分析至少需要 2 景")
    if len(q.scene_ids) > 24:
        raise HTTPException(400, "一次最多分析 24 景")
    norm = (q.norm or "none").lower()
    # 指数参数：整个序列复用同一套（固定区间/固定干湿边），否则每景独立定标
    series_params = dict(q.params or {})
    baseline_note = ""
    if q.baseline_scene_id:
        derived, baseline_note = _baseline_fixed_params(q.index, q.baseline_scene_id)
        series_params.update(derived)
    bbox = tuple(q.bbox) if q.bbox else None
    clip_ctx = _resolve_clip(q.clip)
    cb = _clip_bbox(clip_ctx)
    if cb:
        # 归一化采样等环节只接受矩形范围，先与请求 bbox 求交
        if bbox:
            x1, y1 = max(bbox[0], cb[0]), max(bbox[1], cb[1])
            x2, y2 = min(bbox[2], cb[2]), min(bbox[3], cb[3])
            if x1 >= x2 or y1 >= y2:
                raise HTTPException(400, "指定的空间范围与边界文件没有交集")
            bbox_eff = (x1, y1, x2, y2)
        else:
            bbox_eff = tuple(cb)
    else:
        bbox_eff = bbox
    ordered = []
    for sid in q.scene_ids:
        sc = get_scene(sid)
        if sc:
            ordered.append((sc.get("date") or "", sid))
    ordered.sort()
    ref = None
    ref_id = ordered[0][1] if ordered else None
    if norm in ("pif", "hist") and ref_id and q.index.upper() != "LST":
        try:
            ref = norm_mod.load_ref(get_scene(ref_id), bbox_eff)
        except Exception as e:
            # 参考景加载失败不应让整条序列失败，退回不做归一化
            logger.warning("时序参考景 %s 加载失败，跳过归一化：%s", ref_id, e)
            ref = None
    out = []
    for _, sid in ordered:
        scene = get_scene(sid)
        if not scene:
            continue
        item = {"scene_id": sid, "date": scene.get("date") or "",
                "name": scene.get("scene_id")}
        adjust = None
        if norm in ("pif", "hist") and sid != ref_id:
            item["reference"] = ref_id
            if q.index.upper() == "LST":
                item["norm_note"] = "LST 不参与反射率归一化"
            else:
                try:
                    info = (norm_mod.fit_against(ref, scene, bbox_eff, norm)
                            if ref else {})
                    adjust = norm_mod.factors(info)
                except Exception as e:
                    logger.warning("场景 %s 归一化失败，按原值统计：%s", sid, e)
                    info, adjust = {}, None
                item["norm"] = {k: v for k, v in (info or {}).items()
                                if k in ("gain_range", "bias_range", "applied",
                                         "strong", "note")}
        try:
            arr, prof = compute_array(sid, q.index, bbox_eff,
                                      series_params or None, None, adjust,
                                      clip=clip_ctx)
        except Exception as e:
            item["error"] = str(e)
            out.append(item)
            continue
        # 统计分母用边界内像元数（未裁剪时回退全幅），避免 clip 外 NoData
        # 稀释 valid_pct；并对云污染/低有效像元的景打质量标记，防止其均值
        # 混入序列造成假台阶
        total_px = prof.get("_total_px")
        st = _stats(arr)
        if total_px:
            valid_px = int(np.isfinite(arr).sum())
            st["valid_pct"] = round(min(valid_px / int(total_px), 1.0) * 100, 1)
        item["stats"] = st
        quality = {}
        if st.get("valid_pct", 100) < 40:
            quality["warning"] = f"有效像元仅 {st.get('valid_pct')}%（<40%），均值可靠性低"
        elif (prof.get("_cloud_pct") or 0) >= 50:
            quality["warning"] = f"云/无效掩膜 {prof['_cloud_pct']}%（≥50%），建议剔除该景"
        if prof.get("_downsampled"):
            quality.setdefault("note", "本次按最大像元数降采样，统计为重采样估算值")
        if quality:
            item["quality"] = quality
        out.append(item)
    if baseline_note and out:
        # 只挂在首项，避免整条序列重复同一句说明
        out[0]["baseline_note"] = baseline_note
    return out


# 大数组统计的内部降采样上限：不改变接口结构，只避免同步计算时内存峰值过高
_STATS_MAX_ELEMENTS = 20_000_000


def _sample_array(arr):
    """超大数组按步长取样（仅用于统计，输出 TIF 仍保持全分辨率）"""
    try:
        n = int(arr.size)
        if n > _STATS_MAX_ELEMENTS:
            step = max(1, int((n / _STATS_MAX_ELEMENTS) ** 0.5) + 1)
            return arr[::step, ::step]
    except Exception:
        pass
    return arr


# 差值「变好/变差」语义极性：这些指数数值升高代表退化（变差），
# 其余（NDVI/FVC/SAVI/EVI/NDWI/RSEI 及未知指数）按「越高越好」处理。
# 注意：此表只影响变好/变差的统计口径与结论文案，不改变差值 TIF 数值与发散色带。
_LOWER_IS_BETTER = {"LST", "TVDI", "BSI"}


def _change_stats(vals, th: float, index: str, nv_full: int, pxkm2: float) -> dict:
    """按指数量纲与极性统计像元级变化构成（变好/稳定/变差）。

    vals: 降采样后的有限差值数组（后期 - 前期）。
    对 higher-better 指数，vals>th 为变好；对 lower-better 指数（LST/TVDI/BSI），
    数值升高代表退化，故 vals<-th 为变好、vals>th 为变差。
    """
    lower = index.upper() in _LOWER_IS_BETTER
    imp_mask = (vals < -th) if lower else (vals > th)
    deg_mask = (vals > th) if lower else (vals < -th)
    imp_pct = round(float(imp_mask.mean()) * 100, 1)
    deg_pct = round(float(deg_mask.mean()) * 100, 1)
    return {
        "improved_pct": imp_pct,
        "degraded_pct": deg_pct,
        "stable_pct": round(100.0 - imp_pct - deg_pct, 1),
        "improved_km2": round(nv_full * pxkm2 * imp_pct / 100.0, 2),
        "degraded_km2": round(nv_full * pxkm2 * deg_pct / 100.0, 2),
        "threshold": th,
        "polarity": "lower_is_better" if lower else "higher_is_better",
    }


def _stats(arr) -> dict:
    import numpy as np
    arr = _sample_array(arr)
    valid = np.isfinite(arr)
    if not valid.any():
        return {"valid_pct": 0.0}
    v = arr[valid]
    p2, p50, p98 = np.percentile(v, [2, 50, 98])
    return {"min": round(float(v.min()), 4), "max": round(float(v.max()), 4),
            "mean": round(float(v.mean()), 4), "std": round(float(v.std()), 4),
            "p2": round(float(p2), 4), "p50": round(float(p50), 4),
            "p98": round(float(p98), 4),
            "valid_pct": round(float(valid.mean() * 100), 1)}


class DiffIn(BaseModel):
    scene_a: str
    scene_b: str
    index: str
    bbox: list[float] | None = None
    norm: str = "none"        # none | pif | hist
    clip: dict | None = None  # 可选：{"aoi_id": "..."}，按边界多边形精确裁剪


@app.post("/api/diff")
def api_diff(q: DiffIn):
    """两期指数差值图（后期 - 前期），存入结果画廊 DIFF 分组

    norm 指定时先把后期反射率线性归一化到前期基准再相减，用于抵消两期之间
    残留的大气差异、太阳高度角与传感器响应差异（避免「假变化」）。
    clip 指定时两期都按边界多边形精确裁剪后再相减，边界外为 NoData。
    """
    if q.scene_a == q.scene_b:
        raise HTTPException(400, "两期差值需要选择不同的场景")
    sa, sb = get_scene(q.scene_a), get_scene(q.scene_b)
    if not sa or not sb:
        raise HTTPException(404, "场景不存在")
    bbox = tuple(q.bbox) if q.bbox else None
    clip_ctx = _resolve_clip(q.clip)
    cb = _clip_bbox(clip_ctx)
    if cb:
        if bbox:
            x1, y1 = max(bbox[0], cb[0]), max(bbox[1], cb[1])
            x2, y2 = min(bbox[2], cb[2]), min(bbox[3], cb[3])
            if x1 >= x2 or y1 >= y2:
                raise HTTPException(400, "指定的空间范围与边界文件没有交集")
            bbox_eff = (x1, y1, x2, y2)
        else:
            bbox_eff = tuple(cb)
    else:
        bbox_eff = bbox
    try:
        diff, profile_b, ninfo = diff_pair(sa, sb, q.index, bbox_eff,
                                           norm=q.norm, clip=clip_ctx)
    except Exception as e:
        raise HTTPException(400, f"计算失败: {e}")

    index_name = f"{q.index.upper()}_DIFF"
    mode_txt = {"none": "未归一化", "pif": "伪不变特征归一化",
                "hist": "直方图匹配归一化"}.get((q.norm or "none").lower(),
                                              "未归一化")
    _lower = q.index.upper() in _LOWER_IS_BETTER
    _polarity_note = ("红色表示变好，蓝色表示变差" if _lower
                      else "红色表示变差，蓝色表示变好")
    note = f"差值 = 后期 - 前期；{_polarity_note}"
    if (q.norm or "none").lower() != "none":
        note += f"；已做{mode_txt}（参考期 {sa.get('date')}）"
    note += _clip_note(clip_ctx)
    pseudo = {"scene_id": "DIFF"}

    # 像元级变化构成（变好 / 稳定 / 变差），阈值随指数量纲调整
    th = {"LST": 1.0, "FVC": 0.05, "TVDI": 0.05}.get(q.index.upper(), 0.02)
    pxkm2 = pixel_area_km2(profile_b)
    zero_change = {"improved_pct": 0.0, "degraded_pct": 0.0, "stable_pct": 0.0,
                   "improved_km2": 0.0, "degraded_km2": 0.0, "threshold": th,
                   "polarity": "lower_is_better" if _lower else "higher_is_better"}
    try:
        nv_full = int(np.isfinite(diff).sum())
        sample = _sample_array(diff)      # 仅统计降采样，不改变输出 TIF 分辨率
        vm = np.isfinite(sample)
        nv = int(vm.sum())
        if nv and nv_full:
            change = _change_stats(sample[vm], th, q.index, nv_full, pxkm2)
        else:
            change = zero_change
    except Exception as e:
        logger.warning("差值变化统计失败，按零值返回：%s", e)
        change = zero_change

    info = save_result(pseudo, index_name, diff, profile_b,
                       extra={"index": index_name, "base_index": q.index.upper(),
                              "scene_a": q.scene_a, "scene_a_date": sa.get("date"),
                              "scene_b": q.scene_b, "scene_b_date": sb.get("date"),
                              "note": note, "normalization": ninfo, "change": change,
                              "clip": ({"name": clip_ctx.get("name"),
                                        "area_km2": clip_ctx.get("area_km2"),
                                        "bbox": clip_ctx.get("bbox"),
                                        "temp": True}
                                       if clip_ctx else None)},
                       ramp=DIVERGE_RAMP, symmetric=True)
    return info


# ---------------- 矿山环境监测专题产品 ----------------


def _mining_scope(bbox, clip):
    """矿山专题共用的范围解析：clip 优先并求交（与 timeseries 同口径）"""
    clip_ctx = _resolve_clip(clip)
    cb = _clip_bbox(clip_ctx)
    b = _intersects_bbox_tuple(bbox, cb)
    return b, clip_ctx


def _intersects_bbox_tuple(bbox, cb):
    if cb:
        if bbox:
            x1, y1 = max(bbox[0], cb[0]), max(bbox[1], cb[1])
            x2, y2 = min(bbox[2], cb[2]), min(bbox[3], cb[3])
            if x1 >= x2 or y1 >= y2:
                raise HTTPException(400, "指定的空间范围与边界文件没有交集")
            return (x1, y1, x2, y2)
        return tuple(cb)
    return tuple(bbox) if bbox else None


class MiningSeriesIn(BaseModel):
    scene_ids: list[str]
    bbox: list[float] | None = None
    clip: dict | None = None
    water_th: float = Field(0.0, ge=-0.5, le=0.8)   # 浑浊煤泥水建议 0.1~0.2
    formula: str = "mndwi"


@app.post("/api/mining/tailings-series")
def api_mining_tailings(q: MiningSeriesIn):
    """尾矿库/沉陷积水面积时序：逐景 MNDWI/NDWI 水体像元面积 + 趋势 + CSV"""
    if not q.scene_ids:
        raise HTTPException(400, "请提供场景列表")
    if len(q.scene_ids) > 24:
        raise HTTPException(400, "一次最多分析 24 景")
    bbox, clip_ctx = _mining_scope(tuple(q.bbox) if q.bbox else None, q.clip)
    try:
        out = mining.tailings_series(q.scene_ids, get_scene, bbox, clip_ctx,
                                     water_th=float(q.water_th),
                                     formula=q.formula)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"计算失败: {e}")
    out["note"] = ("水体判据 %s > %.2f；浑浊煤泥水/尾矿库建议 0.1~0.2%s"
                   % (q.formula.upper(), q.water_th, _clip_note(clip_ctx)))
    return out


class MiningBareIn(BaseModel):
    scene_id: str
    bbox: list[float] | None = None
    clip: dict | None = None
    breaks: list[float] | None = None   # 默认 [-0.1, 0.1, 0.3]


@app.post("/api/mining/bare-grade")
def api_mining_bare(q: MiningBareIn):
    """采坑/排土场 BSI 裸土分级面积表"""
    if q.breaks and (len(q.breaks) < 2 or sorted(q.breaks) != list(
            map(float, q.breaks))):
        raise HTTPException(400, "breaks 需为升序且至少 2 个断点")
    bbox, clip_ctx = _mining_scope(tuple(q.bbox) if q.bbox else None, q.clip)
    try:
        out = mining.bare_grade(q.scene_id, bbox, clip_ctx, breaks=q.breaks)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"计算失败: {e}")
    out["note"] += _clip_note(clip_ctx)
    return out


class MiningChangeIn(BaseModel):
    scene_a: str
    scene_b: str
    bbox: list[float] | None = None
    clip: dict | None = None
    th: float = Field(0.03, ge=0.005, le=0.2)
    cross_check: bool = True


@app.post("/api/mining/dump-change")
def api_mining_change(q: MiningChangeIn):
    """排土场变化/复垦改善检测：两期 BSI 差值 + NDVI 交叉验证，输出面积表"""
    bbox, clip_ctx = _mining_scope(tuple(q.bbox) if q.bbox else None, q.clip)
    try:
        out = mining.dump_change(q.scene_a, q.scene_b, bbox, clip_ctx,
                                 th=float(q.th),
                                 cross_check=bool(q.cross_check))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"计算失败: {e}")
    out["note"] += _clip_note(clip_ctx)
    return out


# ---------------- 二期：六大生态系统分类与宏观生态监测 ----------------
@app.get("/api/eco/rules")
def api_eco_rules():
    """返回类别定义、配色、决策树规则与可编辑阈值（前端规则面板）"""
    return eco.rules_payload()


class EcoClassifyIn(BaseModel):
    scene_id: str
    bbox: list[float] | None = None
    clip: dict | None = None
    rules: list[dict] | None = None       # 规则列表（None 用默认决策树）
    overrides: dict | None = None         # 阈值覆盖 {r0c0_th: 值, ...}
    gopts: dict | None = None             # 预处理/掩膜/降采样参数


@app.post("/api/eco/classify")
def api_eco_classify(q: EcoClassifyIn):
    """单景六大生态系统分类：决策树逐像元判定 → 面积统计 → 落盘"""
    bbox, clip_ctx = _mining_scope(tuple(q.bbox) if q.bbox else None, q.clip)
    try:
        out = eco.classify_scene(q.scene_id, bbox, clip_ctx, q.gopts,
                                 None, q.rules, q.overrides)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"生态分类失败: {e}")
    out["note"] = ("知识决策树分类（非样本训练）；阈值为经验值待实地标定，"
                   "已写入 meta 供跨期一致性校验" + _clip_note(clip_ctx))
    return out


class EcoGrowthIn(BaseModel):
    scene_ids: list[str]
    bbox: list[float] | None = None
    clip: dict | None = None
    base_idx: str = "NDVI"


@app.post("/api/eco/growth")
def api_eco_growth(q: EcoGrowthIn):
    """全域植被长势动态：逐景 NDVI 均值 + 区域基线距平 + Mann-Kendall 趋势"""
    if not q.scene_ids:
        raise HTTPException(400, "请提供场景列表")
    if len(q.scene_ids) > 24:
        raise HTTPException(400, "一次最多分析 24 景")
    bbox, clip_ctx = _mining_scope(tuple(q.bbox) if q.bbox else None, q.clip)

    def codes_lookup(sid):
        """尝试读取已分类结果的编码栅格作为生态掩膜（缺失则用全域）"""
        try:
            import rasterio as _rio
            p = os.path.join(results_dir(sid), "ECO", "ECO.tif")
            if os.path.exists(p):
                with _rio.open(p) as ds:
                    return ds.read(1)
        except Exception:
            pass
        return None

    try:
        lut = {}
        for sid in q.scene_ids:
            c = codes_lookup(sid)
            if c is not None:
                lut[sid] = c
        out = eco.growth_series(q.scene_ids, get_scene, lut, bbox, clip_ctx,
                                base_idx=q.base_idx)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"长势动态分析失败: {e}")
    out["note"] = "无气象数据：以全域同期 NDVI 均值为区域基线做距平；距平反映气候波动，非退化归因" + _clip_note(clip_ctx)
    return out


@app.get("/api/eco/report/{scene_id}")
def api_eco_report(scene_id: str):
    """读取某景分类落盘的 eco_meta.json（含阈值快照、类别统计、置信度）"""
    _safe_comp(scene_id, "场景标识")
    base = os.path.join(results_dir(scene_id), "ECO")
    p = os.path.join(base, "eco_meta.json")
    if not os.path.exists(p):
        raise HTTPException(404, "该场景尚无生态分类结果，请先执行分类")
    try:
        with open(p, "r", encoding="utf-8") as f:
            meta = _json.load(f)
    except Exception as e:
        raise HTTPException(400, f"读取分类报告失败: {e}")
    csv = os.path.join(base, "eco_area.csv")
    if os.path.exists(csv):
        meta["csv_url"] = f"/api/eco/file/{scene_id}/eco_area.csv"
    return meta


@app.get("/api/eco/file/{scene_id}/{fname}")
def api_eco_file(scene_id: str, fname: str):
    """下载生态分类的 CSV 报表（白名单文件名，防路径穿越）"""
    _safe_comp(scene_id, "场景标识")
    if fname not in ("eco_area.csv",):
        raise HTTPException(400, "不支持的文件")
    path = os.path.join(results_dir(scene_id), "ECO", fname)
    if not os.path.isfile(path):
        raise HTTPException(404, "文件不存在")
    return FileResponse(path, filename=fname)


# ---------------- 三期/四期：格局演变 / 城镇 / 水域 / 退化 / 耕地 ----------------
class EcoSeriesIn(BaseModel):
    scene_ids: list[str]
    strict: bool = True                   # 季相/规则不一致时拒绝出数
    classes: list[int] | None = None      # 边界变迁关注的类别（默认全部 6 类）
    connectivity: int = Field(4, ge=4, le=8)
    top_n: int = Field(6, ge=1, le=20)


def _eco_stack(q_ids: list[str], strict: bool):
    """读取多景 codes 栈，EcoAlignmentError 转 409"""
    try:
        return eco.load_codes_stack(q_ids, strict=strict)
    except eco.EcoAlignmentError as e:
        raise HTTPException(409, f"跨期一致性校验未通过: {e}")
    except Exception as e:
        raise HTTPException(400, f"读取分类结果失败: {e}")


@app.get("/api/eco/stack/quality")
def api_eco_stack_quality(scene_ids: str = "", strict: bool = True):
    """跨期预检：网格/规则/季相/传感器一致性，前端计算前先调"""
    ids = [s for s in scene_ids.split(",") if s.strip()]
    if not ids:
        raise HTTPException(400, "请提供 scene_ids（逗号分隔）")
    try:
        stack, profiles, quality = eco.load_codes_stack(ids, strict=strict)
        return {"ok": quality["level"] != "BLOCK", "quality": quality,
                "n_scenes": int(stack.shape[0]) if stack.size else 0}
    except eco.EcoAlignmentError as e:
        return {"ok": False, "quality": {"level": "BLOCK", "reasons": [str(e)],
                "warnings": [], "missing": [], "dates": []}, "n_scenes": 0}


@app.post("/api/eco/transition")
def api_eco_transition(q: EcoSeriesIn):
    """三期：跨期格局演变 + 转移矩阵 + 生态边界变迁"""
    if len(q.scene_ids) < 2:
        raise HTTPException(400, "格局演变至少需要 2 期已分类场景")
    stack, profiles, quality = _eco_stack(q.scene_ids, q.strict)
    try:
        out = eco.landscape_evolution(stack, profiles, quality,
                                      classes=q.classes, connectivity=q.connectivity,
                                      top_n=q.top_n)
    except eco.EcoAlignmentError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(400, f"格局演变分析失败: {e}")
    try:
        eco.save_analysis(q.scene_ids[0], "transition",
                          [[r["from"], r["to"], r["area_km2"]] for r in out["transition"]["top"]],
                          ["转移自", "转移到", "面积_km2"], out["summary"])
    except Exception:
        pass
    out["csv_url"] = f"/api/eco/analysis/{q.scene_ids[0]}/transition/transition.csv"
    out["note"] = "格局指标经验值待标定；尺度敏感，同分辨率同网格可比；4邻域默认"
    return out


class EcoUrbanIn(BaseModel):
    scene_ids: list[str]
    strict: bool = True
    with_green: bool = False
    bbox: list[float] | None = None
    clip: dict | None = None
    gopts: dict | None = None
    fvc_th: float = Field(0.5, ge=0, le=1)
    ndvi_th: float = Field(0.55, ge=-1, le=1)
    k: int = Field(1, ge=0, le=5)


@app.post("/api/eco/urban")
def api_eco_urban(q: EcoUrbanIn):
    """三期：城镇扩张（UEII/重心迁移）+ 形态 + 全域绿化覆盖"""
    if len(q.scene_ids) < 2:
        raise HTTPException(400, "城镇扩张至少需要 2 期已分类场景")
    stack, profiles, quality = _eco_stack(q.scene_ids, q.strict)
    fvc = ndvi = None
    if q.with_green:
        try:
            bbox, clip_ctx = _mining_scope(tuple(q.bbox) if q.bbox else None, q.clip)
            fvc, _ = compute_array(q.scene_ids[-1], "FVC", bbox, None, q.gopts, None, clip_ctx)
            ndvi, _ = compute_array(q.scene_ids[-1], "NDVI", bbox, None, q.gopts, None, clip_ctx)
        except Exception as e:
            quality.setdefault("warnings", []).append(f"绿化覆盖特征计算失败: {e}")
    try:
        out = eco.analyze_urban(
            codes_a=stack[0], codes_b=stack[-1], profiles=profiles, quality=quality,
            fvc=fvc, ndvi=ndvi,
            green_params={"k": q.k, "fvc_th": q.fvc_th, "ndvi_th": q.ndvi_th} if q.with_green else None)
    except eco.EcoAlignmentError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(400, f"城镇扩张分析失败: {e}")
    out["note"] = "城镇判据 NDVI<0.30 在干旱矿区易混裸土/排土场，阈值待标定"
    return out


@app.post("/api/eco/water")
def api_eco_water(q: EcoSeriesIn):
    """三期：水域湿地面积动态 + 水系格局 + 永久/季节水体频次"""
    stack, profiles, quality = _eco_stack(q.scene_ids, q.strict)
    try:
        out = eco.water_dynamics(stack, profiles, quality)
    except eco.EcoAlignmentError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(400, f"水域动态分析失败: {e}")
    try:
        eco.save_analysis(q.scene_ids[0], "water",
                          [[r["date"], r["area_km2"]] for r in out["records"]],
                          ["日期", "水域面积_km2"], out["summary"])
    except Exception:
        pass
    out["csv_url"] = f"/api/eco/analysis/{q.scene_ids[0]}/water/water.csv"
    out["note"] = "MNDWI/NDWI 跨传感器不可直接比；水位季节波动易误判为面积变化"
    return out


class EcoDegradationIn(BaseModel):
    scene_id: str
    indicators: list[str] = ["sand", "salt", "erosion"]
    bbox: list[float] | None = None
    clip: dict | None = None
    gopts: dict | None = None
    dem_path: str | None = None
    use_eco_mask: bool = True            # 用分类结果掩膜水体/城镇


@app.get("/api/eco/degradation/rules")
def api_eco_degradation_rules():
    return eco.degradation_payload()


@app.post("/api/eco/degradation")
def api_eco_degradation(q: EcoDegradationIn):
    """四期：沙化/盐渍化/侵蚀风险代理指标（非实测非反演）"""
    invalid = [i for i in q.indicators if i not in ("sand", "salt", "erosion")]
    if invalid:
        raise HTTPException(400, f"不支持的指标: {invalid}")
    codes = None
    if q.use_eco_mask and eco.has_codes(q.scene_id):
        codes = eco.load_codes(q.scene_id)[0]
    try:
        bbox, clip_ctx = _mining_scope(tuple(q.bbox) if q.bbox else None, q.clip)
        out = eco.assess_degradation(
            q.scene_id, indicators=q.indicators, bbox=bbox, clip=clip_ctx,
            gopts=q.gopts, dem_path=q.dem_path, codes=codes)
    except eco.EcoAlignmentError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(400, f"退化指标分析失败: {e}")
    # codes 数组不可 JSON 序列化 → 转统计与落盘
    inds = out["indicators"]
    for name, d in inds.items():
        c = d.pop("codes", None)
        if c is not None:
            try:
                eco.save_analysis(q.scene_id, f"degradation_{name}",
                                  [[x["code"], x["label"], x["area_km2"], x["pct"]] for x in d["classes"]],
                                  ["等级", "标签", "面积_km2", "占比_%"],
                                  {"boundary": d["boundary"], "sensor_mode": out["sensor_mode"]})
                d["csv_url"] = f"/api/eco/analysis/{q.scene_id}/degradation_{name}/degradation_{name}.csv"
            except Exception:
                pass
    return out


@app.post("/api/eco/farmland")
def api_eco_farmland(q: EcoSeriesIn):
    """四期：耕地范围变化 + 季相质量控制"""
    if len(q.scene_ids) < 2:
        raise HTTPException(400, "耕地变化至少需要 2 期已分类场景")
    stack, profiles, quality = _eco_stack(q.scene_ids, q.strict)
    try:
        out = eco.farmland_dynamics(stack, profiles, quality, strict=q.strict)
    except eco.EcoAlignmentError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(400, f"耕地变化分析失败: {e}")
    if out["summary"].get("rejected"):
        return out
    try:
        t = out["transitions"]
        eco.save_analysis(q.scene_ids[0], "farmland",
                          [[k, v] for k, v in t.items()],
                          ["指标", "值_km2或%"], out["summary"])
    except Exception:
        pass
    out["csv_url"] = f"/api/eco/analysis/{q.scene_ids[0]}/farmland/farmland.csv"
    out["note"] = "30m 下碎片化为相对量；耕地与草地/撂荒地混淆；季相不一致会产生假变化"
    return out


@app.post("/api/eco/fragmentation")
def api_eco_fragmentation(q: EcoSeriesIn):
    """四期：耕地碎片化序列 + FI 综合指数"""
    stack, profiles, quality = _eco_stack(q.scene_ids, q.strict)
    try:
        out = eco.fragmentation_series(stack, profiles, quality,
                                       connectivity=q.connectivity)
    except eco.EcoAlignmentError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(400, f"碎片化分析失败: {e}")
    try:
        eco.save_analysis(q.scene_ids[0], "fragmentation",
                          [[p.get("date") or i, p.get("np"), p.get("pd"),
                            p.get("ed"), p.get("div"), p.get("ai"), p.get("lsi")]
                           for i, p in enumerate(out["periods"])],
                          ["期次", "NP", "PD", "ED", "DIV", "AI", "LSI"],
                          out["index"])
    except Exception:
        pass
    out["csv_url"] = f"/api/eco/analysis/{q.scene_ids[0]}/fragmentation/fragmentation.csv"
    out["note"] = "FI 以首期为基线(=1)，越大越碎；各分项裁剪[0,2]防极值"
    return out


@app.get("/api/eco/analysis/{scene_id}/{metric}/{fname}")
def api_eco_analysis_file(scene_id: str, metric: str, fname: str):
    """下载三期/四期分析 CSV（metric + 文件名双白名单，防路径穿越）"""
    _safe_comp(scene_id, "场景标识")
    allowed = eco.METRIC_FILES
    if metric not in allowed or fname != allowed[metric]:
        raise HTTPException(400, "不支持的分析文件")
    path = os.path.join(eco.analysis_dir(scene_id, metric), fname)
    if not os.path.isfile(path):
        raise HTTPException(404, "分析文件不存在，请先执行对应分析")
    return FileResponse(path, filename=fname)


# ---------------- 五期：机器学习分类（LightGBM） ----------------
@app.get("/api/eco/ml/status")
def api_eco_ml_status():
    """ML 依赖与激活模型状态；lightgbm 缺失时 HTTP 200 返回 available=false"""
    return eco.ml_status()


class EcoMlTrainIn(BaseModel):
    scene_ids: list[str]
    source: str = "tree"                  # tree 引导 / local 本地标签
    label_path: str | None = None
    params: dict | None = None
    num_boost_round: int = Field(300, ge=10, le=5000)
    min_conf: float = Field(0.7, ge=0.35, le=1.0)
    max_per_class: int = Field(20000, ge=100, le=500000)


def _ml_train_task(scene_ids, source, label_path, params,
                   num_boost_round, min_conf, max_per_class, update):
    """任务适配器：create_task 把 update 作为末尾位置参数追加，这里转交关键字参数"""
    return eco.ml_train(scene_ids, source=source, label_path=label_path,
                        params=params, num_boost_round=num_boost_round,
                        min_conf=min_conf, max_per_class=max_per_class,
                        update=update)


@app.post("/api/eco/ml/train")
def api_eco_ml_train(q: EcoMlTrainIn):
    """异步训练伪标签 LightGBM 模型，返回 task_id（前端轮询 /api/tasks）"""
    if not q.scene_ids:
        raise HTTPException(400, "请提供至少 1 景训练场景")
    if q.source not in ("tree", "local"):
        raise HTTPException(400, "样本来源仅支持 tree / local")
    if q.source == "local" and not q.label_path:
        raise HTTPException(400, "本地标签模式需提供 label_path")
    if not eco.LGB_AVAILABLE:
        raise HTTPException(503, "lightgbm 未安装，无法训练")
    payload = q.model_dump()
    task_id = create_task(
        "eco_ml_train", payload, _ml_train_task, q.scene_ids, q.source,
        q.label_path, q.params, q.num_boost_round, q.min_conf, q.max_per_class)
    return {"task_id": task_id, "msg": "训练已提交，请轮询 /api/tasks"}


@app.get("/api/eco/ml/models")
def api_eco_ml_models():
    """已训练模型列表（版本 / 创建时间 / 样本数 / 验证精度）"""
    return {"active": (eco.ml_active_model() or {}).get("version"),
            "models": eco.ml_list_models()}


class EcoMlActivateIn(BaseModel):
    version: str


@app.post("/api/eco/ml/activate")
def api_eco_ml_activate(q: EcoMlActivateIn):
    """激活指定模型版本为推理默认"""
    _safe_comp(q.version, "模型版本")
    try:
        return eco.ml_set_active(q.version)
    except eco.ml.MLError as e:
        raise HTTPException(404, str(e))


class EcoMlPredictIn(BaseModel):
    scene_id: str
    version: str | None = None
    bbox: list[float] | None = None
    clip: dict | None = None
    gopts: dict | None = None


@app.post("/api/eco/ml/predict")
def api_eco_ml_predict(q: EcoMlPredictIn):
    """对单景执行 ML 分类，结果写 ECO_ML/ 独立目录（不覆盖决策树结果）"""
    if not eco.LGB_AVAILABLE:
        raise HTTPException(503, "lightgbm 未安装，无法推理")
    bbox, clip_ctx = _mining_scope(tuple(q.bbox) if q.bbox else None, q.clip)
    try:
        out = eco.ml_predict(q.scene_id, q.version, bbox, clip_ctx, q.gopts)
    except eco.ml.MLError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, f"ML 推理失败: {e}")
    out["note"] += _clip_note(clip_ctx)
    return out


class EcoMlCompareIn(BaseModel):
    scene_id: str
    version: str | None = None


@app.post("/api/eco/ml/compare")
def api_eco_ml_compare(q: EcoMlCompareIn):
    """决策树 vs ML 分类对比：一致性 OA/Kappa + 混淆矩阵 + 面积差"""
    try:
        return eco.ml_compare(q.scene_id, q.version)
    except eco.ml.MLError as e:
        raise HTTPException(400, str(e))
    except eco.EcoAlignmentError as e:
        raise HTTPException(409, f"决策树结果缺失或不一致: {e}")
    except Exception as e:
        raise HTTPException(400, f"对比失败: {e}")


# ---------------- 历史记录（下载 / 指数处理） ----------------
@app.get("/api/history")
def api_history(kind: str | None = None, q: str | None = None, limit: int = 120):
    """历史记录列表（含运行时进度对账）"""
    items = hist.list_entries(kind, q, limit)
    return {"items": items, "stats": hist.stats()}


@app.get("/api/history/{entry_id}")
def api_history_one(entry_id: str):
    e = hist.get(entry_id)
    if not e:
        raise HTTPException(404, "历史记录不存在")
    return e


def _safe_comp(s: str, what: str = "参数") -> str:
    """校验路径组件：拒绝目录穿越、分隔符、盘符/冒号（Windows 特有漏洞）"""
    s = str(s or "")
    if (not s or s in (".", "..")
            or any(c in s for c in ("/", "\\", "\x00", ":"))
            or any(ord(c) < 32 for c in s)):
        raise HTTPException(400, f"{what}不合法")
    return s


def _allowed_roots() -> list:
    return [os.path.abspath(p) for p in
            (get_results_root(), get_download_root(), DATA_DIR)]


@app.get("/api/history/{entry_id}/file")
def api_history_file(entry_id: str, i: int = 0):
    """下载历史记录里的产物（按序号取，避免路径穿越）"""
    e = hist.get(entry_id)
    if not e:
        raise HTTPException(404, "历史记录不存在")
    arts = e.get("artifacts") or []
    if i < 0 or i >= len(arts):
        raise HTTPException(404, "产物不存在")
    a = arts[i]
    path = os.path.realpath(a.get("path") or "")
    if a.get("kind") == "dir":
        raise HTTPException(400, "目录请用「打开目录」查看")
    # realpath 解析 junction/符号链接后再做根目录约束
    if not any(os.path.commonpath([path, os.path.realpath(r)]) == os.path.realpath(r)
               for r in _allowed_roots()):
        raise HTTPException(403, "只能下载数据目录范围内的文件")
    if not os.path.isfile(path):
        raise HTTPException(404, "文件已被移动或删除")
    return FileResponse(path, filename=os.path.basename(path))


def _rerun_download(e: dict) -> dict:
    p = e.get("params") or {}
    source, pid = p.get("source"), p.get("product_id")
    if source not in ("sentinel", "landsat") or not pid:
        return {"ok": False, "id": e["id"], "error": "记录缺少数据源或产品标识"}
    fmt = (p.get("format") or get_default_format(source)).lower()
    if fmt not in FORMATS.get(source, {}):
        fmt = get_default_format(source)
    dest = None
    if p.get("dest"):
        try:
            dest = normalize_dir(p["dest"])
        except ValueError:
            dest = None           # 原目录不可用则回落到默认目录
    fn = jobs.download_sentinel if source == "sentinel" else jobs.download_landsat
    payload = dict(p)
    payload.update({"format": fmt, "dest": dest or get_download_root()})
    args = (pid, fmt, dest) if source == "sentinel" else (pid, fmt, dest, p.get("name"))
    task_id = create_task("download", payload, fn, *args)
    hid = hist.add("download", payload, task_id=task_id, rerun_of=e["id"])
    return {"ok": True, "id": e["id"], "task_id": task_id, "history_id": hid,
            "source": source, "product_id": pid, "format": fmt}


def _rerun_process(e: dict) -> dict:
    p = e.get("params") or {}
    indices = [i.upper() for i in (p.get("indices") or [])]
    if not indices:
        return {"ok": False, "id": e["id"], "error": "记录缺少指数"}
    want = [s for s in (p.get("scene_ids") or []) if s]
    alive = [s for s in want if get_scene(s)]
    missing = [s for s in want if s not in alive]
    if not alive:
        return {"ok": False, "id": e["id"],
                "error": "原场景已不存在（可能已删除），请先重新下载影像"}
    gopts, params = _split_options(p.get("options"))
    clip_ctx, note = None, ""
    if p.get("clip"):
        try:
            clip_ctx = _resolve_clip(p["clip"])
        except HTTPException:
            # 边界是临时入参、不落盘，重跑时几何多半已释放：
            # 有外包框就按矩形近似还原，否则退回整幅处理。
            c = p["clip"] if isinstance(p["clip"], dict) else {}
            clip_ctx = _rect_clip(c.get("bbox") or [], (c.get("name") or "边界") + "（矩形近似）",
                                  c.get("area_km2"))
            note = ("原边界为临时文件（不落盘、已释放），本次按边界外包矩形近似裁剪"
                    if clip_ctx else "原边界已释放，本次按整幅处理")
    bbox = tuple(p["bbox"]) if p.get("bbox") else None
    payload = dict(p)
    payload["scene_ids"] = alive
    full_scene_retry = bool(p.get("full_scene_retry"))
    task_id = create_task("process", payload, run_indices, alive, indices,
                          bbox, gopts, params, clip_ctx, full_scene_retry)
    hid = hist.add("process", payload, task_id=task_id, rerun_of=e["id"])
    out = {"ok": True, "id": e["id"], "task_id": task_id, "history_id": hid,
           "scenes": alive, "indices": indices}
    if missing:
        out["missing"] = missing
        out["note"] = (note + "；" if note else "") + f"{len(missing)} 景已删除，已跳过"
    elif note:
        out["note"] = note
    return out


class HistoryRerunIn(BaseModel):
    ids: list[str]


@app.post("/api/history/rerun")
def api_history_rerun(r: HistoryRerunIn):
    """按历史记录重新执行（可多选）"""
    if not r.ids:
        raise HTTPException(400, "请先选择要重跑的记录")
    if len(r.ids) > 30:
        raise HTTPException(400, "一次最多重跑 30 条")
    out = []
    for eid in r.ids:
        e = hist.get(eid)
        if not e:
            out.append({"ok": False, "id": eid, "error": "记录不存在"})
            continue
        try:
            if e.get("kind") == "download":
                out.append(_rerun_download(e))
            elif e.get("kind") == "process":
                out.append(_rerun_process(e))
            else:
                out.append({"ok": False, "id": eid, "error": "不支持重跑该类型"})
        except HTTPException as ex:
            out.append({"ok": False, "id": eid, "error": str(ex.detail)})
        except Exception as ex:
            out.append({"ok": False, "id": eid, "error": f"{type(ex).__name__}: {ex}"})
    ok = sum(1 for x in out if x.get("ok"))
    return {"ok": ok > 0, "started": ok, "failed": len(out) - ok, "items": out}


@app.post("/api/history/{entry_id}/rerun")
def api_history_rerun_one(entry_id: str):
    return api_history_rerun(HistoryRerunIn(ids=[entry_id]))


class HistoryClearIn(BaseModel):
    kind: str | None = None        # download / process / None=全部


@app.post("/api/history/clear")
def api_history_clear(c: HistoryClearIn):
    return {"deleted": hist.clear(c.kind)}


@app.delete("/api/history/{entry_id}")
def api_history_delete(entry_id: str):
    n = hist.remove(entry_id)
    if not n:
        raise HTTPException(404, "历史记录不存在")
    return {"deleted": n}


# ---------------- 定时任务 ----------------
class ScheduleIn(BaseModel):
    name: str = Field("", max_length=120)
    kind: Literal["optical", "lutan", "insar"] = "optical"
    source: Literal["sentinel", "landsat"] = "sentinel"
    bbox: list[float] | None = Field(None, max_length=4)
    days: int = Field(30, ge=1, le=3650)
    max_cloud: float = Field(20, ge=0, le=100)
    min_coverage: float = Field(100, ge=0, le=100)  # 影像范围对边界的最低覆盖度 %，默认 100
    limit: int = Field(10, ge=1, le=100)
    interval_hours: int = Field(24, ge=1, le=720)
    auto_download: bool = False
    auto_indices: list[str] = Field(default_factory=list, max_length=16)
    watch_dir: str | None = None    # 陆探一号 / InSAR 监控目录
    master_id: str | None = None    # InSAR 固定主影像
    insar_opts: dict = Field(default_factory=dict)  # InSAR 处理参数
    enabled: bool = True

    @field_validator("auto_indices", mode="before")
    @classmethod
    def _check_indices(cls, v):
        return _validate_index_list(v)


@app.get("/api/schedules")
def api_schedules():
    return sched.load_schedules()


@app.post("/api/schedules")
def api_add_schedule(s: ScheduleIn):
    d = s.model_dump()
    if (d.get("kind") or "optical") == "optical":
        if not d.get("bbox") or len(d["bbox"]) != 4:
            raise HTTPException(400, "bbox 需为 [minLon, minLat, maxLon, maxLat]")
    return sched.add_schedule(d)


@app.patch("/api/schedules/{sid}")
def api_update_schedule(sid: str, patch: dict):
    # 复用 ScheduleIn 的字段约束校验 patch，避免非法 interval_hours
    # 等裸 dict 值进入调度线程后抛错停摆。
    try:
        allowed = ScheduleIn.model_fields
        unknown = set(patch) - set(allowed)
        if unknown:
            raise ValueError(f"未知字段：{sorted(unknown)}")
        checked = ScheduleIn.model_validate(
            {**ScheduleIn().model_dump(), **patch}).model_dump()
        patch = {k: checked[k] for k in patch}
    except Exception as e:
        raise HTTPException(400, f"定时任务参数不合法：{e}")
    it = sched.update_schedule(sid, patch)
    if not it:
        raise HTTPException(404, "任务不存在")
    return it


@app.delete("/api/schedules/{sid}")
def api_delete_schedule(sid: str):
    if not sched.delete_schedule(sid):
        raise HTTPException(404, "任务不存在")
    return {"ok": True}


# ---------------- 任务 ----------------
@app.get("/api/tasks")
def api_tasks():
    return list_tasks()


@app.get("/api/tasks/{task_id}")
def api_task(task_id: str):
    t = get_task(task_id)
    if not t:
        raise HTTPException(404, "任务不存在")
    return t


@app.post("/api/tasks/{task_id}/cancel")
def api_task_cancel(task_id: str):
    if not get_task(task_id):
        raise HTTPException(404, "任务不存在")
    ok = request_cancel(task_id)
    return {"ok": ok, "msg": "" if ok else "任务不在运行中，无法取消"}


@app.post("/api/tasks/{task_id}/retry")
def api_task_retry(task_id: str):
    t = get_task(task_id)
    if not t:
        raise HTTPException(404, "任务不存在")
    if t["status"] not in ("failed", "cancelled", "interrupted"):
        raise HTTPException(400, "仅失败、已取消或中断的任务可重试")
    if t.get("kind") == "insar_download":
        raise HTTPException(400, "订单链接自动下载已下线，请改用「InSAR 形变」页的产品 ZIP/目录导入")
    new_id = retry_task(task_id)
    if not new_id:
        raise HTTPException(500, "任务信息丢失，无法重试")
    if t.get("kind") in ("download", "process"):
        hist.add(t["kind"], t.get("payload") or {}, task_id=new_id,
                 retried_from=task_id)
    return {"task_id": new_id}


@app.post("/api/tasks/{task_id}/retry-full-scene")
def api_task_retry_full_scene(task_id: str):
    """整景重试：保留失败任务的场景/指数/边界，切换为整景模式重跑。

    整景模式下计算期只应用云掩膜、不并入边界掩膜，整景算完再按边界裁剪输出；
    若边界内无有效像元会自动关闭云掩膜兜底，兜底后仍无则给出确诊提示。
    """
    t = get_task(task_id)
    if not t:
        raise HTTPException(404, "任务不存在")
    if t["status"] not in ("failed", "cancelled", "interrupted"):
        raise HTTPException(400, "仅失败、已取消或中断的任务可整景重试")
    if t.get("kind") != "process":
        raise HTTPException(400, "仅指数处理任务支持整景重试")
    new_id = retry_task(task_id, full_scene_retry=True)
    if not new_id:
        raise HTTPException(500, "任务信息丢失，无法整景重试")
    payload = copy.deepcopy(t.get("payload") or {})
    payload["full_scene_retry"] = True
    hist.add("process", payload, task_id=new_id, retried_from=task_id)
    return {"task_id": new_id}


# ---------------- 任务工厂：进程重启后按 payload 重建作业（用于 retry） ----------------
def _rebuild_download(payload: dict):
    source = payload.get("source")
    pid = payload.get("product_id")
    fmt = payload.get("format") or get_default_format(source)
    dest = payload.get("dest")
    if source == "sentinel":
        return jobs.download_sentinel, (pid, fmt, dest)
    if source == "landsat":
        return jobs.download_landsat, (pid, fmt, dest, payload.get("name"))
    raise ValueError(f"不支持的下载来源：{source}")


def _rebuild_insar(payload: dict):
    return insar_mod.run_pair, (payload.get("master"), payload.get("slave"),
                                payload.get("options") or {})


def _rebuild_insar_sbas(payload: dict):
    ids = [s for s in (payload.get("scene_ids") or []) if s]
    if len(ids) < 3:
        raise ValueError("SBAS 任务参数不足，无法重建")
    return insar_sbas_mod.run_sbas, (ids, payload.get("options") or {})


def _rebuild_process(payload: dict):
    ids = [s for s in (payload.get("scene_ids") or []) if s]
    indices = [i for i in (payload.get("indices") or []) if i]
    if not ids or not indices:
        raise ValueError("任务参数不足，无法重建指数处理")
    gopts, params = _split_options(payload.get("options"))
    bbox = tuple(payload["bbox"]) if payload.get("bbox") else None
    clip = None
    if payload.get("clip"):
        try:
            clip = _resolve_clip(payload["clip"])
        except Exception:
            clip = None            # 临时边界重启后已释放，退回整幅处理
    full_scene_retry = bool(payload.get("full_scene_retry"))
    return run_indices, (ids, indices, bbox, gopts, params, clip,
                         full_scene_retry)


def _rebuild_ml(payload: dict):
    return _ml_train_task, (payload.get("scene_ids"), payload.get("source"),
                            payload.get("label_path"), payload.get("params"),
                            payload.get("num_boost_round", 300),
                            payload.get("min_conf", 0.7),
                            payload.get("max_per_class", 20000))


# ---------------- 建筑物识别（SAM 出几何 + 光谱出语义 → Shapefile） ----------------
class BuildingsIn(BaseModel):
    scene_id: str | None = None
    scene_ids: list[str] | None = None
    bbox: list[float] | None = Field(None, max_length=4)
    options: dict | None = None       # 全局读取选项（掩膜等）
    params: dict | None = None        # 提取参数，见 /api/buildings/params
    clip: dict | None = None          # 可选：按边界多边形裁剪


@app.get("/api/buildings/params")
def api_buildings_params():
    """提取参数默认值、分辨率门槛与 SHP 字段表（前端面板由此驱动）"""
    return buildings.params_payload()


# ---------------- 单文件多波段影像导入（GF-2 PMS / 无人机正射） ----------------
# 为什么不让用户去「检索下载」页走既有上传：那条通道要求「一波段一文件」且靠
# 文件名推断波段，而多波段 GeoTIFF 的文件名里没有任何波段标记，必然注册失败。
def _import_tmp_root() -> str:
    from .config import DATA_DIR
    p = os.path.join(DATA_DIR, "_import_tmp")
    os.makedirs(p, exist_ok=True)
    return p


def _token_dir(token: str) -> str:
    if not re.match(r"^[0-9a-f]{16,64}$", token or ""):
        raise HTTPException(400, "上传标识不合法")
    p = os.path.join(_import_tmp_root(), token)
    if not os.path.isdir(p):
        raise HTTPException(404, "上传已过期，请重新选择影像")
    return p


def _purge_import_tmp(days: int = 7) -> None:
    """清理过期上传缓存，避免大影像长期占盘"""
    root = _import_tmp_root()
    cutoff = time.time() - days * 86400
    for name in os.listdir(root):
        d = os.path.join(root, name)
        try:
            if os.path.isdir(d) and os.path.getmtime(d) < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            continue


@app.post("/api/buildings/probe-tif")
async def api_buildings_probe_tif(file: UploadFile = File(...)):
    """上传多波段影像并探测波段：先让用户确认波段顺序，再正式导入。

    不做「直接导入」是因为波段顺序猜错会让红蓝互换、NDVI 完全失真，
    而单文件动辄上 GB，重新上传代价太高 —— 所以先落临时目录换 token，
    用户确认顺序后用同一 token 导入，无需二次上传。
    """
    name = os.path.basename(file.filename or "")
    if not name.lower().endswith((".tif", ".tiff")):
        raise HTTPException(400, f"{name} 不是 TIF 文件，仅支持 .tif/.tiff")
    _purge_import_tmp()
    token = secrets.token_hex(16)
    d = os.path.join(_import_tmp_root(), token)
    os.makedirs(d, exist_ok=True)
    src = os.path.join(d, "src.tif")
    try:
        with open(src, "wb") as fout:
            while chunk := await file.read(16 * 1024 * 1024):
                fout.write(chunk)
        info = importer.probe(src)
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(400, f"{name} 读取失败：{e}")
    return {"token": token, "filename": name, "probe": info}


class BuildingsImportIn(BaseModel):
    token: str
    band_order: str | None = None      # bgrn / rgb / rgba / bgr / nrg
    name: str | None = None
    date: str | None = None
    scene_id: str | None = None


@app.post("/api/buildings/import-tif")
def api_buildings_import_tif(p: BuildingsImportIn):
    """按指定波段顺序把临时上传的影像拆波段并注册为场景"""
    d = _token_dir(p.token)
    src = os.path.join(d, "src.tif")
    if not os.path.isfile(src):
        raise HTTPException(404, "上传已过期，请重新选择影像")
    if p.scene_id:
        _safe_comp(p.scene_id, "场景标识")
    try:
        res = importer.import_tif(
            src, name=p.name or "imported.tif", band_order=p.band_order,
            date=p.date, scene_id=p.scene_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"导入失败：{e}")
    res["preview_url"] = (f"/api/buildings/preview/{res['scene_id']}"
                          if res.get("preview") else None)
    return res


@app.get("/api/buildings/preview/{scene_id}")
def api_buildings_preview(scene_id: str):
    """真彩色预览：波段顺序选错时，用户看一眼颜色就能发现"""
    _safe_comp(scene_id, "场景标识")
    from .config import UPLOAD_DIR
    p = os.path.join(UPLOAD_DIR, scene_id, "preview_rgb.png")
    if not os.path.isfile(p):
        raise HTTPException(404, "该场景没有导入预览图")
    return FileResponse(p, media_type="image/png")


@app.get("/api/buildings/scene-info/{scene_id}")
def api_buildings_scene_info(scene_id: str):
    """单景地面分辨率预检：让用户在提交前就知道这景能不能出单体建筑"""
    _safe_comp(scene_id, "场景标识")
    try:
        return buildings.scene_resolution(scene_id)
    except RuntimeError as e:
        raise HTTPException(404, str(e))


@app.post("/api/buildings/extract")
def api_buildings_extract(p: BuildingsIn):
    """提交建筑提取任务：CPU 上按块跑 SAM，耗时随框选范围线性增长"""
    ids = [s for s in ([p.scene_id] if p.scene_id else []) + (p.scene_ids or []) if s]
    if not ids:
        raise HTTPException(400, "请先选择一个场景")
    if len(set(ids)) > 1:
        # 建筑成果是单景矢量，多景同时跑会产出互相覆盖的同名 SHP
        raise HTTPException(400, "建筑提取一次只支持一景，请逐个场景执行")
    sid = ids[0]
    if not get_scene(sid):
        raise HTTPException(404, "场景不存在或已被删除")
    gopts, _ = _split_options(p.options)
    clip_ctx = _resolve_clip(p.clip)
    params = buildings.clean_params(p.params)
    # 提交前先用原始分辨率拦一道：分辨率不足时任务注定失败，没必要占一个
    # 任务位并往历史里塞一条失败记录。任务内还有一道同样的守卫（防降采样）。
    pre = buildings.scene_resolution(sid)
    if pre.get("quality") == "coarse" and not params["allow_coarse"]:
        raise HTTPException(400, pre["message"])
    payload = {"scene_ids": [sid], "bbox": p.bbox, "options": p.options,
               "params": params, "clip": _clip_for_history(clip_ctx, p.clip)}
    task_id = create_task("buildings", payload, buildings.run_buildings, sid,
                          tuple(p.bbox) if p.bbox else None, gopts, params, clip_ctx)
    entry_id = hist.add("buildings", payload, task_id=task_id)
    return {"task_id": task_id, "scene_id": sid, "params": params,
            "history_id": entry_id}


@app.get("/api/buildings/result/{scene_id}")
def api_buildings_result(scene_id: str):
    """上次提取结果（含 GeoJSON 要素，供地图直接叠加）"""
    _safe_comp(scene_id, "场景标识")
    scene = get_scene(scene_id)
    if not scene:
        raise HTTPException(404, "场景不存在")
    d = os.path.join(results_base(scene), "BUILDINGS")
    rj = os.path.join(d, "buildings.json")
    gj = os.path.join(d, "buildings.geojson")
    if not os.path.exists(rj):
        return {"result": None}
    with open(rj, encoding="utf-8") as f:
        info = _json.load(f)
    feats = []
    if os.path.exists(gj):
        try:
            with open(gj, encoding="utf-8") as f:
                feats = (_json.load(f) or {}).get("features") or []
        except Exception:
            feats = []
    info["features"] = feats
    return {"result": info}


@app.get("/api/buildings/download/{scene_id}")
def api_buildings_download(scene_id: str):
    """下载 SHP 包（shp/shx/dbf/prj/cpg + geojson）"""
    _safe_comp(scene_id, "场景标识")
    scene = get_scene(scene_id)
    if not scene:
        raise HTTPException(404, "场景不存在")
    zp = os.path.join(results_base(scene), "BUILDINGS", "buildings.zip")
    if not os.path.exists(zp):
        raise HTTPException(404, "还没有提取结果，请先执行一次建筑提取")
    stem = re.sub(r"[^\w.\-]+", "_", str(scene.get("name") or scene_id))[:48]
    return FileResponse(zp, media_type="application/zip",
                        filename=f"buildings_{stem}.zip")


def _rebuild_buildings(payload: dict):
    ids = [s for s in (payload.get("scene_ids") or []) if s]
    if not ids:
        raise ValueError("任务参数不足，无法重建建筑提取")
    gopts, _ = _split_options(payload.get("options"))
    params = buildings.clean_params(payload.get("params"))
    bbox = tuple(payload["bbox"]) if payload.get("bbox") else None
    clip = None
    if payload.get("clip"):
        try:
            clip = _resolve_clip(payload["clip"])
        except Exception:
            clip = None
    return buildings.run_buildings, (ids[0], bbox, gopts, params, clip)


for _kind, _factory in (("download", _rebuild_download),
                        ("insar", _rebuild_insar),
                        ("insar_sbas", _rebuild_insar_sbas),
                        ("process", _rebuild_process),
                        ("buildings", _rebuild_buildings),
                        ("eco_ml_train", _rebuild_ml)):
    register_task_factory(_kind, _factory)


# ---------------- 静态资源（必须最后注册，避免拦截 API 路由） ----------------
# 安全：不再挂载 data 目录（其中 credentials.json 含明文凭据，任何人都可下载）
app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
