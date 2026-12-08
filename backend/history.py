"""任务历史：下载与指数处理的持久化记录，可按原条件重放

设计要点
  · 每条记录同时保存「可重放的最小参数」与「结果摘要 / 产物列表」，所以服务重启后
    依然能重新下载或重新处理，不依赖内存里的任务对象。
  · 记录在任务创建时写入（状态 running），任务结束时由 tasks 的完成回调补全，
    读取时再与运行时任务对账（进度、状态、服务重启导致的断档）。
  · 存储 data/history.json，时间倒序，最多保留 CAP 条。
"""
import json
import os
import threading
import time
import uuid

from . import tasks as task_registry
from .config import DATA_DIR

CAP = 400
_PATH = os.path.join(DATA_DIR, "history.json")
_lock = threading.RLock()

KIND_LABEL = {"download": "下载", "process": "指数处理"}
STATUS_LABEL = {"running": "进行中", "done": "已完成", "failed": "失败",
                "cancelled": "已取消", "interrupted": "已中断"}
SOURCE_LABEL = {"sentinel": "哨兵-2", "landsat": "Landsat 8/9"}
MASK_LABEL = {"none": "关闭", "cloud": "常规", "strict": "严格"}


# ---------------- 存储 ----------------
def _load() -> list:
    try:
        with open(_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception as e:
        # 损坏时先把原文件改名保留，避免下次 _save 静默覆盖导致历史永久丢失。
        if os.path.exists(_PATH):
            bad = _PATH + ".corrupt-" + time.strftime("%Y%m%d%H%M%S")
            try:
                os.replace(_PATH, bad)
            except OSError:
                pass
        try:
            import logging
            logging.getLogger("rs-system.history").error(
                "历史文件损坏，已备份后重建（原文件保留）：%s；错误：%s", _PATH, e)
        except Exception:
            pass
        return []


def _save(items: list) -> None:
    os.makedirs(os.path.dirname(_PATH), exist_ok=True)
    tmp = _PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _PATH)


def _new_id() -> str:
    return f"{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4]}"


def _short(name: str, n: int = 34) -> str:
    name = str(name or "")
    return name if len(name) <= n else name[:n] + "…"


def _dir_size(path: str, max_files: int = 4000) -> int:
    """目录占用字节数（限制遍历数量，避免大目录拖慢历史列表）"""
    total, seen = 0, 0
    try:
        for root, _, files in os.walk(path):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass
                seen += 1
                if seen >= max_files:
                    return total
    except OSError:
        pass
    return total


# ---------------- 摘要文案 ----------------
def _title(kind: str, params: dict) -> str:
    p = params or {}
    if kind == "download":
        src = SOURCE_LABEL.get(p.get("source"), p.get("source") or "影像")
        name = p.get("name") or p.get("product_id") or "未命名产品"
        return f"{src} · {_short(name, 30)}"
    if kind == "process":
        idx = "+".join(p.get("indices") or []) or "指数"
        n = len(p.get("scene_ids") or [])
        return f"{idx} · {n} 景"
    return KIND_LABEL.get(kind, kind)


def _subtitle(kind: str, params: dict) -> str:
    p = params or {}
    if kind == "download":
        bits = []
        if p.get("date"):
            bits.append(str(p["date"])[:10])
        bits.append(f"格式 {p.get('format') or '默认'}")
        if p.get("dest"):
            bits.append(f"目录 {_short(p['dest'], 28)}")
        return " · ".join(bits)
    if kind == "process":
        opts = p.get("options") or {}
        bits = [f"掩膜 {MASK_LABEL.get(opts.get('mask') or 'cloud', '常规')}"]
        if opts.get("dilate"):
            bits.append(f"膨胀 {opts['dilate']}px")
        if opts.get("max_px"):
            bits.append(f"降采样上限 {opts['max_px']}")
        clip = p.get("clip") or {}
        if clip.get("name"):
            area = f" {clip['area_km2']}km²" if clip.get("area_km2") else ""
            bits.append(f"边界 {_short(clip['name'], 18)}{area}")
        if p.get("bbox"):
            bits.append("限 AOI 范围")
        return " · ".join(bits)
    return ""


# ---------------- 结果归档 ----------------
def _digest_download(result, params: dict):
    """下载结果 → (摘要, 产物)"""
    if not isinstance(result, dict):
        return None, []
    root = result.get("root")
    bands = result.get("bands") or {}
    size = _dir_size(root) if root else 0
    artifacts, preview = [], None
    if root:
        artifacts.append({"label": "影像目录", "path": root, "kind": "dir",
                          "size": size})
        for p in bands.values():
            if p.lower().endswith((".tif", ".tiff")):
                preview = p
                break
        if preview:
            artifacts.append({"label": "首个 GeoTIFF", "path": preview,
                              "kind": "file",
                              "size": os.path.getsize(preview) if os.path.exists(preview) else 0})
    summary = {"scene_id": result.get("scene_id"), "date": result.get("date") or "",
               "root": root, "size": size, "bands": len(bands),
               "format": params.get("format") or "默认"}
    return summary, artifacts


def _digest_process(result, params: dict):
    """处理结果 → (摘要, 产物)"""
    rows = result if isinstance(result, list) else []
    ok = [r for r in rows if isinstance(r, dict) and r.get("tif")]
    errs = [r for r in rows if isinstance(r, dict) and r.get("error")]
    dirs, seen = [], set()
    total = 0
    artifacts = []
    for r in ok:
        d = r.get("out_dir")
        if d and d not in seen:
            seen.add(d)
            dirs.append(d)
    for r in ok[:40]:
        p = r["tif"]
        try:
            size = os.path.getsize(p)
        except OSError:
            size = 0
        total += size
        artifacts.append({"label": f"{r.get('index')} · {_short(r.get('scene_id') or '', 22)}",
                          "path": p, "kind": "file", "size": size})
    for d in dirs[:4]:
        artifacts.append({"label": f"结果目录 · {_short(os.path.basename(d), 20)}",
                          "path": d, "kind": "dir", "size": 0})
    summary = {
        "count": len(ok),
        "failed": len(errs),
        "indices": sorted({r.get("index") for r in ok if r.get("index")}),
        "scenes": sorted({r.get("scene_id") for r in ok if r.get("scene_id")}),
        "out_dirs": dirs,
        "size": total,
        "errors": [{"index": e.get("index"), "scene_id": e.get("scene_id"),
                    "error": _short(e.get("error") or "", 160)} for e in errs[:6]],
    }
    return summary, artifacts


def _digest(kind: str, result, params: dict):
    if kind == "download":
        return _digest_download(result, params)
    if kind == "process":
        return _digest_process(result, params)
    return None, []


# ---------------- 写入 ----------------
def add(kind: str, params: dict, task_id: str | None = None, **meta) -> str:
    """新增一条记录（状态 running），返回记录 id"""
    params = params or {}
    entry = {
        "id": _new_id(),
        "kind": kind,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "started_ts": time.time(),
        "finished_at": None,
        "duration_s": None,
        "status": "running",
        "task_id": task_id,
        "title": _title(kind, params),
        "subtitle": _subtitle(kind, params),
        "params": params,
        "scene_ids": list(params.get("scene_ids") or []),
        "progress": 0.0,
        "message": "已排队",
        "result": None,
        "artifacts": [],
        "error": None,
    }
    entry.update(meta or {})
    with _lock:
        items = _load()
        items.insert(0, entry)
        _save(items[:CAP])
    # 极快的任务可能在写入记录前就已结束，这里补一次对账，避免记录停在「进行中」
    if task_id:
        t = task_registry.get_task(task_id)
        if t and t.get("status") in ("done", "failed", "cancelled"):
            on_task_finish(t)
    return entry["id"]


def _apply_task(entry: dict, task: dict) -> None:
    """把运行时任务状态写回记录"""
    status = task.get("status")
    entry["status"] = status
    entry["error"] = task.get("error")
    entry["progress"] = task.get("progress", entry.get("progress") or 0)
    if task.get("message"):
        entry["message"] = task["message"]
    if status in ("done", "failed", "cancelled"):
        entry["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        entry["duration_s"] = round(
            time.time() - float(task.get("created") or time.time()), 1)
    if status == "done":
        summary, artifacts = _digest(entry["kind"], task.get("result"),
                                     entry.get("params") or {})
        entry["result"] = summary
        entry["artifacts"] = artifacts
        if summary and summary.get("scene_id"):
            entry["scene_ids"] = [summary["scene_id"]]
        elif summary and summary.get("scenes"):
            entry["scene_ids"] = summary["scenes"]


def on_task_finish(task: dict) -> None:
    """由 tasks 的完成回调调用（任务进入终态时写回一次）"""
    tid = (task or {}).get("task_id")
    if not tid:
        return
    with _lock:
        items = _load()
        hit = False
        for e in items:
            if e.get("task_id") == tid:
                _apply_task(e, task)
                hit = True
                break
        if hit:
            _save(items)


# ---------------- 读取 ----------------
def _reconcile(items: list) -> bool:
    """把处于进行中的记录与运行时任务对账（进度/状态/服务重启断档）"""
    changed = False
    for e in items:
        if e.get("status") != "running":
            continue
        t = task_registry.get_task(e.get("task_id") or "")
        if not t:
            e["status"] = "interrupted"
            e["error"] = "服务重启或任务已丢失，最终状态未知"
            changed = True
            continue
        if t.get("progress") is not None:
            e["progress"] = t.get("progress")
        if t.get("message"):
            e["message"] = t["message"]
        if t.get("status") in ("running", "cancelling"):
            if t.get("status") == "cancelling":
                e["message"] = "正在取消…"
        else:
            _apply_task(e, t)
            changed = True
    return changed


def list_entries(kind: str | None = None, q: str | None = None,
                 limit: int = 120) -> list:
    with _lock:
        items = _load()
        if _reconcile(items):
            _save(items)
        out = items
    if kind and kind != "all":
        out = [e for e in out if e.get("kind") == kind]
    kw = (q or "").strip().lower()
    if kw:
        def hit(e):
            blob = " ".join([
                str(e.get("title") or ""), str(e.get("subtitle") or ""),
                " ".join(e.get("scene_ids") or []),
                str((e.get("params") or {}).get("product_id") or ""),
                " ".join((e.get("params") or {}).get("indices") or []),
            ]).lower()
            return kw in blob
        out = [e for e in out if hit(e)]
    return out[:max(1, min(int(limit or 120), 500))]


def get(entry_id: str) -> dict | None:
    with _lock:
        items = _load()
        if _reconcile(items):
            _save(items)
        for e in items:
            if e.get("id") == entry_id:
                return e
    return None


def remove(ids) -> int:
    ids = {ids} if isinstance(ids, str) else set(ids or [])
    if not ids:
        return 0
    with _lock:
        items = _load()
        kept = [e for e in items if e.get("id") not in ids]
        n = len(items) - len(kept)
        if n:
            _save(kept)
    return n


def clear(kind: str | None = None) -> int:
    """清空历史：kind 为空/all 时清全部，否则只清该类型"""
    with _lock:
        items = _load()
        if not kind or kind == "all":
            kept = []
        else:
            kept = [e for e in items if e.get("kind") != kind]
        n = len(items) - len(kept)
        if n:
            _save(kept)
    return n


def stats() -> dict:
    with _lock:
        items = _load()
    out = {"total": len(items), "download": 0, "process": 0,
           "running": 0, "failed": 0, "bytes": 0}
    for e in items:
        out["download" if e.get("kind") == "download" else "process"] += 1
        if e.get("status") == "running":
            out["running"] += 1
        if e.get("status") == "failed":
            out["failed"] += 1
        r = e.get("result") or {}
        try:
            out["bytes"] += int(r.get("size") or 0)
        except (TypeError, ValueError):
            pass
    return out
