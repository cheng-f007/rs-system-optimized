"""后台任务管理：有界线程池执行 + 进度查询 + 协作式取消 + 重试"""
import copy
import os
import threading
import traceback
import uuid
import time
from concurrent.futures import ThreadPoolExecutor

from . import task_store

# 并发上限可通过 RS_MAX_WORKERS 配置（默认 4），避免大批量任务打满线程/内存
_max_workers = max(1, min(32, int(os.environ.get("RS_MAX_WORKERS", "4") or 4)))
_executor = ThreadPoolExecutor(max_workers=_max_workers, thread_name_prefix="rs-task")
_executor_closed = False

_lock = threading.Lock()


def _get_executor() -> ThreadPoolExecutor:
    """获取任务池；服务重启（如测试里多次启动 lifespan）时自动重建"""
    global _executor, _executor_closed
    if _executor_closed:
        _executor = ThreadPoolExecutor(max_workers=_max_workers,
                                       thread_name_prefix="rs-task")
        _executor_closed = False
    return _executor
_tasks: dict = {}
# 任务函数与参数（不放入 task dict，避免 JSON 序列化问题）
_job_specs: dict = {}       # task_id -> (kind, payload, fn, args)
_cancel_events: dict = {}   # task_id -> threading.Event
_finish_hooks: list = []     # 任务进入终态时的回调列表（历史记录、链式任务等）
_task_factories: dict = {}   # kind -> fn(payload) -> (fn, args)，重启后重建作业用


def register_task_factory(kind: str, factory) -> None:
    """注册可由 payload 重建作业函数的工厂（进程重启后 retry 依赖它）"""
    _task_factories[kind] = factory


class TaskCancelled(Exception):
    """任务被用户取消"""


def set_finish_hook(fn) -> None:
    """注册任务完成回调（签名 fn(task_snapshot: dict)），可注册多个"""
    if fn not in _finish_hooks:
        _finish_hooks.append(fn)


def _notify_finish(task: dict) -> None:
    with _lock:
        snap = dict(task)
    for hook in list(_finish_hooks):
        try:
            hook(snap)
        except Exception:
            traceback.print_exc()


def _persist_locked(task: dict, force: bool = False) -> bool:
    """写入 SQLite 镜像（调用方须持 _lock）；进度高频更新按 1 秒节流。

    返回是否真正落盘：节流跳过时视为成功（无需落盘），实际写库失败时返回 False，
    供链式领取等需要持久性保证的调用方回滚内存标记。
    """
    now = time.time()
    if not force and now - _last_persist.get(task["task_id"], 0) < 1.0:
        return True
    _last_persist[task["task_id"]] = now
    return task_store.upsert(task)


_last_persist: dict = {}


def create_task(kind: str, payload: dict, fn, *args) -> str:
    task_id = uuid.uuid4().hex[:12]
    task = {
        "task_id": task_id,
        "kind": kind,           # download / process / search / schedule
        "payload": payload,
        "status": "running",    # running / cancelling / done / failed / interrupted
        "progress": 0.0,
        "message": "",
        "result": None,
        "error": None,
        "created": time.time(),
    }
    with _lock:
        _prune_locked()
        _tasks[task_id] = task
        _job_specs[task_id] = (kind, payload, fn, args)
        _cancel_events[task_id] = threading.Event()
        _persist_locked(task, force=True)

    def _run():
        try:
            try:
                def _update(p: float, msg: str = ""):
                    if _cancel_events[task_id].is_set():
                        raise TaskCancelled("任务已被用户取消")
                    with _lock:
                        task["progress"] = round(p, 2)
                        if msg:
                            task["message"] = msg
                        _persist_locked(task)
                # 统一约定：任务函数签名为 fn(*args, update)，进度回调在最后
                task["result"] = fn(*args, _update)
                with _lock:
                    task["status"] = "done"
                    task["progress"] = 1.0
                    _persist_locked(task, force=True)
            except TaskCancelled:
                with _lock:
                    task["status"] = "cancelled"
                    task["error"] = "已取消"
                    _persist_locked(task, force=True)
            except Exception as e:
                traceback.print_exc()
                with _lock:
                    task["status"] = "failed"
                    task["error"] = f"{type(e).__name__}: {e}"
                    _persist_locked(task, force=True)
        finally:
            _notify_finish(task)

    _get_executor().submit(_run)
    return task_id


def recover_tasks() -> None:
    """启动时恢复：未完成的任务标记 interrupted 并加载进查询接口，不自动重跑

    同时加载「已完成但链式后续未消费」的任务，供 scheduler.resume_chains 补跑。
    """
    task_store.init_db()
    with _lock:
        for t in task_store.recover_interrupted():
            _tasks[t["task_id"]] = t
            _cancel_events[t["task_id"]] = threading.Event()
            _last_persist[t["task_id"]] = time.time()
        for t in task_store.all_tasks():
            payload = t.get("payload") or {}
            chain = payload.get("chain") if isinstance(payload, dict) else None
            if t["status"] == "done" and chain and not payload.get("chain_done"):
                _tasks.setdefault(t["task_id"], t)
                _cancel_events.setdefault(t["task_id"], threading.Event())


def consume_chain(task_id: str) -> dict | None:
    """原子领取任务的链式后续：只成功领取一次，避免重启后重复触发。

    领取 = 在锁内判定 + 置位 chain_done + 强制落盘。只有落盘成功才算领取成功；
    落盘失败则回滚内存标记，避免"内存已消费但库里未消费"在重启后重复触发。
    返回链描述副本（深拷贝，避免调用方修改污染原任务 payload）。
    """
    with _lock:
        t = _tasks.get(task_id)
        if not t or t.get("status") != "done":
            return None
        payload = t.get("payload") or {}
        chain = payload.get("chain") if isinstance(payload, dict) else None
        if not chain or payload.get("chain_done"):
            return None
        chain_copy = copy.deepcopy(chain)
        had_flag = "chain_done" in payload
        prev_flag = payload.get("chain_done")
        payload["chain_done"] = True
        if not _persist_locked(t, force=True):
            # 写库失败：回滚内存标记，保证内存与 DB 视图一致
            if had_flag:
                payload["chain_done"] = prev_flag
            else:
                payload.pop("chain_done", None)
            return None
        return chain_copy


def submit(fn, *args):
    """把不遵循 fn(*args, update) 约定的内部作业投递到同一个有界任务池"""
    return _get_executor().submit(fn, *args)


def shutdown(wait: bool = True) -> None:
    """服务退出时关闭任务池；wait=True 等待已提交任务结束"""
    global _executor_closed
    _get_executor().shutdown(wait=wait)
    _executor_closed = True


def _chain_pending(t: dict) -> bool:
    """任务是否带着「已完成但尚未领取」的链：这类任务不能被 prune 清掉，
    否则服务重启补齐链路时会永久丢失后续处理。"""
    payload = t.get("payload") or {}
    return (t.get("status") == "done" and isinstance(payload, dict)
            and bool(payload.get("chain")) and not payload.get("chain_done"))


def _prune_locked(max_keep: int = 200, max_age_s: float = 24 * 3600) -> None:
    """清理已结束且过期的任务对象（须持有 _lock），避免长期运行内存无界增长。

    带未领取链的任务豁免清理：其链可能在服务重启后才被 resume_chains 补跑，
    提前从内存和 DB 同时删除会导致链路永久丢失。
    """
    now = time.time()
    finished = [tid for tid, t in _tasks.items()
                if t["status"] in ("done", "failed", "cancelled")
                and not _chain_pending(t)]
    stale = [tid for tid in finished
             if now - _tasks[tid].get("created", now) > max_age_s]
    # 即使不太旧，也只保留最近 max_keep 个终态任务
    if len(finished) > max_keep:
        finished.sort(key=lambda tid: _tasks[tid].get("created", 0))
        stale.extend(finished[:len(finished) - max_keep])
    for tid in set(stale):
        _tasks.pop(tid, None)
        _job_specs.pop(tid, None)
        _cancel_events.pop(tid, None)
        _last_persist.pop(tid, None)
        task_store.delete(tid)


def request_cancel(task_id: str) -> bool:
    with _lock:
        t = _tasks.get(task_id)
        if not t or t["status"] not in ("running",):
            return False
        t["status"] = "cancelling"
        _cancel_events[task_id].set()
        _persist_locked(t, force=True)
    return True


def retry_task(task_id: str, full_scene_retry: bool | None = None) -> str | None:
    """用原函数与参数创建新任务；进程重启后用注册的工厂按 payload 重建。

    full_scene_retry 不为 None 时强制覆盖新任务的整景重试标志——供「整景重试」
    入口使用：保留原任务全部参数与边界，只把计算模式切换为整景重试。
    """
    with _lock:
        spec = _job_specs.get(task_id)
    if spec:
        kind, payload, fn, args = spec
        # 深拷贝：新任务领取链/改进度时不得污染原任务 payload
        payload = copy.deepcopy(payload)
        args = copy.deepcopy(list(args))
        if full_scene_retry is not None:
            payload["full_scene_retry"] = bool(full_scene_retry)
            # run_indices 签名为 (scene_ids, indices, bbox, gopts, params,
            # clip, full_scene_retry, update)；args 存 update 之前的位置参数，
            # 故整景重试标志位于索引 6，兼容旧任务（仅 6 个位置参数）。
            if len(args) >= 7:
                args[6] = bool(full_scene_retry)
            else:
                args.append(bool(full_scene_retry))
    else:
        old = get_task(task_id)
        if not old:
            return None
        kind, payload = old.get("kind"), copy.deepcopy(old.get("payload") or {})
        factory = _task_factories.get(kind)
        if not factory:
            return None
        if full_scene_retry is not None:
            payload["full_scene_retry"] = bool(full_scene_retry)
        try:
            fn, args = factory(payload)
        except Exception:
            return None
    return create_task(kind, payload, fn, *args)


def get_task(task_id: str) -> dict | None:
    with _lock:
        t = _tasks.get(task_id)
        return dict(t) if t else None


def list_tasks() -> list:
    with _lock:
        return [dict(t) for t in _tasks.values()]
