"""任务状态轻量持久层：SQLite + WAL，避免重启后任务完全丢失。

设计原则：
- 任务函数与参数（闭包）不可序列化，故只持久化可 JSON 化的状态快照；
- 重启时把 running/cancelling 标记为 interrupted，不自动重跑（避免重启风暴）；
- 内存中 _tasks 仍是唯一热路径，DB 只做同步镜像，失败不影响主流程。
"""
import json
import os
import sqlite3
import threading
import time

from .config import DATA_DIR

DB_PATH = os.path.join(DATA_DIR, "tasks.sqlite3")
_lock = threading.RLock()

_FIELDS = ("task_id", "kind", "payload", "status", "progress", "message",
           "result", "error", "created", "updated")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _lock:
        with _connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    kind TEXT, payload TEXT, status TEXT,
                    progress REAL, message TEXT, result TEXT, error TEXT,
                    created REAL, updated REAL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")


def _dump(v) -> str | None:
    if v is None:
        return None
    return json.dumps(v, ensure_ascii=False, default=str)


def upsert(task: dict) -> bool:
    """写入任务镜像，返回是否成功落盘。

    调用方（如链式任务领取）需要据此判断内存标记是否已可靠持久化；
    单纯的任务运行不依赖返回值，写库失败仍不能影响主流程。
    """
    with _lock:
        try:
            with _connect() as conn:
                conn.execute("""
                    INSERT INTO tasks (task_id, kind, payload, status, progress,
                                       message, result, error, created, updated)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(task_id) DO UPDATE SET
                        kind=excluded.kind, payload=excluded.payload,
                        status=excluded.status, progress=excluded.progress,
                        message=excluded.message, result=excluded.result,
                        error=excluded.error, created=excluded.created,
                        updated=excluded.updated
                """, (task.get("task_id"), task.get("kind"), _dump(task.get("payload")),
                      task.get("status"), float(task.get("progress") or 0),
                      task.get("message") or "", _dump(task.get("result")),
                      task.get("error"), float(task.get("created") or time.time()),
                      time.time()))
            return True
        except Exception:
            return False  # 持久化失败不能影响任务运行，但需让调用方知晓


def _row_to_dict(row) -> dict:
    d = dict(row)
    for k in ("payload", "result"):
        v = d.get(k)
        if v:
            try:
                d[k] = json.loads(v)
            except Exception:
                d[k] = None
        else:
            d[k] = None
    d.pop("updated", None)
    return d


def get(task_id: str) -> dict | None:
    with _lock:
        try:
            with _connect() as conn:
                row = conn.execute("SELECT * FROM tasks WHERE task_id=?",
                                   (task_id,)).fetchone()
            return _row_to_dict(row) if row else None
        except Exception:
            return None


def all_tasks() -> list:
    with _lock:
        try:
            with _connect() as conn:
                rows = conn.execute("SELECT * FROM tasks ORDER BY created DESC").fetchall()
            return [_row_to_dict(r) for r in rows]
        except Exception:
            return []


def recover_interrupted() -> list:
    """启动时一次性把未完成 tasks 标为 interrupted，返回可展示的快照列表"""
    with _lock:
        try:
            with _connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE status IN ('running','cancelling')"
                ).fetchall()
                for r in rows:
                    conn.execute(
                        "UPDATE tasks SET status='interrupted', error=?, updated=? "
                        "WHERE task_id=?",
                        ("服务重启导致任务中断，请在历史记录中重跑（不会自动重跑）",
                         time.time(), r["task_id"]))
            out = []
            for r in rows:
                d = _row_to_dict(r)
                d["status"] = "interrupted"
                d["error"] = "服务重启导致任务中断，请在历史记录中重跑（不会自动重跑）"
                out.append(d)
            return out
        except Exception:
            return []


def delete(task_id: str) -> None:
    with _lock:
        try:
            with _connect() as conn:
                conn.execute("DELETE FROM tasks WHERE task_id=?", (task_id,))
        except Exception:
            pass


def prune(max_keep: int = 200, max_age_s: float = 24 * 3600) -> None:
    with _lock:
        try:
            now = time.time()
            with _connect() as conn:
                conn.execute(
                    "DELETE FROM tasks WHERE status IN "
                    "('done','failed','cancelled','interrupted') AND created < ?",
                    (now - max_age_s,))
                conn.execute("""
                    DELETE FROM tasks WHERE task_id IN (
                        SELECT task_id FROM tasks WHERE status IN
                        ('done','failed','cancelled','interrupted')
                        ORDER BY created DESC LIMIT -1 OFFSET ?
                    )
                """, (max_keep,))
        except Exception:
            pass
