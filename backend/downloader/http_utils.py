"""共享 HTTP 下载工具：断点续传 + 停滞重连（用于支持 Range 的源，如 USGS S3）"""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

# 协作式取消异常必须在重试分支之前透传，否则用户取消后任务仍会 sleep 重试
from ..tasks import TaskCancelled
from .checksum import ChecksumMismatch, verify_file


def _finalize_download(tmp: str, dest: str, expected: str | None = None,
                       algo: str = "md5", integrity: str = "auto") -> None:
    """落盘前按真实内容校验，成功则原子改名。

    integrity=auto 直接透传给 verify_file，由其按文件魔数识别真实格式
    （zip / tar.gz / 栅格），绝不再按 dest 扩展名推断——旧实现据此把 USGS
    的 tar.gz 整包（命名为 .zip）判为 zip 并误报「ZIP 结构损坏」。
    文件名保持调用方给定值不变：extract_archive 同样按魔数识别，能正确解压
    .zip 后缀下的 tar.gz 内容；改名反而会破坏上层的存在性检查与解压调用。
    """
    try:
        verify_file(tmp, expected=expected, algo=algo, integrity=integrity)
    except ChecksumMismatch:
        try:
            os.remove(tmp)
        except OSError:
            pass
        _clear_part_meta(tmp)
        raise
    os.replace(tmp, dest)
    _clear_part_meta(tmp)


def _safe_url(url: str) -> str:
    """错误消息中只保留 host+path，剥离 SAS/签名 query 防令牌泄漏"""
    from urllib.parse import urlsplit, urlunsplit
    p = urlsplit(str(url or ""))
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def _part_fingerprint(url: str) -> str:
    """用目标 URL（去掉 query 中的时效性签名）生成 .part 归属指纹。

    USGS/PC 的预签名 URL 每次请求 query 都不同，但 host+path 稳定；
    以此判定 .part 是否属于同一源文件，避免换 URL 后旧断点与新数据拼接。
    """
    import hashlib
    from urllib.parse import urlsplit
    p = urlsplit(url)
    stable = f"{p.scheme}://{p.netloc}{p.path}"
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()[:16]


def _read_part_meta(tmp: str) -> str | None:
    meta = tmp + ".meta"
    try:
        with open(meta, "r", encoding="ascii") as f:
            return f.read().strip()
    except OSError:
        return None


def _write_part_meta(tmp: str, fp: str) -> None:
    try:
        with open(tmp + ".meta", "w", encoding="ascii") as f:
            f.write(fp)
    except OSError:
        pass


def _clear_part_meta(tmp: str) -> None:
    try:
        os.remove(tmp + ".meta")
    except OSError:
        pass


class DownloadTooLarge(RuntimeError):
    """响应体超过调用方设定的大小上限（不可重试）"""


class UnsafeRedirect(RuntimeError):
    """SSRF 防护：重定向指向未通过校验的地址（如内网/保留 IP）"""


class NonRetryableHTTP(RuntimeError):
    """确定性 HTTP 失败（如 404/403）：重试无意义，必须越过重试循环直接抛出"""


def _strip_auth_on_cross_host(url_from, url_to, headers):
    """跨主机重定向时剥离 Authorization，防止 Bearer/Token 外泄到第三方 CDN。

    requests 默认只在同域重定向时保留 Authorization，但 CDSE 整包下载的
    Location 由服务端主动取出后二次请求，绕过了 requests 的跨主机剥离。
    这里按 host（含端口）比对；不同则复制 headers 并删除认证头，绝不修改调用方原对象。
    """
    from urllib.parse import urlparse
    try:
        same = urlparse(url_from).netloc.lower() == urlparse(url_to).netloc.lower()
    except Exception:
        same = False
    if same or not headers:
        return headers
    safe = {k: v for k, v in headers.items() if k.lower() != "authorization"}
    return safe


def _safe_get(url, headers, *, validate=None, **kwargs):
    """逐跳可控的 GET：禁用 requests 自动重定向，每跳做 SSRF 复核 + 跨主机剥离认证头。

    - validate 提供时：用户可控 URL（如陆探订单）逐跳校验，防 HEAD→GET 跳内网。
    - validate 缺省时：对官方域名下载仍逐跳处理重定向，确保跨主机不携带 Authorization。
      （安全专家确认：302 Location 带 Bearer 请求第三方 CDN 是真实外泄风险。）
    """
    from urllib.parse import urljoin
    cur_h = dict(headers or {})
    cur = validate(url) if validate else url
    origin = url
    for _ in range(6):
        r = requests.get(cur, headers=cur_h, allow_redirects=False, **kwargs)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
            nxt_raw = urljoin(cur, r.headers["Location"])
            cur_h = _strip_auth_on_cross_host(cur, nxt_raw, cur_h)
            nxt = validate(nxt_raw) if validate else nxt_raw
            r.close()
            cur = nxt
            continue
        return r
    raise UnsafeRedirect("下载链接重定向次数过多")


def _safe_head(url, headers, *, validate=None, **kwargs):
    """逐跳可控的 HEAD：与 _safe_get 同构的 SSRF 复核 + 跨主机剥离认证头。

    parallel_download 取文件大小必须先探 Content-Length；直接 requests.head 会
    在 302 到第三方 CDN 时把 Authorization 一起带过去，故复用逐跳处理。
    """
    from urllib.parse import urljoin
    cur_h = dict(headers or {})
    cur = validate(url) if validate else url
    for _ in range(6):
        r = requests.head(cur, headers=cur_h, allow_redirects=False, **kwargs)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
            nxt_raw = urljoin(cur, r.headers["Location"])
            cur_h = _strip_auth_on_cross_host(cur, nxt_raw, cur_h)
            nxt = validate(nxt_raw) if validate else nxt_raw
            r.close()
            cur = nxt
            continue
        return r
    raise UnsafeRedirect("下载链接重定向次数过多")


def stream_download(url, headers, dest, update=None, p0=0.0, p1=1.0,
                    label="", max_retry=20, max_bytes=None, validate=None,
                    expected_checksum=None, checksum_algo="md5", integrity="auto"):
    """支持断点续传（Range）与停滞重连的流式下载

    validate: 可选的 URL 校验回调（如 SSRF 防护），逐跳复核重定向。
    expected_checksum/checksum_algo: 官方 checksum（可选）；integrity: 本地完整性校验。
    """
    update = update or (lambda p, m="": None)
    tmp = dest + ".part"
    fp = _part_fingerprint(url)
    done = 0
    # 陈旧 .part 防护：仅当指纹匹配（同一源文件）才复用断点，否则丢弃重下。
    # 无 meta 的历史 .part 也丢弃，宁可重下也不拼接来源不明的数据。
    if os.path.exists(tmp):
        if _read_part_meta(tmp) == fp:
            done = os.path.getsize(tmp)
        else:
            try:
                os.remove(tmp)
            except OSError:
                pass
            _clear_part_meta(tmp)
    total = 0
    retries = 0
    while True:
        try:
            h = dict(headers)
            if done:
                h["Range"] = f"bytes={done}-"
            opened_at = time.time()
            with _safe_get(url, h, validate=validate, stream=True,
                           timeout=(30, 60)) as r:
                if r.status_code == 200 and done:
                    done = 0  # 服务端不支持续传，从头下载
                r.raise_for_status()
                if r.status_code == 206:
                    cr = r.headers.get("Content-Range", "")
                    # 必须校验服务端返回起点 == 本地断点，否则会把错误区间
                    # 数据拼到已有字节后，产出静默错位的文件。
                    start = int(cr.split(" ")[1].split("-")[0]) \
                        if cr.startswith("bytes ") and "-" in cr else None
                    if start is not None and start != done:
                        raise RuntimeError(
                            f"断点续传起点不一致：本地 {done}，服务端 {start}")
                    total = int(cr.split("/")[-1]) if "/" in cr else total
                else:
                    total = int(r.headers.get("Content-Length", 0)) or total
                if max_bytes and ((total and total > max_bytes) or done > max_bytes):
                    raise DownloadTooLarge(
                        f"下载内容超过 {max_bytes // (1024 ** 3)} GB 上限，已中止")
                if total and done >= total:
                    break
                with open(tmp, "ab" if done else "wb") as f:
                    _write_part_meta(tmp, fp)   # 记录归属，供下次续传比对
                    for chunk in r.iter_content(chunk_size=8 * 1024 * 1024):
                        f.write(chunk)
                        done += len(chunk)
                        if max_bytes and done > max_bytes:
                            raise DownloadTooLarge(
                                f"下载内容超过 {max_bytes // (1024 ** 3)} GB 上限，已中止")
                        now = time.time()
                        if now - opened_at > 2:
                            if total:
                                msg = (f"下载中 {label}：{done / 1e9:.2f} / "
                                       f"{total / 1e9:.2f} GB")
                                frac = min(done / total, 1.0)
                            else:
                                # 无 Content-Length：仍周期调 update 以响应取消，
                                # 进度用已下载字节的保守上界表示。
                                msg = f"下载中 {label}：{done / 1e9:.2f} GB"
                                frac = min(done / 1e9, 0.99)
                            update(p0 + (p1 - p0) * frac, msg)
                            opened_at = now
            if not total or done >= total:
                break
            update(p0, f"连接中断，自动续传（已下载 {done / 1e9:.2f} GB）…")
        except (TaskCancelled, DownloadTooLarge, UnsafeRedirect):
            raise
        except Exception as e:
            # 4xx（除超时/限流类）是确定性失败：404=文件不存在、403=无权访问，
            # 重试多少次结果都一样，立即抛出，避免"网络中断（HTTPError）第 N 次"假挂起
            if isinstance(e, requests.HTTPError) and e.response is not None:
                code = e.response.status_code
                if 400 <= code < 500 and code not in (408, 429):
                    raise RuntimeError(f"下载失败 HTTP {code}（该文件不可下载，"
                                       f"不重试）: {_safe_url(url)}") from e
            retries += 1
            if retries > max_retry:
                raise RuntimeError(f"下载多次失败: {e}（已下载 {done / 1e9:.2f} GB，"
                                   f"断点保留在 {tmp}，可重试续传）")
            update(p0, f"网络中断（{type(e).__name__}），10 秒后续传"
                       f"（第 {retries} 次）…")
            time.sleep(10)
    _finalize_download(tmp, dest, expected_checksum, checksum_algo, integrity)


def stream_download_once(url, headers, dest, update=None, p0=0.0, p1=1.0,
                         label="", max_retry=3, max_bytes=None,
                         expected_checksum=None, checksum_algo="md5",
                         integrity="auto"):
    """不支持 Range 的源（如 CDSE 整包下载）：单次流式落盘，失败从头重来"""
    update = update or (lambda p, m="": None)
    tmp = dest + ".part"
    last = None
    for attempt in range(max_retry):
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
            _clear_part_meta(tmp)
            with _safe_get(url, headers, stream=True, timeout=(30, 120)) as r:
                # 4xx（除 408/429）是确定性失败，重试无意义：立即抛出避免假挂起。
                # 必须用专用异常类在 except 分支直接透传，否则会被下面的
                # `except Exception` 再次捕获并 sleep 重试，快失败形同虚设。
                if r.status_code in (400, 401, 403, 404, 405, 410, 414, 451):
                    raise NonRetryableHTTP(
                        f"下载失败 HTTP {r.status_code}（文件不可访问，不重试）: {_safe_url(url)}")
                r.raise_for_status()
                total = int(r.headers.get("Content-Length", 0)) or 0
                done = 0
                opened_at = time.time()
                if max_bytes and total and total > max_bytes:
                    raise DownloadTooLarge(
                        f"下载内容超过 {max_bytes // (1024 ** 3)} GB 上限，已中止")
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(chunk_size=8 * 1024 * 1024):
                        f.write(chunk)
                        done += len(chunk)
                        if max_bytes and done > max_bytes:
                            raise DownloadTooLarge(
                                f"下载内容超过 {max_bytes // (1024 ** 3)} GB 上限，已中止")
                        if total and time.time() - opened_at > 2:
                            update(p0 + (p1 - p0) * min(done / total, 1.0),
                                   f"下载中 {label}：{done / 1e9:.2f} / "
                                   f"{total / 1e9:.2f} GB")
            _finalize_download(tmp, dest, expected_checksum, checksum_algo, integrity)
            return dest
        except (TaskCancelled, DownloadTooLarge, NonRetryableHTTP, UnsafeRedirect):
            raise
        except Exception as e:
            last = e
            if attempt < max_retry - 1:
                update(p0, f"连接中断（{type(e).__name__}），{10 * (attempt + 1)} 秒后"
                           f"重新下载（该源不支持断点续传）…")
                time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"下载失败：{last}")


def parallel_download(url, headers, dest, update=None, p0=0.0, p1=1.0, label="",
                      threads=8, block_size=8 * 1024 * 1024, max_retry=6,
                      min_size=16 * 1024 * 1024, stall_timeout=180,
                      expected_checksum=None, checksum_algo="md5", integrity="auto",
                      max_bytes=None, validate=None):
    """多连接分块 Range 下载：单连接被限速的源（如跨境 Azure Blob）可提速数倍

    - 小于 min_size 的文件仍走单连接 stream_download（避免小文件起线程的开销）
    - 每块独立重试，失败后从已写入位置续传（代理/网络抖动不会从头再来）
    - 无进度超过 stall_timeout 秒判定为失败，避免任务长时间挂住
    - 进度回调在主线程调用，用户取消（update 抛异常）会停止所有工作线程
    - max_bytes 上限与 stream_download 一致；validate 逐跳复核 SSRF，跨主机剥离认证头
    """
    update = update or (lambda p, m="": None)
    tmp = dest + ".part"
    try:
        h = _safe_head(url, headers, validate=validate, timeout=60)
        total = int(h.headers.get("Content-Length") or 0)
    except UnsafeRedirect:
        raise
    except Exception:
        total = 0
    if max_bytes and total and total > max_bytes:
        raise DownloadTooLarge(
            f"下载内容超过 {max_bytes // (1024 ** 3)} GB 上限，已中止")
    if total < min_size:
        return stream_download(url, headers, dest, update, p0, p1, label,
                               max_bytes=max_bytes, validate=validate,
                               expected_checksum=expected_checksum,
                               checksum_algo=checksum_algo, integrity=integrity)

    blocks = [(s, min(s + block_size, total) - 1)
              for s in range(0, total, block_size)]
    if os.path.exists(tmp):
        try:
            os.remove(tmp)
        except Exception:
            pass
    with open(tmp, "wb") as f:
        f.truncate(total)

    lock = threading.Lock()
    state = {"done": 0, "stop": False, "err": None, "failed": False,
             "fallback": False}

    def worker(rng):
        s, e = rng
        pos = s
        for attempt in range(max_retry):
            if state["stop"]:
                return
            try:
                # 逐跳可控 GET：跨主机重定向剥离 Authorization，防 Bearer 外泄；
                # validate 提供时对每跳做 SSRF 复核。
                with _safe_get(url, {**headers, "Range": f"bytes={pos}-{e}"},
                               validate=validate, stream=True, timeout=(30, 60)) as r:
                    if r.status_code == 200:
                        # 服务端忽略 Range：多块各自从 0 写入会错乱，整体回退单连接，
                        # 绝不能像旧版那样 pos==0 时静默接受 200 拼出错乱数据。
                        with lock:
                            state["fallback"] = True
                            state["stop"] = True
                        return
                    if r.status_code != 206:
                        if r.status_code in (403, 404):
                            # 确定性失败：立即停掉所有线程，不重试
                            with lock:
                                state["err"] = RuntimeError(
                                    f"HTTP {r.status_code}（文件不可下载）")
                                state["failed"] = True
                                state["stop"] = True
                            return
                        raise RuntimeError(f"HTTP {r.status_code}")
                    with open(tmp, "r+b") as f:
                        f.seek(pos)
                        for c in r.iter_content(1024 * 1024):
                            if state["stop"]:
                                return
                            f.write(c)
                            pos += len(c)
                            with lock:
                                state["done"] += len(c)
                                if max_bytes and state["done"] > max_bytes:
                                    state["err"] = DownloadTooLarge(
                                        f"下载内容超过 {max_bytes // (1024 ** 3)} GB 上限，已中止")
                                    state["failed"] = True
                                    state["stop"] = True
                                    return
                if pos > e:
                    return
                raise RuntimeError("连接提前结束，续传剩余部分")
            except (TaskCancelled, UnsafeRedirect, DownloadTooLarge) as ex:
                # 不可重试异常：透传给主线程并停掉所有工作线程
                with lock:
                    state["err"] = ex
                    state["stop"] = True
                return
            except Exception as ex:
                state["err"] = ex
                if attempt < max_retry - 1:
                    time.sleep(min(3 * (attempt + 1), 15))
        state["failed"] = True

    last_done, last_t = 0, time.time()
    with ThreadPoolExecutor(max_workers=min(threads, len(blocks))) as ex:
        futs = [ex.submit(worker, b) for b in blocks]
        while any(not f.done() for f in futs):
            time.sleep(1.5)
            with lock:
                done = state["done"]
                fatal = state["err"]
                fallback = state["fallback"]
            if isinstance(fatal, (TaskCancelled, UnsafeRedirect, DownloadTooLarge)):
                state["stop"] = True
                raise fatal
            if fallback:
                break
            if done > last_done:
                last_done, last_t = done, time.time()
            elif time.time() - last_t > stall_timeout:
                state["stop"] = True
                raise RuntimeError(f"下载停滞超过 {stall_timeout}s 已中止（{done}/{total} 字节）")
            try:
                update(p0 + (p1 - p0) * min(done / total, 1.0),
                       f"下载中 {label}：{done / 1e9:.2f} / {total / 1e9:.2f} GB")
            except BaseException:
                state["stop"] = True
                raise

    with lock:
        done = state["done"]
        fallback = state["fallback"]
        fatal = state["err"]
    if fallback:
        # 服务端不支持 Range：清掉半成品，回退单连接（不带 Range）重下
        try:
            os.remove(tmp)
        except OSError:
            pass
        _clear_part_meta(tmp)
        return stream_download(url, headers, dest, update, p0, p1, label,
                               max_bytes=max_bytes, validate=validate,
                               expected_checksum=expected_checksum,
                               checksum_algo=checksum_algo, integrity=integrity)
    if isinstance(fatal, (TaskCancelled, UnsafeRedirect, DownloadTooLarge)):
        raise fatal
    if state["failed"] or done < total:
        raise RuntimeError(f"多线程下载未完成（{done}/{total} 字节）：{state['err']}")
    _finalize_download(tmp, dest, expected_checksum, checksum_algo, integrity)
