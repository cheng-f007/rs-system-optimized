"""Landsat 8/9 C2 L2 检索与下载（USGS M2M 主通道 + Planetary Computer 备用通道）

主通道：USGS M2M API（需在 ERS 申请 MACHINE 权限，否则下载接口 403）
备用通道：Microsoft Planetary Computer 的 usgs-landsat 镜像（匿名可访问，
         不依赖 USGS 账号，只要 STAC 能查到场景即可下载 GeoTIFF 单文件）

下载格式（fmt）：
  bands —— 仅保留指数计算所需波段（SR_B2-7 / ST_B10 / QA_PIXEL），占用空间最小
  full  —— 保留产品全部文件（M2M 为官方压缩包，备用通道为全部资产文件）
"""
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests

from ..config import FORMATS, get_download_root, load_credentials
from ..indexer import _match, register_scene
from ..tasks import TaskCancelled
from .archive import extract_archive

API = "https://m2m.cr.usgs.gov/api/api/json/stable"
# Landsat 8-9 OLI/TIRS Collection 2：L2 地表反射率 / L1 表观反射率（TOA）
DATASET_L2 = "landsat_ot_c2_l2"
DATASET_L1 = "landsat_ot_c2_l1"
DATASET = DATASET_L2            # 兼容旧代码
# M2M 限速状态全局共享：原实现用实例级 _last_call，每次新建 client 归零，
# 且 login/search/logout 各自 sleep 1.6s（单次检索固定多花 ~4.8s）。改为模块级
# 全局限速 + api_key 复用后，一次检索只需 1 次限流、1 次网络往返。
_RATE_LOCK = threading.Lock()
_M2M_RATE = {"last": 0.0}
_M2M_KEY = {"key": None, "exp": 0.0, "token": None}   # 全局登录态，绑定 token 便于凭据变更时失效
_M2M_KEY_TTL = 7200.0          # M2M api_key 官方约 2 小时有效，留 60s 安全边界
# 精简模式仍保留的辅助文件后缀（元数据 / 校验文件）
_KEEP_SUFFIX = (".mtl.txt", ".mtl.xml", ".xml", ".json", ".txt", ".md5", ".jpg", ".jpeg")

# ---------------- 备用通道：Microsoft Planetary Computer ----------------
PC_STAC = "https://planetarycomputer.microsoft.com/api/stac/v1"
PC_SAS = "https://planetarycomputer.microsoft.com/api/sas/v1/token"
PC_COLLECTION_L2 = "landsat-c2-l2"   # 对应 blob 容器 usgs-landsat
PC_COLLECTION_L1 = "landsat-c2-l1"
PC_COLLECTION = PC_COLLECTION_L2     # 兼容旧代码

# 产品名做目录名前的白名单：产品名来自请求参数，必须先净化再拼路径，
# 否则 "../" 可导致写到下载根目录之外。
_DIR_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")


def _safe_dir_name(name: str | None, fallback: str | None) -> str:
    """把产品名净化成安全的目录/文件名；非法时回退到 entity_id"""
    for cand in ((name or "").strip(), (fallback or "").strip()):
        cand = os.path.basename(cand.replace("\\", "/"))
        if cand and cand not in (".", "..") and _DIR_NAME_RE.match(cand):
            return cand
    return "landsat_scene"


def is_l1(name_or_level: str | None) -> bool:
    """判断是 L1（TOA）还是 L2（地表反射率）：接受 'L1'/'L1TP' 或产品名"""
    s = str(name_or_level or "").upper()
    if s in ("L1", "L1TP", "L1GS"):
        return True
    return bool(re.search(r"_L1[A-Z]{2}_", s)) or s.startswith("L1")


def dataset_of(name_or_level: str | None) -> str:
    return DATASET_L1 if is_l1(name_or_level) else DATASET_L2


def pc_collection_of(name_or_level: str | None) -> str:
    return PC_COLLECTION_L1 if is_l1(name_or_level) else PC_COLLECTION_L2


# ---------------- 快视图代理（绕开 USGS LandsatLook 强制登录） ----------------
# USGS M2M 检索返回的 thumbnailPath / browsePath 指向 landsatlook.usgs.gov，
# 该域名现已强制 302 跳转到 ERS 登录页，浏览器 <img> 匿名访问只会拿到登录 HTML，
# 表现为检索结果「图册」裂图、地图叠加预览失败。这里改用 Planetary Computer 的
# 匿名 preview.png 接口（assets=red/green/blue，服务端生成真彩色预览），本地做内存缓存。
PC_PREVIEW = "https://planetarycomputer.microsoft.com/api/data/v1/item/preview.png"
# {(pc_item_id, size): jpeg_bytes}，按尺寸分开缓存。用 OrderedDict 实现 LRU：
# 旧的「满了就 clear()」会让整批缩略图集体回源，撞上 PC 3.6MB 原图导致图册再次变慢；
# 改为淘汰最久未用的一条，只让单景回源。
_qk_cache: "OrderedDict[tuple, bytes]" = OrderedDict()
_QK_MAX = 256                 # 最多缓存 256 景（按 size 计）
_qk_lock = threading.Lock()   # 保护缓存读写的全局锁
_qk_inflight: dict = {}       # {key: Lock}，singleflight：同一景并发只放行一个回源请求
# 缩略图：让 PC 服务端直接 width=256 缩放，避免下载 3.6MB 原图（实测 4.2s→2.1s）
_QK_THUMB_WIDTH = 256


def pc_item_id(product_name: str | None) -> str:
    """完整产品名 -> Planetary Computer item id（去掉处理日期段）。

    LC09_L2SP_127034_20261128_20261130_02_T1 -> LC09_L2SP_127034_20261128_02_T1
    PC 的 item id 省略了处理日期段；若传入的已是短 id 则原样返回。
    """
    name = (product_name or "").strip()
    m = _PC_ID_RE.match(name.upper())
    if m:
        # group(1..4) = 卫星/级别/路径/行, group(6)=tier段前(02), group(7)=T1/T2
        # 标准 PC id 形如 LC09_L2SP_127034_20261128_02_T1（无处理日期 group(5)）
        return "_".join((m.group(1), m.group(2), m.group(3),
                         m.group(4), m.group(6), m.group(7)))
    return name


def _compress_quicklook(png_bytes: bytes, max_side: int = 1024,
                        quality: int = 82) -> bytes:
    """把 PC 原始 preview.png（约 3.6MB）压成小尺寸 JPEG，显著降低图册加载负担。

    Pillow 不可用时静默回退原图，保证功能可用。
    """
    try:
        from io import BytesIO
        from PIL import Image
        img = Image.open(BytesIO(png_bytes)).convert("RGB")
        img.thumbnail((max_side, max_side), Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        out = buf.getvalue()
        return out if 0 < len(out) < len(png_bytes) else png_bytes
    except Exception:
        return png_bytes


def _quicklook_candidates(product_name: str | None) -> list[tuple[str, str]]:
    """生成 (collection, item_id) 候选组合，按命中概率排序。

    PC 对 L8/9 只镜像 L2（landsat-c2-l2），其 item id 用 L2SP/L2SR 级别段；
    M2M 主通道检索到 L1（L1TP）时，需把级别段换成 L2SP 才能命中同一景的快视图。
    """
    name = (product_name or "").strip()
    out = []

    def add(coll, pid):
        pair = (coll, pid)
        if pid and pair not in out:
            out.append(pair)

    m = _PC_ID_RE.match(name.upper())
    if m:
        sat, lvl, path, row, proc, seg, tier = (m.group(i) for i in range(1, 8))
        # 去掉处理日期的标准 id（PC 通用格式）
        base = "_".join((sat, lvl, path, row, seg, tier))
        if lvl.startswith("L1"):
            # PC 对 L8/9 只镜像 L2：L1 场景直接用 L2SP/L2SR 级别段命中同一景的真彩色预览。
            # 不再先用 L1 id 去试 l2/l1 集合（对 L8/9 必然 404，白跑两次网络往返）。
            for l2lvl in ("L2SP", "L2SR"):
                add("landsat-c2-l2",
                    "_".join((sat, l2lvl, path, row, seg, tier)))
            # 兜底：L1-5 老 MSS 场景确实在 landsat-c2-l1 集合里
            add(pc_collection_of(name), base)
        else:
            add("landsat-c2-l2", base)
            add(pc_collection_of(name), base)
    else:
        add(pc_collection_of(name), name)
    return out


def _quicklook_from_pc(product_name, pid, size, timeout):
    """真正回源 Planetary Computer，返回压缩后的 JPEG（不含缓存逻辑）。"""
    params_base = {"collection": None, "item": None,
                   "assets": ["red", "green", "blue"]}
    if size == "thumb":
        params_base["width"] = _QK_THUMB_WIDTH
    candidates = _quicklook_candidates(product_name)
    last = None
    s = _pc_session()
    try:
        for coll, item in candidates:
            try:
                params = dict(params_base, collection=coll, item=item)
                r = s.get(PC_PREVIEW, params=params, timeout=timeout)
                if r.status_code != 200:
                    last = RuntimeError(f"{item} → HTTP {r.status_code}")
                    continue
                data = r.content
                if not data or len(data) < 100:
                    last = RuntimeError(f"{item} → 空图")
                    continue
                # 缩略图 PC 已缩到 256px，本地再压成小 JPEG（221KB→约4KB）；
                # 大图本地压到 1024px（3.6MB→约62KB）。
                return _compress_quicklook(
                    data, max_side=_QK_THUMB_WIDTH if size == "thumb" else 1024)
            except Exception as e:
                last = e
                continue
    finally:
        s.close()
    raise RuntimeError(f"PC 无该景快视图（{pid}）：{last}")


def fetch_quicklook(product_name: str | None, timeout: int = 90,
                    size: str = "full") -> bytes:
    """取 Landsat 真彩色快视图（JPEG）。

    via Planetary Computer 匿名 preview，绝不让浏览器直连会跳登录的 landsatlook。
    - size="thumb"：让 PC 服务端 width=256 缩放后返回（约 220KB / 2s），用于图册列表；
    - size="full" ：下载原图后本地压到 1024px（约 62KB，但传输 3.6MB / 4s），用于灯箱/地图。

    缓存策略：LRU 逐条淘汰（不再「满了全清」导致集体回源）+ singleflight
    （同一景并发只放行一个回源，其余等待复用），避免图册多景并发时把线程池打满。
    """
    pid = pc_item_id(product_name)
    if not pid:
        raise RuntimeError("缺少产品名，无法获取快视图")
    key = (pid, size)
    with _qk_lock:
        cached = _qk_cache.get(key)
        if cached is not None:
            _qk_cache.move_to_end(key)       # LRU：命中即置为最近使用
            return cached
        inflight = _qk_inflight.get(key)
        if inflight is None:
            inflight = threading.Lock()
            _qk_inflight[key] = inflight
    try:
        with inflight:
            # 等待锁期间可能已被另一个线程填充，二次检查避免重复回源
            with _qk_lock:
                cached = _qk_cache.get(key)
                if cached is not None:
                    _qk_cache.move_to_end(key)
                    return cached
            data = _quicklook_from_pc(product_name, pid, size, timeout)
            with _qk_lock:
                while len(_qk_cache) >= _QK_MAX * 2:
                    _qk_cache.popitem(last=False)   # 淘汰最久未用的一条，而非全清
                _qk_cache[key] = data
            return data
    finally:
        with _qk_lock:
            if _qk_inflight.get(key) is inflight:
                del _qk_inflight[key]


# 精简模式需要的 STAC 资产（键名 -> 文件名里的波段由服务端决定）
PC_BANDS = ("blue", "green", "red", "nir08", "swir16", "swir22",
            "lwir11", "qa_pixel", "mtl.txt")
PC_SKIP = ("rendered_preview", "tilejson", "tilejson_metadata")
# USGS entityId 形如 LC08_L2SP_044034_20211203_20211210_02_T1（含处理日期），
# 而 Planetary Computer 的 item id 通常省略处理日期：LC08_L2SP_044034_20211203_02_T1
_PC_ID_RE = re.compile(r"^(L[A-Z]\d{2})_(L[12]\w{2})_(\d{6})_(\d{8})_(\d{8})_(\d{2})_(\w+)$")
_pc_token_cache = {"token": None, "exp": 0.0, "collection": None}


def day_span(start: str, end: str) -> str:
    """把用户选的「起止日期」转成 STAC 的闭区间时间窗。

    STAC 的 datetime 区间是**前闭后开**：`2026-09-01/2026-09-05` 只覆盖到
    09-05T00:00:00Z，当天的影像全部被排除，起止同一天更是直接查不到。
    这里统一右端取 end 的次日 00:00:00Z，保证「结束日期」当天完整包含。
    （USGS M2M 的 acquisitionFilter 本身两端都含，不需要转换。）
    """
    start = (start or "").strip()[:10]
    end = (end or "").strip()[:10]
    try:
        nxt = (datetime.strptime(end, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    except Exception:
        nxt = end
    return f"{start}T00:00:00Z/{nxt}T00:00:00Z"


def _m2m_throttle():
    """全局限速（约 40 次/分钟），跨 client 实例共享最小间隔。"""
    with _RATE_LOCK:
        wait = 1.6 - (time.time() - _M2M_RATE["last"])
        if wait > 0:
            time.sleep(wait)
        _M2M_RATE["last"] = time.time()


class M2MClient:
    def __init__(self, update=None):
        self.update = update or (lambda p, m="": None)
        self.api_key = None

    def _call(self, endpoint: str, payload: dict, retries: int = 3,
              timeout: int = 45):
        # 检索类请求超时从 180s 降到 45s：USGS 偶发卡顿时能快速失败切备用通道，
        # 不再出现「挂 9 分钟才走备用」。下载/打包类调用仍可显式传大 timeout。
        _m2m_throttle()
        url = f"{API}/{endpoint}"
        headers = {"X-Auth-Token": self.api_key} if self.api_key else {}
        for attempt in range(retries):
            r = requests.post(url, json=payload, timeout=timeout, headers=headers)
            if r.status_code in (429, 503) and attempt < retries - 1:
                time.sleep(3 * (attempt + 1))   # 原 10/20s 退避过长，缩短到 3/6s
                continue
            r.raise_for_status()
            data = r.json()
            if data.get("errorCode") is not None:
                msg = data.get("errorMessage") or data.get("error")
                if "rate limit" in str(msg).lower() and attempt < retries - 1:
                    time.sleep(5)                # 原 15s 缩短
                    continue
                raise RuntimeError(f"M2M {endpoint} 错误: {msg}")
            return data.get("data")
        raise RuntimeError(f"M2M {endpoint} 多次重试失败")

    def _call_checked(self, endpoint: str, payload: dict, timeout: int = 45):
        """带详细错误体的调用（用于排查 4xx）"""
        _m2m_throttle()
        headers = {"X-Auth-Token": self.api_key} if self.api_key else {}
        r = requests.post(f"{API}/{endpoint}", json=payload, timeout=timeout, headers=headers)
        if r.status_code >= 400:
            if r.status_code == 403:
                raise RuntimeError(
                    "M2M 下载权限未开通（HTTP 403）：USGS 要求在账号中单独申请 Machine-to-Machine "
                    "访问权限后才能调用下载类接口（检索不受影响）。请登录 "
                    "https://ers.cr.usgs.gov/ → Access Request 页面提交 MACHINE 类型访问申请，"
                    "或发邮件联系 custserv@usgs.gov，获批后重试即可")
            raise RuntimeError(f"M2M {endpoint} HTTP {r.status_code}: {r.text[:300]}")
        return r.json().get("data")

    def login(self):
        creds = load_credentials()
        user = creds.get("landsat_username")
        token = creds.get("landsat_token")
        if not user or not token:
            raise RuntimeError("未配置 Landsat(M2M) 账号，请先在设置页填写用户名和 M2M Token")
        now = time.time()
        # 全局登录态复用：同一 token 在 TTL 内不再重复 login（登录本身也吃限速），
        # 单次检索由 login+search+logout 三次限流调用降为 search 一次。
        with _RATE_LOCK:
            cached = (_M2M_KEY["key"] if _M2M_KEY["token"] == token
                      and now < _M2M_KEY["exp"] else None)
        if cached:
            self.api_key = cached
            self.update(0.02, "复用 USGS M2M 登录态…")
            return
        self.update(0.02, "正在登录 USGS M2M…")
        # 2024 年后 M2M 登录端点为 login-token，凭据为 ERS 用户名 + 应用 Token
        data = self._call("login-token", {"username": user, "token": token})
        self.api_key = data
        with _RATE_LOCK:
            _M2M_KEY.update(key=data, exp=now + _M2M_KEY_TTL, token=token)

    def logout(self):
        # 不清全局缓存：api_key 在 TTL 内供后续检索复用，同时省掉一次 logout 限流往返。
        # 仅在凭据变更时由 login 依据 token 比对自然失效。
        self.api_key = None

    def search(self, bbox, start, end, max_cloud=20.0, limit=50,
               level="L2") -> list:
        x1, y1, x2, y2 = bbox
        payload = {
            "datasetName": dataset_of(level),
            "maxResults": int(limit),
            "startingNumber": 1,
            "sceneFilter": {
                "spatialFilter": {
                    "filterType": "mbr",
                    "lowerLeft": {"latitude": y1, "longitude": x1},
                    "upperRight": {"latitude": y2, "longitude": x2},
                },
                "acquisitionFilter": {"start": start, "end": end},
                "cloudCoverFilter": {"min": 0, "max": float(max_cloud),
                                     "includeUnknown": False},
            },
        }
        self.update(0.3, "正在检索 Landsat 场景…")
        data = self._call("scene-search", payload)
        items = []
        for s in data.get("results", []):
            disp = s.get("displayId", "")
            date = ""
            m = re.search(r"_(\d{8})_", disp)
            if m:
                d = m.group(1)
                date = f"{d[:4]}-{d[4:6]}-{d[6:]}"
            bounds = s.get("spatialBounds") or {}
            sb = None
            footprint = None
            if bounds.get("coordinates"):
                xs, ys = [], []
                for ring in bounds["coordinates"]:
                    for c in ring:
                        xs.append(c[0]); ys.append(c[1])
                if xs:
                    sb = {"west": min(xs), "south": min(ys),
                          "east": max(xs), "north": max(ys)}
                # M2M 的 spatialBounds 就是景 footprint 外环（多边形）
                outer = bounds["coordinates"]
                if (isinstance(outer, list) and outer and
                        isinstance(outer[0][0], (list, tuple))):
                    footprint = {"type": "Polygon", "coordinates": outer}
            browse = browse_full = None
            for b in (s.get("browse") or []):
                if b.get("thumbnailPath"):
                    browse = b["thumbnailPath"]
                if b.get("browsePath"):
                    browse_full = b["browsePath"]  # rrb 大图（约126KB，用于地图叠加）
            items.append({
                "id": s.get("entityId"),
                "name": disp,
                "product_id": disp,      # 备用通道按产品名定位同一个场景
                "date": date,
                "cloud": round(s["cloudCover"], 2) if s.get("cloudCover") is not None else None,
                "size": None,
                "source": "landsat",
                "browse": browse,        # LandsatLook 官方缩略图（匿名可访问）
                "browse_full": browse_full,  # 高分辨率快视图（地图叠加预览用）
                "bounds": sb,
                "footprint": footprint,
            })
        return items

    def _download_one(self, entity_id, update, p0, p1, root, name=None,
                      dataset: str | None = None):
        self.update(p0, f"查询下载选项 {entity_id} …")
        # M2M 的 entityId（LC08...LGN00）不含产品级别，级别只能从产品名判断
        dataset = dataset or dataset_of(name or entity_id)
        opts = self._call_checked("download-options",
                                  {"datasetName": dataset, "entityIds": [entity_id]},
                                  timeout=90)
        # M2M download-options 的 data 可能是字典（含 downloads 键），
        # 也可能直接是选项列表（每项含 available/id）——两种都兼容
        if isinstance(opts, list):
            downloads = [d for d in opts if isinstance(d, dict)]
        elif isinstance(opts, dict):
            downloads = [d for d in (opts.get("downloads") or [])
                         if isinstance(d, dict)]
        else:
            downloads = []
        product_id = None
        for d in downloads:
            if d.get("available"):
                # 优先完整 GeoTIFF 整包（Product Bundle），其次单个波段文件产品
                if d.get("downloadSystem") == "ls_zip" or "Bundle" in str(d.get("productName") or ""):
                    product_id = d.get("id")
                    break
                product_id = product_id or d.get("id")
        if not product_id:
            raise RuntimeError(f"场景 {entity_id} 无可用下载（可能需在 EarthExplorer 手动确认数据协议）")
        # M2M 现行格式：downloads 列表（每项 entityId+productId）。
        # 旧格式 entityIds+products 会被静默忽略（返回全空且不报错）
        label = f"rs-system-{int(time.time())}"
        req = self._call("download-request", {
            "downloads": [{"entityId": entity_id, "productId": product_id}],
            "label": label,
        }, timeout=120)
        url = None
        checksum = ""
        if req.get("availableDownloads"):
            url = req["availableDownloads"][0].get("url")
            checksum = req["availableDownloads"][0].get("checksum") or ""
        elif req.get("preparingDownloads"):
            # 整包需要 USGS 服务端打包，轮询 download-retrieve 直到拿到 URL。
            # 原实现 120×10s 全程无进度上报、无法响应取消，用户取消后最多挂 20 分钟；
            # 现将等待拆成短片段，借 update() 回调检查取消事件并上报进度。
            for i in range(120):
                for _ in range(2):
                    time.sleep(5)
                    self.update(p0 + 0.05 * (i + 1) / 120,
                                f"USGS 正在后台打包场景，已轮询 {i + 1}/120 次…")
                ret = self._call("download-retrieve", {"label": label}, timeout=120)
                for key in ("availableDownloads", "available", "requested"):
                    for d in (ret.get(key) or []):
                        if isinstance(d, dict) and d.get("url") and \
                                (not d.get("entityId") or d["entityId"] == entity_id
                                 or entity_id in str(d.get("displayId") or "")):
                            url = d["url"]
                            checksum = d.get("checksum") or checksum
                            break
                    if url:
                        break
                if url:
                    break
        if not url:
            raise RuntimeError(
                f"场景 {entity_id} 未获得下载链接：USGS 返回空下载列表，"
                "通常表示账号无下载权限（需在 https://ers.cr.usgs.gov/ 申请 MACHINE "
                "访问类型），将由备用通道（Planetary Computer）继续")

        self.update(p0 + 0.05, "开始下载 GeoTIFF 产品…")
        os.makedirs(root, exist_ok=True)
        # 压缩包按产品名命名（与检索结果一致），便于用户直接辨认；先净化防路径穿越
        zip_path = os.path.join(root, f"{_safe_dir_name(name, entity_id)}.zip")
        if not os.path.exists(zip_path):
            # USGS 预签名 S3 URL 支持 Range，可断点续传
            from .http_utils import parallel_download, stream_download
            from .checksum import detect_algo
            stream_download(url, {}, zip_path, update, p0 + 0.05, p1, entity_id,
                            expected_checksum=checksum or None,
                            checksum_algo=detect_algo(checksum))
        return zip_path

    def download(self, product_id, update, fmt: str = "bands",
                 dest_root: str | None = None,
                 product_name: str | None = None) -> dict:
        """下载并入库；fmt = bands（精简）/ full（完整），dest_root = 保存根目录

        目录名与压缩包名使用产品名（LC08_L2SP_127034_..._02_T1），与检索结果一致；
        scene_id 仍用旧版场景号做内部主键，保证历史记录/重跑不受影响。
        """
        fmt = (fmt or "bands").lower()
        if fmt not in FORMATS["landsat"]:
            raise RuntimeError(f"不支持的下载格式：{fmt}")
        root = os.path.abspath(dest_root or get_download_root())
        os.makedirs(root, exist_ok=True)
        entity_id = product_id
        dir_name = _safe_dir_name(product_name, entity_id)
        out_dir = os.path.join(root, dir_name)
        level = "L1" if is_l1(dir_name) else "L2"

        # 目录已有【完整波段】时才跳过下载近 1GB 的整包。
        # 旧逻辑 `os.listdir(out_dir) 非空即跳过` 有严重缺陷：此前下载/解压失败
        # 残留的空子目录或 .part 会让目录非空，却不含任何波段，直接跳到
        # register_scene 抛「缺少红/近红外波段，已找到 []」，且重试永远重复失败。
        from ..indexer import scan_bands as _scan_bands
        _existing = _scan_bands(out_dir) if os.path.isdir(out_dir) else {}
        if "red" in _existing and "nir" in _existing:
            self.update(0.8, f"目录已存在完整波段，跳过下载（{dir_name}）")
            archive_path = None
        else:
            # 有残留但不完整：清理半成品，避免与本次解压内容混杂
            if os.path.isdir(out_dir) and os.listdir(out_dir):
                self.update(0.04, f"清理上次失败的残留目录（{dir_name}）…")
                import shutil as _shutil
                _shutil.rmtree(out_dir, ignore_errors=True)
            archive_path = self._download_one(entity_id, update, 0.05, 0.8, root,
                                              name=dir_name,
                                              dataset=dataset_of(level))
            if not os.path.isdir(out_dir) or not os.listdir(out_dir):
                self.update(0.82, "解压产品包…")
                os.makedirs(out_dir, exist_ok=True)
                extract_archive(archive_path, out_dir)

        if fmt == "bands":
            self.update(0.88, "精简波段（保留反射波段 / 热红外 / 质量波段）…")
            removed, freed = trim_bands(out_dir)
            if archive_path:
                try:
                    os.remove(archive_path)   # 已解压，删除压缩包省空间
                except Exception:
                    pass
            self.update(0.9, f"已清理 {removed} 个非必需文件（{freed / 1e6:.0f} MB）")

        self.update(0.92, "识别波段并注册场景…")
        # L1 与 L2 的 entityId 相同，用产品名作主键避免互相覆盖
        sid = dir_name if is_l1(dir_name) else entity_id
        return register_scene(scene_id=sid, source="landsat",
                              date=_scene_date(dir_name), cloud=None,
                              root=out_dir, product_id=dir_name, name=dir_name,
                              provider="usgs-m2m")


def _scene_date(entity_id: str) -> str:
    """从产品名（含 _YYYYMMDD_）或旧版 scene id（LC8 128033 2026 283 …）解析成像日期"""
    m = re.search(r"_(\d{8})_", entity_id or "")
    if m:
        d = m.group(1)
        return f"{d[:4]}-{d[4:6]}-{d[6:]}"
    m = re.match(r"^L[A-Z]\d\d{3}\d{3}(\d{4})(\d{3})", (entity_id or "").upper())
    if m:
        try:
            return datetime.strptime(f"{m.group(1)}{int(m.group(2)):03d}",
                                     "%Y%j").strftime("%Y-%m-%d")
        except Exception:
            return ""
    return ""


def _legacy_parts(entity_id: str):
    """旧版 scene id（LC91280332026283LGN00）-> (卫星, path, row, YYYYMMDD)"""
    m = re.match(r"^L([A-Z])(\d)(\d{3})(\d{3})(\d{4})(\d{3})", (entity_id or "").upper())
    if not m:
        return None
    sat = f"L{m.group(1)}{int(m.group(2)):02d}"
    try:
        d = datetime.strptime(f"{m.group(5)}{int(m.group(6)):03d}", "%Y%j").strftime("%Y%m%d")
    except Exception:
        return None
    return sat, m.group(3), m.group(4), d


def _pc_candidates(entity_id: str, product_name: str | None = None) -> list:
    """产品名 / 旧版 scene id -> Planetary Computer 可能的 item id 列表"""
    out = []

    def add(x):
        x = (x or "").strip()
        if x and x not in out:
            out.append(x)

    add(product_name)
    add(entity_id)
    # 产品名去掉处理日期段：LC08_L2SP_044034_20211203_20211210_02_T1 -> ..._20211203_02_T1
    for pid in list(out):
        m = _PC_ID_RE.match(pid.upper())
        if m:
            sat, lvl, path, row, proc, seg, tier = (m.group(i) for i in range(1, 8))
            base = "_".join((sat, lvl, path, row, seg, tier))
            add(base)
            # PC 只镜像 L8/9 的 L2：L1TP 产品需换 L2SP 级别段才能命中同一景。
            # 保留原 tier（T1/T2），不再错误地遍历成 L2SR/T2 错配。
            if lvl.startswith("L1"):
                for l2lvl in ("L2SP", "L2SR"):
                    add("_".join((sat, l2lvl, path, row, seg, tier)))
    # 旧版 scene id 反推产品名（层级/集合/tier 组合有限，逐个尝试）
    parts = _legacy_parts(entity_id)
    if parts:
        sat, path, row, d = parts
        for lvl in ("L2SP", "L2SR"):
            for tier in ("T1", "T2"):
                add(f"{sat}_{lvl}_{path}{row}_{d}_02_{tier}")
    return out


def _pc_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": "rs-system/1.1 (landsat fallback)"})
    return s


def _pc_get_item(entity_id: str, s: requests.Session,
                 product_name: str | None = None) -> dict:
    """按 id 取 STAC item；id 对不上时退化为 WRS 行列 + 日期检索"""
    last = None
    # PC 只镜像 L8/9 的 L2：L1 场景在此集合按 L2SP id 查找，集合必须选 L2，
    # 否则「L1 集合 + L2SP id」级别错配必然 404。
    hint = product_name or entity_id
    coll = PC_COLLECTION_L2 if is_l1(hint) else pc_collection_of(hint)
    for pid in _pc_candidates(entity_id, product_name):
        try:
            r = s.get(f"{PC_STAC}/collections/{coll}/items/{pid}", timeout=60)
        except Exception as e:
            last = e
            continue
        if r.status_code == 200:
            return r.json()
        last = RuntimeError(f"{pid} → HTTP {r.status_code}")
    parts = _legacy_parts(entity_id)
    if parts:
        _, path, row, d = parts
        iso = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        body = {
            "collections": [coll], "limit": 10,
            "query": {"landsat:wrs_path": {"eq": path},
                      "landsat:wrs_row": {"eq": row}},
            "datetime": day_span(iso, iso),
        }
        try:
            r = s.post(f"{PC_STAC}/search", json=body, timeout=120)
            if r.status_code == 200:
                feats = r.json().get("features") or []
                for f in feats:
                    props = f.get("properties") or {}
                    if (props.get("landsat:scene_id") or "").upper() == entity_id.upper():
                        return f
                if feats:
                    return feats[0]
        except Exception as e:
            last = e
    raise RuntimeError(f"备用通道未找到该场景（{product_name or entity_id}）：{last}")


def _pc_token(s: requests.Session, force: bool = False,
              collection: str | None = None) -> str:
    """取/刷新 Azure Blob SAS 令牌（匿名可用，约 45 分钟有效）"""
    coll = collection or PC_COLLECTION_L2
    now = time.time()
    if (not force and _pc_token_cache["token"]
            and _pc_token_cache.get("collection") == coll
            and now < _pc_token_cache["exp"] - 300):
        return _pc_token_cache["token"]
    r = s.get(f"{PC_SAS}/{coll}", timeout=60)
    r.raise_for_status()
    d = r.json()
    token = d.get("token") or ""
    if not token:
        raise RuntimeError("备用通道未返回下载令牌")
    exp = now + 40 * 60
    iso = d.get("msft:expiry")
    if iso:
        try:
            exp = datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
        except Exception:
            pass
    _pc_token_cache.update(token=token, exp=exp, collection=coll)
    return token


def _pc_signed(href: str, token: str) -> str:
    sep = "&" if "?" in href else "?"
    return href + sep + token.lstrip("?")


def _pc_asset_keys(assets: dict, fmt: str) -> list:
    if fmt == "bands":
        keys = [k for k in PC_BANDS if k in assets]
        if "qa_pixel" not in assets and "qa" in assets:
            keys.append("qa")          # 老产品只有 qa
        return keys
    return [k for k in assets if k not in PC_SKIP]


def search_planet(bbox, start, end, max_cloud=20.0, limit=50,
                  level="L2") -> list:
    """备用通道检索：USGS 账号不可用时直接查 Planetary Computer STAC"""
    x1, y1, x2, y2 = bbox
    body = {
        "collections": [pc_collection_of(level)],
        "bbox": [x1, y1, x2, y2],
        "datetime": day_span(start, end),
        "limit": int(max(1, min(limit, 100))),
        "query": {"eo:cloud_cover": {"lte": float(max_cloud)}},
        "sortby": [{"field": "properties.datetime", "direction": "desc"}],
    }
    s = _pc_session()
    try:
        r = s.post(f"{PC_STAC}/search", json=body, timeout=120)
        r.raise_for_status()
        feats = r.json().get("features") or []
    finally:
        s.close()

    items = []
    for f in feats:
        props = f.get("properties") or {}
        assets = f.get("assets") or {}
        # 完整产品名从资产文件名反推（PC 的 item id 省略了处理日期段）。
        # L2 资产是 ..._SR_B2.TIF，L1(TOA) 资产是 ..._B2.TIF，两种都要能还原，
        # 否则 L1 的名称会退化成无处理日期的 item id，与 M2M 主通道口径不一致。
        full = f.get("id") or ""
        href = ((assets.get("blue") or {}).get("href") or "")
        m = re.match(r"^(.+)_(?:SR_)?B\d+\.TIF$", os.path.basename(href), re.I)
        if m:
            full = m.group(1)
        dt = str(props.get("datetime") or "")
        date = dt[:10] if len(dt) >= 10 else ""
        bb = f.get("bbox") or []
        bounds = None
        if len(bb) >= 4:
            bounds = {"west": bb[0], "south": bb[1], "east": bb[2], "north": bb[3]}
        preview = (assets.get("rendered_preview") or {}).get("href")
        items.append({
            # 主通道用旧版 scene id 作 entityId，这里保持同口径，便于两条通道互认
            "id": props.get("landsat:scene_id") or full,
            "name": full,
            "product_id": full,
            "date": date,
            "cloud": round(props.get("eo:cloud_cover"), 2)
                     if props.get("eo:cloud_cover") is not None else None,
            "size": None,
            "source": "landsat",
            "browse": preview,
            "browse_full": preview,
            "bounds": bounds,
            "footprint": f.get("geometry"),   # STAC 景多边形（覆盖度精确计算用）
            "provider": "planetary-computer",
        })
    return items


def _pc_product_name(item: dict) -> str:
    """从资产文件名还原完整产品名（PC 的 item id 省略了处理日期段）"""
    assets = item.get("assets") or {}
    for key in ("blue", "red", "nir08", "mtl.txt"):
        href = (assets.get(key) or {}).get("href") or ""
        base = os.path.basename(urlparse(href).path)
        m = re.match(r"^(.+?)_(?:SR_B\d+|ST_B\d+|QA_PIXEL|QA_RADSAT|B\d+|BQA|MTL)"
                     r"\.(?:TIF|txt)$", base, re.I)
        if m:
            return m.group(1)
    return ""


def download_planet(product_id: str, update, fmt: str = "bands",
                    dest_root: str | None = None,
                    product_name: str | None = None) -> dict:
    """备用通道：从 Planetary Computer 镜像逐文件下载 Landsat C2 L1/L2（无需 USGS 权限）"""
    from .http_utils import parallel_download, stream_download

    coll = pc_collection_of(product_name or product_id)
    fmt = (fmt or "bands").lower()
    if fmt not in FORMATS["landsat"]:
        raise RuntimeError(f"不支持的下载格式：{fmt}")
    root = os.path.abspath(dest_root or get_download_root())
    os.makedirs(root, exist_ok=True)
    entity_id = product_id
    out_dir = os.path.join(root, _safe_dir_name(entity_id, "landsat_scene"))
    dir_name = _safe_dir_name(product_name, entity_id)

    update(0.04, "备用通道：查询 Planetary Computer 场景…")
    s = _pc_session()
    try:
        item = _pc_get_item(entity_id, s, product_name)
        assets = item.get("assets") or {}
        # 目录名用完整产品名（与检索结果展示一致）；净化后使用
        dir_name = _safe_dir_name(
            _pc_product_name(item) or (product_name or "").strip(), entity_id)
        out_dir = os.path.join(root, dir_name)
        keys = _pc_asset_keys(assets, fmt)
        if "red" not in keys or "nir08" not in keys:
            raise RuntimeError(f"产品资产不完整（缺少红/近红外波段）：{sorted(assets)[:12]}")
        token = _pc_token(s, collection=coll)
        os.makedirs(out_dir, exist_ok=True)
        n = len(keys)
        skipped = []
        for i, key in enumerate(keys):
            info = assets.get(key) or {}
            href = info.get("href") or ""
            if not href:
                continue
            fn = os.path.basename(urlparse(href).path) or f"{entity_id}_{key}.TIF"
            dest = os.path.join(out_dir, fn)
            size = info.get("file:size")
            try:
                size = int(size) if size is not None else None
            except Exception:
                size = None
            if os.path.exists(dest) and size and os.path.getsize(dest) == size:
                update(0.08 + 0.8 * (i + 1) / n,
                       f"已存在，跳过 {key}（{i + 1}/{n}）")
                continue
            p0 = 0.08 + 0.8 * i / n
            p1 = 0.08 + 0.8 * (i + 1) / n
            update(p0, f"备用通道下载 {fn}（{i + 1}/{n}）…")
            # PC 目录偶有登记了、Blob 上却不存在的资产（如部分景的 mtl.json，
            # GET 404）。先探一次，缺失就跳过，绝不让下载器对着 404 反复重试
            try:
                hr = requests.head(_pc_signed(href, token), timeout=30,
                                   allow_redirects=True)
            except Exception:
                hr = None
            if hr is not None and hr.status_code == 404:
                skipped.append(fn)
                update(p1, f"备用通道无 {fn}（HTTP 404），跳过（{i + 1}/{n}）")
                continue
            try:
                # 跨境 Azure Blob 单连接易被限速，用多线程分块绕过（8 连接约快 5-8 倍）
                parallel_download(_pc_signed(href, token), {}, dest, update,
                                  p0, p1, f"{key} {i + 1}/{n}")
            except TaskCancelled:
                raise   # 用户取消必须透传，不得被当成网络错误刷新令牌重试
            except Exception as first_err:
                # 令牌可能在长下载中过期，刷新后重试；仍失败则退回单连接续传兜底
                token = _pc_token(s, force=True, collection=coll)
                try:
                    parallel_download(_pc_signed(href, token), {}, dest, update,
                                      p0, p1, f"{key} {i + 1}/{n}")
                except TaskCancelled:
                    raise
                except Exception:
                    update(p0, f"{key} 多连接失败（{type(first_err).__name__}），"
                               f"改用单连接续传…")
                    stream_download(_pc_signed(href, token), {}, dest, update,
                                    p0, p1, f"{key} {i + 1}/{n}")
    finally:
        s.close()

    if fmt == "bands":
        update(0.9, "精简波段（保留 B2-7 / ST_B10 / QA_PIXEL）…")
        removed, freed = trim_bands(out_dir)
        if removed:
            update(0.91, f"已清理 {removed} 个非必需文件（{freed / 1e6:.0f} MB）")
    elif skipped:
        update(0.9, f"备用通道缺失 {len(skipped)} 个文件已跳过："
                    f"{', '.join(skipped[:6])}{'…' if len(skipped) > 6 else ''}")

    update(0.93, "识别波段并注册场景…")
    date = _scene_date(dir_name) or _scene_date(product_name or "") \
        or _scene_date(entity_id)
    if not date:
        dt = str((item.get("properties") or {}).get("datetime") or "")
        date = dt[:10]
    sid = dir_name if is_l1(dir_name) else entity_id
    return register_scene(scene_id=sid, source="landsat", date=date,
                          cloud=None, root=out_dir,
                          product_id=dir_name, name=dir_name,
                          provider="planetary-computer")


def download_product(product_id: str, update, fmt: str = "bands",
                     dest_root: str | None = None,
                     product_name: str | None = None) -> dict:
    """Landsat 下载总入口：优先 USGS M2M，失败（无权限/网络/串流中断）自动切备用通道"""
    fmt = (fmt or "bands").lower()
    if fmt not in FORMATS["landsat"]:
        raise RuntimeError(f"不支持的下载格式：{fmt}")
    root = os.path.abspath(dest_root or get_download_root())
    errors = []
    dir_name = _safe_dir_name(product_name, product_id)
    # 备用通道 Planetary Computer 只镜像 L8/9 的 L2，不含 L8/9 的 L1（实测确认）。
    # 若目标是 L8/9 的 L1，主通道失败后切备用必然徒劳，还会用「未找到场景」掩盖
    # 真正的失败原因。此类场景直接给出确定性提示，不做无效降级。
    name_hint = product_name or product_id or ""
    is_l8_l9_l1 = is_l1(name_hint) and bool(re.match(r"LC0?[89]", str(name_hint), re.I))
    creds = load_credentials() or {}
    if creds.get("landsat_username") and creds.get("landsat_token"):
        client = M2MClient(update=update)
        try:
            client.login()
            return client.download(product_id, update, fmt=fmt, dest_root=dest_root,
                                   product_name=product_name)
        except TaskCancelled:
            raise   # 用户取消不得被降级链吞掉后继续切备用通道下载
        except Exception as e:
            errors.append(f"USGS M2M：{e}")
            if is_l8_l9_l1:
                # 不做无效降级，直接抛带根因的确定性错误
                raise RuntimeError(
                    "Landsat 8/9 的 L1 只有 USGS 主通道提供，备用通道（Planetary Computer）"
                    "不含该级别，无法自动降级。主通道失败原因：" + str(e) +
                    "。请检查：① USGS 账号是否已开通 MACHINE 下载权限；"
                    "② 重试或稍后再试（USGS 整包需服务端打包）。") from e
            update(0.06, "USGS M2M 通道不可用，自动切换备用通道（Planetary Computer）…")
            # 清掉主通道未完成的压缩包，避免与备用通道的文件混在一起
            for ext in (".zip", ".zip.part", ".tar.gz", ".tar.gz.part"):
                for base in (dir_name, product_id):
                    p = os.path.join(root, base + ext)
                    if os.path.exists(p):
                        try:
                            os.remove(p)
                        except Exception:
                            pass
        finally:
            try:
                client.logout()
            except Exception:
                pass
    else:
        errors.append("USGS M2M：未配置用户名/M2M Token")
        if is_l8_l9_l1:
            raise RuntimeError(
                "Landsat 8/9 的 L1 只有 USGS 主通道提供，当前未配置 USGS 用户名/M2M Token，"
                "备用通道（Planetary Computer）不含该级别。请在「设置」页填写 USGS 账号，"
                "或改选 L2 产品级别后重试。" + "；".join(errors))

    try:
        return download_planet(product_id, update, fmt=fmt, dest_root=dest_root,
                               product_name=product_name)
    except TaskCancelled:
        raise   # 用户取消不得被当成网络失败吞掉；保持任务取消语义
    except Exception as e:
        errors.append(f"Planetary Computer：{e}")
    raise RuntimeError("Landsat 下载失败（已依次尝试主通道与备用通道）——" + "；".join(errors))


def trim_bands(out_dir: str) -> tuple[int, int]:
    """删除指数计算用不到的 TIF（保留 SR_B2-7 / ST_B10 / QA_PIXEL 与元数据）"""
    removed, freed = 0, 0
    for dirpath, _, files in os.walk(out_dir):
        for fn in files:
            low = fn.lower()
            if low.endswith(_KEEP_SUFFIX):
                continue
            if not low.endswith((".tif", ".tiff")):
                continue
            if _match(fn):
                continue          # 计算所需波段
            p = os.path.join(dirpath, fn)
            try:
                size = os.path.getsize(p)
                os.remove(p)
                removed += 1
                freed += size
            except Exception:
                pass
    return removed, freed

