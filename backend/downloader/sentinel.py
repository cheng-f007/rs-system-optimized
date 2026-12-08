"""哨兵-2 检索与下载（Copernicus Data Space Ecosystem）

下载格式（fmt）：
  bands —— 只下载指数计算所需波段 JP2（默认，体积最小，支持断点续传）
  tif   —— 同上，下载后转为 GeoTIFF（兼容 ArcGIS/QGIS，便于二次处理）
  full  —— 官方整包 ZIP（含全部波段与元数据；CDSE 整包不支持 Range，
           因此单次流式下载，中断后从头重传）
"""
import os
import re
import threading
import time
import zipfile
from datetime import datetime, timedelta

import requests

from ..config import FORMATS, get_download_root, load_credentials
from ..indexer import register_scene
from ..tasks import TaskCancelled
from .archive import extract_archive
from .http_utils import stream_download, stream_download_once

CATALOGUE = "https://catalogue.dataspace.copernicus.eu/odata/v1"
DOWNLOAD_HOST = "https://download.dataspace.copernicus.eu/odata/v1"
TOKEN_URL = ("https://identity.dataspace.copernicus.eu/auth/realms/CDSE/"
             "protocol/openid-connect/token")

# 需要下载的波段文件后缀（指数计算所需全部波段 + SCL 云分类）
# L2A：波段带分辨率后缀且在 R10m/R20m 子目录，含 SCL
BAND_SUFFIXES_L2A = ("B02_10m.jp2", "B03_10m.jp2", "B04_10m.jp2", "B08_10m.jp2",
                     "B11_20m.jp2", "B12_20m.jp2", "SCL_20m.jp2")
# L1C：波段无分辨率后缀且平铺在 IMG_DATA，无 SCL（云掩膜在 QI_DATA）
BAND_SUFFIXES_L1C = ("B02.jp2", "B03.jp2", "B04.jp2", "B08.jp2",
                     "B11.jp2", "B12.jp2")
# 兼容旧代码引用
BAND_SUFFIXES = BAND_SUFFIXES_L2A


def band_suffixes_for(name: str) -> tuple:
    """按产品名级别选择波段后缀集：L1C 无后缀，L2A 带 _10m/_20m。"""
    return BAND_SUFFIXES_L1C if "_MSIL1C_" in (name or "").upper() else BAND_SUFFIXES_L2A


# 令牌缓存：CDSE access_token 有效期内复用，避免每次检索/下载都重复登录
_token_lock = threading.Lock()
_token_cache = {"token": "", "expires_at": 0.0, "user": ""}


def get_token(force: bool = False) -> str:
    creds = load_credentials()
    user = creds.get("sentinel_username")
    pwd = creds.get("sentinel_password")
    if not user or not pwd:
        raise RuntimeError("未配置哨兵(CDSE)账号，请先在设置页填写用户名和密码")
    now = time.time()
    with _token_lock:
        # 预留 60 秒安全边界，且账号变更时立即失效
        if (not force and _token_cache["token"]
                and _token_cache["user"] == user
                and _token_cache["expires_at"] - 60 > now):
            return _token_cache["token"]
        r = requests.post(TOKEN_URL, data={
            "grant_type": "password", "client_id": "cdse-public",
            "username": user, "password": pwd,
        }, timeout=90)
        r.raise_for_status()
        payload = r.json()
        token = payload["access_token"]
        try:
            expires_in = int(payload.get("expires_in") or 3600)
        except (TypeError, ValueError):
            expires_in = 3600
        _token_cache.update({"token": token, "user": user,
                             "expires_at": now + max(expires_in, 60)})
        return token


def _wkt_polygon(bbox):
    x1, y1, x2, y2 = bbox
    pts = f"({x1} {y1},{x2} {y1},{x2} {y2},{x1} {y2},{x1} {y1})"
    return f"POLYGON({pts})"


def search(bbox, start, end, max_cloud=20.0, limit=50, update=None,
           level="L2A") -> list:
    """检索哨兵-2 L2A / L1C。返回 [{id, name, date, cloud, size}]

    时间窗按「起止日都包含」处理：ge startT00:00:00Z 且 lt (end+1天)T00:00:00Z。
    （此前的 gt start 00:00:00.000 / lt end 23:59:59.999 会把零点整与末尾 1ms
      的影像漏掉，且起止同一天时容易查不到。）
    """
    update = update or (lambda p, m="": None)
    update(0.02, "正在获取哨兵访问令牌…")
    token = get_token()
    update(0.3, "正在检索产品目录…")
    start = (start or "").strip()[:10]
    end = (end or "").strip()[:10]
    try:
        nxt = (datetime.strptime(end, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    except Exception:
        nxt = end
    prod = "MSIL1C" if str(level).upper() in ("L1", "L1C") else "MSIL2A"
    filt = (
        f"Collection/Name eq 'SENTINEL-2' and contains(Name,'{prod}')"
        f" and ContentDate/Start ge {start}T00:00:00.000Z"
        f" and ContentDate/Start lt {nxt}T00:00:00.000Z"
        f" and OData.CSC.Intersects(area=geography'SRID=4326;{_wkt_polygon(bbox)}')"
        " and Attributes/OData.CSC.DoubleAttribute/any("
        f"att:att/Name eq 'cloudCover' and att/Value le {float(max_cloud)})"
    )
    from urllib.parse import quote
    url = (f"{CATALOGUE}/Products?$filter={quote(filt)}&$top={int(limit)}"
           "&$orderby=ContentDate/Start desc&$expand=Attributes")
    r = _retry_get(url, headers={"Authorization": f"Bearer {token}"}, timeout=180)
    r.raise_for_status()
    items = []
    for p in r.json().get("value", []):
        cloud = None
        for att in p.get("Attributes", []):
            if att.get("Name") == "cloudCover":
                cloud = round(att.get("Value"), 2)
        date = p.get("ContentDate", {}).get("Start", "")[:10]
        # GeoFootprint -> 覆盖度精确计算用多边形 + 地图叠加预览所需的经纬度范围
        footprint = None
        bounds = None
        fp = p.get("GeoFootprint")
        if fp and fp.get("coordinates"):
            xs, ys = [], []
            for ring in fp["coordinates"]:
                for c in ring:
                    xs.append(c[0]); ys.append(c[1])
            if xs:
                bounds = {"west": min(xs), "south": min(ys),
                          "east": max(xs), "north": max(ys)}
            footprint = {"type": "Polygon", "coordinates": fp["coordinates"]}
        items.append({
            "id": p["Id"], "name": p["Name"], "date": date,
            "cloud": cloud, "size": None, "source": "sentinel",
            "browse": f"/api/browse/sentinel/{p['Id']}",  # 官方快视图（后端代理）
            "bounds": bounds,
            "footprint": footprint,
        })
    return items


def fetch_quicklook(product_id: str) -> bytes:
    """获取产品官方快视图（产品根目录下的 -ql.jpg），带磁盘缓存"""
    product_id = _safe_product_id(product_id)
    from ..config import DATA_DIR
    cache = os.path.join(DATA_DIR, "cache", "browse")
    os.makedirs(cache, exist_ok=True)
    cached = os.path.join(cache, f"{product_id}.jpg")
    if os.path.exists(cached) and os.path.getsize(cached) > 0:
        with open(cached, "rb") as f:
            return f.read()
    headers = {"Authorization": f"Bearer {get_token()}"}
    prod = _ls(headers, f"{CATALOGUE}/Products({product_id})/Nodes")[0]
    root_uri = prod["Nodes"]["uri"]  # 产品根目录的 Nodes uri
    ql_name = None
    for n in _ls(headers, root_uri):
        if n["Name"].endswith("-ql.jpg"):
            ql_name = n["Name"]
    if not ql_name:
        raise RuntimeError("产品内未找到快视图文件（-ql.jpg）")
    # 文件下载 URL = 父目录 Nodes uri (文件名) / $value
    r = _retry_get(f"{root_uri}({ql_name})/$value", headers=headers, timeout=180)
    r.raise_for_status()
    tmp = cached + ".tmp"
    with open(tmp, "wb") as f:
        f.write(r.content)
    os.replace(tmp, cached)
    return r.content


def _retry_get(url, headers=None, timeout=120, tries=5):
    """CDSE 网络偶发 SSL/连接中断，统一带重试"""
    last = None
    for i in range(tries):
        try:
            return requests.get(url, headers=headers, timeout=timeout)
        except requests.exceptions.RequestException as e:
            last = e
            time.sleep(4 * (i + 1))
    raise last


def _ls(headers, uri) -> list:
    """列取 OData 节点子项（CDSE 返回键为 result）"""
    r = _retry_get(uri, headers=headers)
    r.raise_for_status()
    return r.json().get("result", [])


def _collect_band_files(headers, product_id) -> list:
    """遍历节点树，返回 [(文件名, 下载URL, 大小)]"""
    files = []
    prod = _ls(headers, f"{DOWNLOAD_HOST}/Products({product_id})/Nodes")[0]
    suffixes = band_suffixes_for(prod.get("Name", ""))
    children_uri = prod["Nodes"]["uri"]           # 产品根目录
    granule_uri = None
    for n in _ls(headers, children_uri):
        if n["Name"] == "GRANULE":
            granule_uri = n["Nodes"]["uri"]
    if not granule_uri:
        return files
    granules = _ls(headers, granule_uri)
    for g in granules:
        img_uri = None
        for sub in _ls(headers, g["Nodes"]["uri"]):
            if sub["Name"] == "IMG_DATA":
                img_uri = sub["Nodes"]["uri"]
        if not img_uri:
            continue
        # L1C：IMG_DATA 直接平铺 *_B02.jp2 等文件；L2A：在 R10m/R20m 子目录
        items = _ls(headers, img_uri)
        levels = [(img_uri, items)]
        for it in items:
            if re.fullmatch(r"R\d+m", str(it.get("Name") or ""), re.I):
                sub_uri = (it.get("Nodes") or {}).get("uri")
                if sub_uri:
                    levels.append((sub_uri, _ls(headers, sub_uri)))
        for parent_uri, entries in levels:
            for f in entries:
                if str(f.get("Name") or "").endswith(suffixes):
                    url = f"{parent_uri}({f['Name']})/$value"
                    size = int(f.get("ContentLength") or 0)
                    files.append((f["Name"], url, size))
    # 同名文件去重
    seen, out = set(), []
    for name, url, size in files:
        if name not in seen:
            seen.add(name)
            out.append((name, url, size))
    return out


def _download_bands(files, out_dir, token, update, p0=0.08, p1=0.85):
    """逐波段下载（支持 Range 断点续传），返回已完整下载的文件名列表"""
    total_size = sum(s for _, _, s in files)
    done_before = 0
    for i, (fname, url, size) in enumerate(files):
        dest = os.path.join(out_dir, fname)
        if os.path.exists(dest) and (not size or os.path.getsize(dest) == size):
            done_before += size
            continue
        part = dest + ".part"
        if os.path.exists(part) and os.path.getsize(part) > 0:
            update(p0, f"{fname} 续传（已有 {os.path.getsize(part) / 1e9:.2f} GB）…")

        def make_update(idx=i, base=done_before, fname=fname):
            def _u(p, msg=""):
                frac = (base + p * size) / max(total_size, 1)
                tail = msg.split("：")[-1] if "：" in msg else msg
                update(p0 + (p1 - p0) * frac, f"{fname}：{tail}")
            return _u

        # stream_download 内部已有续传重试；外层只需少量换令牌重试。
        # 原 20×20 嵌套 + 固定间隔最坏挂起数小时，改为 3 次指数退避。
        for attempt in range(3):
            try:
                tok = get_token(force=True) if attempt > 0 else token  # 重试时强制换新令牌
                stream_download(url, {"Authorization": f"Bearer {tok}"},
                                dest, make_update(), 0.0, 1.0, fname)
                break
            except TaskCancelled:
                raise
            except Exception as e:
                if attempt == 2:
                    raise RuntimeError(f"{fname} 下载失败: {e}")
                delay = min(8 * (2 ** attempt), 60)
                update(p0, f"{fname} 中断（{type(e).__name__}），{delay} 秒后续传…")
                time.sleep(delay)
        done_before += size
    return [f[0] for f in files]


def _convert_to_tif(out_dir, names, update, p0=0.86, p1=0.94):
    """JP2 -> GeoTIFF（保留坐标系与 nodata），转换成功后删除源 JP2"""
    import rasterio
    targets = [n for n in names if n.lower().endswith(".jp2")
               and os.path.exists(os.path.join(out_dir, n))]
    total = max(len(targets), 1)
    for i, fn in enumerate(targets):
        src_path = os.path.join(out_dir, fn)
        dst_path = os.path.splitext(src_path)[0] + ".tif"
        try:
            with rasterio.open(src_path) as src:
                prof = src.profile.copy()
                prof.update(driver="GTiff", compress="deflate", BIGTIFF="IF_SAFER")
                with rasterio.open(dst_path, "w", **prof) as dst:
                    dst.write(src.read(1), 1)
        except Exception as e:
            raise RuntimeError(f"{fn} 转 GeoTIFF 失败：{e}")
        if os.path.exists(dst_path) and os.path.getsize(dst_path) > 0:
            os.remove(src_path)
        update(p0 + (p1 - p0) * (i + 1) / total,
               f"转换 GeoTIFF {i + 1}/{len(targets)}（{fn}）")


def _is_cdse_host(url: str) -> bool:
    """目标是否仍在 CDSE 自有域下（仅这些域名可安全携带 Bearer）"""
    from urllib.parse import urlsplit
    try:
        host = (urlsplit(url).hostname or "").lower()
    except Exception:
        return False
    return host == "dataspace.copernicus.eu" or host.endswith(".dataspace.copernicus.eu")


def _auth_headers(url: str, token: str) -> dict:
    """仅对 CDSE 自有域名携带 Bearer；外部 CDN/预签名地址一律不带，防令牌外泄。

    CDSE 的 /$value 会 302 到 zipper 或外部 CDN：
    - 仍在 *.dataspace.copernicus.eu：与 catalogue 共用 IdP，需 Bearer；
    - 跳到外部（对象存储 / 预签名 URL）：URL 自带鉴权，带 Bearer 只会外泄令牌。
    """
    return {"Authorization": f"Bearer {token}"} if _is_cdse_host(url) else {}


def _product_zip_url(token, product_id) -> str:
    """整包 ZIP 下载地址（CDSE 若重定向则直接取 Location，避免鉴权头被剥离）

    注意必须用 stream=True 只读响应头：整包约 1 GB，不能把 body 读进内存。
    Location 可能是相对地址，统一用 urljoin 解析为绝对 URL。
    """
    from urllib.parse import urljoin
    url = f"{DOWNLOAD_HOST}/Products({product_id})/$value"
    r = requests.get(url, headers={"Authorization": f"Bearer {token}"},
                     allow_redirects=False, timeout=(20, 60), stream=True)
    try:
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
            return urljoin(url, r.headers["Location"])
        if r.status_code == 200:
            return url
        raise RuntimeError(f"整包下载地址获取失败（HTTP {r.status_code}），"
                           "请确认该产品对当前账号可用")
    finally:
        r.close()


def _download_full(product_id, name, root, token, update, p0=0.08, p1=0.92) -> str:
    """下载官方整包 ZIP 并解压，返回解压目录"""
    out_dir = os.path.join(root, name)
    os.makedirs(out_dir, exist_ok=True)
    zip_path = os.path.join(root, f"{name}.zip")
    # 仅 is_zipfile 会放过 CRC 损坏的包：解压失败后又不删包 → 永久失败链。
    # 用统一的完整性校验（含 CRC）判断，坏包触发重新下载。
    try:
        from .checksum import verify_file
        verify_file(zip_path)
        zip_ok = True
    except Exception:
        zip_ok = False
    if not (os.path.exists(zip_path) and zip_ok):
        update(p0, "请求整包下载地址…")
        url = _product_zip_url(token, product_id)
        checksum, algo = None, "md5"
        try:
            from .checksum import pick_official_checksum
            r = requests.get(
                f"{CATALOGUE}/Products({product_id})?$select=Checksum",
                headers={"Authorization": f"Bearer {token}"}, timeout=(20, 60))
            if r.ok:
                # CDSE 返回校验值数组（MD5/SHA/BLAKE3 混用）。按「当前环境
                # 可验证的算法」择优；BLAKE3 缺包时安全跳过而非误当 SHA-256，
                # 全部不可验证则退化为本地 ZIP 完整性校验，不阻断下载。
                checksum, algo = pick_official_checksum(
                    (r.json() or {}).get("Checksum"))
        except Exception:
            pass                      # 官方未提供校验值时仍做 ZIP 完整性校验
        # 仅当下载地址仍在 CDSE 域时才带 Bearer；外部 CDN 一律不携带，防令牌外泄。
        stream_download_once(url, _auth_headers(url, token),
                             zip_path, update, p0 + 0.02, p1 - 0.08, name,
                             expected_checksum=checksum, checksum_algo=algo)
    size = os.path.getsize(zip_path) / 1e9
    update(p1 - 0.06, f"解压整包（{size:.2f} GB），请稍候…")
    extract_archive(zip_path, out_dir)
    return out_dir


def _safe_product_id(product_id: str) -> str:
    """产品 ID 进入 OData URL 与缓存路径前必须净化（防反斜杠/穿越注入）"""
    pid = str(product_id or "")
    if not pid or any(c in pid for c in ("/", "\\", "\x00", ":", "'", "(", ")", "?")):
        raise RuntimeError(f"产品标识不合法：{pid!r}")
    return pid


def download(product_id: str, update, fmt: str = "bands",
             dest_root: str | None = None) -> dict:
    """下载产品并注册场景。

    fmt: bands（默认）/ tif / full；dest_root: 保存根目录（默认取系统设置）
    """
    product_id = _safe_product_id(product_id)
    fmt = (fmt or "bands").lower()
    if fmt not in FORMATS["sentinel"]:
        raise RuntimeError(f"不支持的下载格式：{fmt}")
    root = os.path.abspath(dest_root or get_download_root())
    os.makedirs(root, exist_ok=True)

    update(0.02, "获取令牌并解析产品信息…")
    token = get_token()
    headers = {"Authorization": f"Bearer {token}"}
    r = _retry_get(f"{CATALOGUE}/Products({product_id})",
                   headers=headers, timeout=120)
    r.raise_for_status()
    meta = r.json()
    name = meta["Name"]
    date = meta.get("ContentDate", {}).get("Start", "")[:10]

    if fmt == "full":
        out_dir = _download_full(product_id, name, root, token, update)
        update(0.94, "识别波段并注册场景…")
        return register_scene(scene_id=name, source="sentinel", date=date,
                              cloud=None, root=out_dir, product_id=product_id)

    out_dir = os.path.join(root, name)
    os.makedirs(out_dir, exist_ok=True)
    update(0.05, "解析产品内波段文件…")
    files = _collect_band_files(headers, product_id)
    if not files:
        raise RuntimeError("未在产品中找到所需波段文件（B02/03/04/08_10m, B11/12_20m）")
    total_size = sum(s for _, _, s in files)
    update(0.08, f"共 {len(files)} 个波段（{total_size / 1e9:.2f} GB）待下载")

    names = _download_bands(files, out_dir, token, update, 0.08, 0.85)
    if fmt == "tif":
        update(0.86, "转换为 GeoTIFF…")
        _convert_to_tif(out_dir, names, update, 0.86, 0.94)

    update(0.95, "识别波段并注册场景…")
    return register_scene(scene_id=name, source="sentinel", date=date,
                          cloud=None, root=out_dir, product_id=product_id)

