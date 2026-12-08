"""压缩包安全解压（ZIP / TAR），供哨兵与 Landsat 下载共用"""
import os
import shutil
import tarfile
import zipfile

# 解压资源限额：防止「解压炸弹」（超大文件 / 海量条目 / 超高压缩比）
MAX_TOTAL_BYTES = 8 * 1024 ** 3   # 解压后总大小上限 8 GB
MAX_ENTRIES = 20000               # 条目数上限
MAX_RATIO = 300                   # 解压后总字节 / 压缩包字节 上限


class ArchiveTooLarge(RuntimeError):
    """解压请求超过安全资源限额"""


def _norm_member(name: str) -> str:
    """统一反斜杠为正斜杠，避免 Windows 风格 ..\\ 绕过检查"""
    return (name or "").replace("\\", "/")


def _within(base: str, target: str) -> bool:
    """用 realpath + commonpath 判定 target 是否位于 base 内（含 base 自身）"""
    base_real = os.path.realpath(base)
    try:
        return os.path.commonpath([base_real, os.path.realpath(target)]) == base_real
    except (ValueError, OSError):
        return False


def _safe(name: str, out_dir: str) -> bool:
    """条目名安全校验：拒绝绝对路径、盘符与 ..，并要求最终位置仍在 out_dir 内"""
    name = _norm_member(name)
    if not name or name.startswith("/") or os.path.isabs(name):
        return False
    first = name.split("/")[0]
    if ":" in first:               # Windows 盘符 / ADS
        return False
    parts = name.split("/")
    if any(p == ".." for p in parts):
        return False
    return _within(out_dir, os.path.join(out_dir, name))


def _check_limits(total: int, count: int, packed: int) -> None:
    if count > MAX_ENTRIES:
        raise ArchiveTooLarge(f"压缩包条目数超过上限 {MAX_ENTRIES}")
    if total > MAX_TOTAL_BYTES:
        raise ArchiveTooLarge(f"解压后总大小超过上限 {MAX_TOTAL_BYTES // (1024 ** 3)} GB")
    if packed > 0 and total / packed > MAX_RATIO:
        raise ArchiveTooLarge(f"压缩比超过上限 {MAX_RATIO}:1，疑似解压炸弹")


def extract_archive(path: str, out_dir: str) -> str:
    """解压到 out_dir，返回实际输出目录（压缩包顶层只有一个文件夹时返回该文件夹）

    解压前先按 total size / 条目数 / 压缩比做资源限额校验，超限时抛异常并清理
    已创建的输出目录，避免磁盘被解压炸弹占满。
    """
    existed = os.path.isdir(out_dir)
    before = set(os.listdir(out_dir)) if existed else set()
    os.makedirs(out_dir, exist_ok=True)
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                infos = z.infolist()
                _check_limits(sum(i.file_size for i in infos), len(infos),
                              os.path.getsize(path))
                for info in infos:
                    if not _safe(info.filename, out_dir):
                        raise RuntimeError(f"压缩包内含非法路径：{info.filename}")
                z.extractall(out_dir, members=infos)
        elif tarfile.is_tarfile(path):
            with tarfile.open(path) as t:
                members = []
                total = 0
                for m in t.getmembers():
                    if not _safe(m.name, out_dir):
                        raise RuntimeError(f"压缩包内含非法路径：{m.name}")
                    # 仅解压文件与目录，跳过设备/链接等特殊条目
                    if m.isreg() or m.isdir():
                        members.append(m)
                        if m.isreg():
                            total += m.size
                _check_limits(total, len(members), os.path.getsize(path))
                try:
                    t.extractall(out_dir, members=members, filter="data")
                except TypeError:  # Python < 3.12 不支持 filter 参数
                    t.extractall(out_dir, members=members)
        else:
            raise RuntimeError(f"无法识别的压缩格式：{os.path.basename(path)}")
    except Exception:
        # 只清理本次新建的内容：out_dir 可能已存在其他期数据，
        # rmtree(out_dir) 会连带删除无关文件（报告 P0#10）。
        for name in os.listdir(out_dir):
            if name in before:
                continue
            p = os.path.join(out_dir, name)
            try:
                shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) \
                    else os.remove(p)
            except OSError:
                pass
        raise

    entries = [e for e in os.listdir(out_dir) if not e.startswith(".")]
    if len(entries) == 1:
        only = os.path.join(out_dir, entries[0])
        if os.path.isdir(only):
            return only
    return out_dir


def cleanup_partials(root: str) -> None:
    """清理残留的 .part 临时文件"""
    for dirpath, _, files in os.walk(root):
        for fn in files:
            if fn.endswith(".part"):
                try:
                    os.remove(os.path.join(dirpath, fn))
                except Exception:
                    pass


def remove_tree(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)
