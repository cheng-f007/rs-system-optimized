"""下载完整性校验：官方 checksum（有则校验）+ 文件级可打开性校验。

- 官方 checksum 可得时才传 expected；不可得时仍做 ZIP/栅格可打开性校验。
- 校验失败抛 ChecksumMismatch，下载器会删除 .part 并交上层重试。
- BLAKE3 是可选依赖（pip install blake3）：标准库 hashlib 不含 blake3，
  且 blake2b/blake2s 与 BLAKE3 校验值不兼容，绝不可互相冒充；缺包时
  官方 BLAKE3 条目会被安全跳过，退化为本地完整性校验，不阻断下载。

无官方校验值时的可审计策略（GF/CRESDA/Planetary Computer 等）：
  1) 校验结果以结构化日志记录：文件、大小、算法、是否官方值、完整性类型、状态；
  2) 运行期记录下载产物路径与目录大小（history._digest_download）；
  3) 失败删除 .part、抛 ChecksumMismatch，由任务错误字段持久化，可追溯。
"""
import hashlib
import json
import logging
import os
import re
import tarfile
import time
import zipfile

try:
    import rasterio
except ImportError:
    rasterio = None

# BLAKE3 可选依赖：import 时绑定能力标志，便于测试用 monkeypatch 模拟缺包
try:
    import blake3 as _blake3
    _BLAKE3_OK = True
except ImportError:
    _blake3 = None
    _BLAKE3_OK = False

logger = logging.getLogger("rs-system.checksum")


class ChecksumMismatch(RuntimeError):
    """下载文件校验不通过"""


_ALGOS = {"md5", "sha1", "sha256", "sha512"}
if _BLAKE3_OK:
    _ALGOS.add("blake3")
# 64 位歧义（SHA-256 / BLAKE3）：仅在没有官方声明时按长度推断为 SHA-256
_LEN_ALGO = {32: "md5", 40: "sha1", 64: "sha256", 128: "sha512"}


def blake3_available() -> bool:
    """当前环境是否可校验 BLAKE3"""
    return _BLAKE3_OK


def normalize_algo(declared: str | None) -> str | None:
    """把来源声明的算法名归一为内部算法名；无法识别或 BLAKE3 缺包返回 None。

    只信任明确声明：64 位既可能是 SHA-256 也可能是 BLAKE3，不能按长度猜。
    """
    s = re.sub(r"[^a-z0-9]", "", str(declared or "").lower())
    if s == "md5":
        return "md5"
    if s == "sha1":
        return "sha1"
    if s == "sha256":
        return "sha256"
    if s == "sha512":
        return "sha512"
    if s == "blake3":
        return "blake3" if _BLAKE3_OK else None
    return None


def detect_algo(expected: str | None, default: str = "md5",
                declared: str | None = None) -> str:
    """判定校验算法：来源声明 > 长度推断 > default。

    保留长度推断以兼容 USGS M2M（只给值不给算法名，SHA-512 为 128 位）。
    官方明确声明 BLAKE3 但环境缺包时返回 default；调用方应通过
    pick_official_checksum 放弃官方校验，不得把 BLAKE3 值当 SHA-256 比对。
    """
    norm = normalize_algo(declared)
    if norm:
        return norm
    s = (expected or "").strip().lower()
    if len(s) in _LEN_ALGO and all(c in "0123456789abcdef" for c in s):
        return _LEN_ALGO[len(s)]
    return default


def pick_official_checksum(value) -> tuple[str | None, str]:
    """从来源 Checksum 字段挑一个当前环境可验证的 (值, 算法)。

    value 可能是字符串（旧接口）、dict（单条）或 list（CDSE OData 当前格式）。
    明确声明且可验证的算法优先；声明了但不可验证（如 BLAKE3 缺包）的条目
    直接跳过，绝不按长度兜底，避免把 BLAKE3 值误当 SHA-256。
    全部不可验证时返回 (None, "md5")，调用方仅做本地完整性校验。
    """
    if isinstance(value, str):
        val = value.strip().lower()
        return (val, detect_algo(val)) if val else (None, "md5")
    entries = [value] if isinstance(value, dict) else value
    if not isinstance(entries, list):
        return None, "md5"
    for e in entries:
        if not isinstance(e, dict):
            continue
        algo = normalize_algo(e.get("Algorithm"))
        val = str(e.get("Value") or "").strip().lower()
        if algo and val:
            return val, algo
    # 旧条目无 Algorithm 字段才按长度推断；有声明但不可验证的不在此兜底
    for e in entries:
        if not isinstance(e, dict) or str(e.get("Algorithm") or "").strip():
            continue
        val = str(e.get("Value") or "").strip().lower()
        if val:
            return val, detect_algo(val)
    return None, "md5"


def hash_file(path: str, algo: str = "md5", chunk: int = 8 * 1024 * 1024) -> str:
    algo = (algo or "md5").lower()
    if algo not in _ALGOS:
        raise ValueError(f"不支持的校验算法：{algo}")
    if algo == "blake3":
        if not _BLAKE3_OK:
            raise ValueError("BLAKE3 校验需要可选依赖 blake3（pip install blake3）")
        h = _blake3.blake3()          # 不用 hashlib.new：标准库无 blake3
    else:
        h = hashlib.new(algo)
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest().lower()


def detect_container_kind(path: str) -> str:
    """按文件头魔数识别真实容器格式，而非依赖扩展名。

    背景：USGS Landsat C2 官方整包是 .tar.gz，但历史代码统一命名为 .zip，
    按扩展名校验会用 zipfile.is_zipfile 误判合法 tar.gz 为「ZIP 结构损坏」。
    文件已完整下载、hash 也正确，死在校验类别错配。这里以魔数判定真实格式：
      - PK\\x03\\x04 / PK\\x05\\x06（空归档）→ zip
      - \\x1f\\x8b（gzip）→ tar.gz（再以 tarfile.is_tarfile 复核）
      - 偏移 257 处 ustar 魔数 → tar（未压缩的纯 tar 归档）
      - 其他 → none（未知二进制，不做容器结构校验）

    关键：USGS Landsat C2 官方整包有「.tar.gz」也有「纯 .tar」两种形态
    （EarthExplorer 网页下载多为纯 .tar），本系统一律保存为 .zip 后缀。
    若纯 tar 识别为 none，verify_file 会因扩展名是 .zip 回退到 zip 校验，
    对纯 tar 必然误报「ZIP 结构损坏」——这正是用户"网页能下、系统失败"的根因。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(4)
            is_tar = False
            if len(head) < 4:
                # 短文件：直接复核
                is_tar = tarfile.is_tarfile(path)
            else:
                f.seek(257)
                magic = f.read(5)
                # POSIX ustar 魔数为 b"ustar"；GNU tar 也兼容该偏移
                is_tar = magic == b"ustar" or tarfile.is_tarfile(path)
    except OSError:
        return "none"
    except Exception:
        is_tar = False
    if head[:2] in (b"PK",):
        return "zip"
    if head[:2] == b"\x1f\x8b":
        return "tar.gz" if tarfile.is_tarfile(path) else "gzip"
    # 纯 tar：偏移 257 的 ustar 魔数，或 tarfile 复核通过
    if is_tar:
        return "tar"
    return "none"


def verify_file(path: str, expected: str | None = None,
                algo: str = "md5", integrity: str = "auto") -> None:
    """校验落盘文件；expected 为空时只做本地完整性校验。

    integrity: auto（按文件魔数判断 zip/tar.gz/栅格）/ zip / raster / none
    校验种类一律以真实内容为准，绝不再按扩展名推断——这是 tar.gz 被误判的根源。
    """
    # 0 字节文件一律判失败：此前 total=0 会直接 break 落盘，integrity=none 时
    # 审计还记 ok=True，空文件被当成下载成功（可靠性专家确认为数据正确性风险）。
    try:
        if os.path.getsize(path) <= 0:
            err = "文件为空（0 字节），判定下载失败"
            _audit(path, expected, algo, "empty", False, err)
            raise ChecksumMismatch(err)
    except OSError as e:
        _audit(path, expected, algo, "missing", False, str(e))
        raise ChecksumMismatch(f"文件不存在或无法读取：{e}") from e

    if expected:
        want = str(expected).strip().lower()
        got = hash_file(path, algo)
        if got != want:
            _audit(path, expected, algo, "hash", False,
                   f"期望 {want[:16]}… 实际 {got[:16]}…")
            raise ChecksumMismatch(
                f"校验失败（{algo} 期望 {want[:16]}…，实际 {got[:16]}…）")

    if integrity == "none":
        _audit(path, expected, algo, "none", True)
        return
    kind = integrity
    if integrity == "auto":
        kind = detect_container_kind(path)
        # 下载中的临时文件是 <name>.zip.part：按去掉 .part 后的真实扩展名判断，
        # 否则魔数识别为 none 时无法回退到 zip 严格校验。
        base = path[:-5] if path.lower().endswith(".part") else path
        ext = os.path.splitext(base)[1].lower()
        if kind in ("gzip", "none"):
            # 栅格（.tif）走 rasterio
            if ext in (".tif", ".tiff", ".jp2") and rasterio is not None:
                kind = "raster"
            elif kind == "none" and ext in (".zip", ".tar.gz", ".tgz", ".gz"):
                # 扩展名声明是压缩包，魔数却不认识：确属损坏，退回 zip 严格校验
                # 让它抛出「结构损坏」，避免把坏包当成功下载。
                kind = "zip"
            else:
                kind = "none"
    if kind == "zip":
        if not zipfile.is_zipfile(path):
            err = "ZIP 结构损坏，无法通过完整性校验"
            _audit(path, expected, algo, kind, False, err)
            raise ChecksumMismatch(err)
        # is_zipfile 只读中央目录：CRC 错/数据区截断的坏包会通过，
        # 之后解压失败又不删包 → 每次重下都命中同一个坏包，永久失败。
        # testzip() 逐成员校验 CRC，无官方 checksum 时必须做，有 hash 时
        # hash 已覆盖数据完整性，可跳过以免整包重复解压。
        if not expected:
            try:
                with zipfile.ZipFile(path) as z:
                    bad = z.testzip()
                if bad is not None:
                    err = f"ZIP CRC 校验失败：{bad}"
                    _audit(path, expected, algo, kind, False, err)
                    raise ChecksumMismatch(err)
            except ChecksumMismatch:
                raise
            except Exception as e:
                err = f"ZIP CRC 校验异常：{type(e).__name__}: {e}"
                _audit(path, expected, algo, kind, False, err)
                raise ChecksumMismatch(err) from e
    if kind in ("tar.gz", "tar"):
        label = "TAR.GZ" if kind == "tar.gz" else "TAR"
        if not tarfile.is_tarfile(path):
            err = f"{label} 结构损坏，无法通过完整性校验"
            _audit(path, expected, algo, kind, False, err)
            raise ChecksumMismatch(err)
        # is_tarfile 只读文件头：被截断的归档（尾部波段缺失）仍可能通过。
        # 深度校验：遍历全部成员并逐个读到 EOF，确认解压流完整无截断。
        # 仅在无官方 checksum（expected 为空）时做，避免与 hash 校验重复开销。
        # 纯 tar（mode="r:"）与 tar.gz（mode="r:*"）都支持。
        if not expected:
            try:
                mode = "r:*" if kind == "tar.gz" else "r:"
                with tarfile.open(path, mode=mode) as tf:
                    for member in tf.getmembers():
                        if not member.isfile():
                            continue
                        f = tf.extractfile(member)
                        if f is None:
                            continue
                        while f.read(1024 * 1024):
                            pass
                        f.close()
            except Exception as e:
                err = f"{label} 成员不完整（疑似截断）：{type(e).__name__}: {e}"
                _audit(path, expected, algo, kind, False, err)
                raise ChecksumMismatch(err) from e
    if kind == "raster":
        try:
            with rasterio.open(path) as ds:
                if ds.width < 1 or ds.height < 1 or ds.count < 1:
                    raise ChecksumMismatch("影像尺寸/波段数异常")
        except ChecksumMismatch as e:
            _audit(path, expected, algo, kind, False, str(e))
            raise
        except Exception as e:
            err = f"影像文件无法打开：{type(e).__name__}: {e}"
            _audit(path, expected, algo, kind, False, err)
            raise ChecksumMismatch(err) from e
    _audit(path, expected, algo, kind, True)


_AUDIT_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "checksum_audit.jsonl")
_AUDIT_MAX = 2000  # 轮转上限，避免审计文件无界增长


def _audit(path: str, expected: str | None, algo: str, kind: str,
           ok: bool, error: str | None = None) -> None:
    """校验结果审计：日志 + append-only JSONL（可追溯、不受 history CAP 截断）。

    无官方校验值时 official=0，表明仅做了本地完整性校验。
    审计写入失败不能影响下载主流程。
    """
    size = os.path.getsize(path) if os.path.exists(path) else 0
    official = 1 if expected else 0
    logger.info("下载校验%s：file=%s size=%d algo=%s official=%d integrity=%s%s",
                "通过" if ok else "失败", os.path.basename(path), size,
                algo if expected else "none", official, kind,
                f" error={error}" if error else "")
    try:
        rec = {"ts": round(time.time(), 3), "file": os.path.basename(path),
               "size": size, "algo": algo if expected else "none",
               "official": official, "integrity": kind, "ok": bool(ok)}
        if error:
            rec["error"] = error
        with open(_AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        # 轻量轮转：超限保留尾部一半
        with open(_AUDIT_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > _AUDIT_MAX:
            with open(_AUDIT_FILE, "w", encoding="utf-8") as f:
                f.writelines(lines[-_AUDIT_MAX // 2:])
    except Exception:
        pass  # 审计失败不影响下载
