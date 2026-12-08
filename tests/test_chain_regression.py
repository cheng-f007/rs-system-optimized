"""链式任务恢复回归：chain payload 落盘 / finish hook / 原子领取 / 重启补跑 / retry 语义"""
import json
import threading
import time

import pytest

from backend import scheduler as sched
from backend import task_store, tasks

CHAIN = {
    "kind": "process",
    "indices": ["ndvi"],
    "source": "schedule",
    "auto": "auto-task",
    "fallback_scene_id": "FALLBACK",
}


def _wait_done(tid, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = tasks.get_task(tid)
        if t and t["status"] in ("done", "failed", "cancelled"):
            return t
        time.sleep(0.01)
    raise AssertionError(f"任务 {tid} 未在 {timeout}s 内进入终态")


@pytest.fixture(autouse=True)
def iso(tmp_path, monkeypatch):
    """隔离全局单例：任务表、hook、工厂、DB 路径、调度开关。"""
    saved = {
        "_tasks": dict(tasks._tasks),
        "_job_specs": dict(tasks._job_specs),
        "_cancel_events": dict(tasks._cancel_events),
        "_last_persist": dict(tasks._last_persist),
        "_finish_hooks": list(tasks._finish_hooks),
        "_task_factories": dict(tasks._task_factories),
        "started": sched._started,
    }
    for attr in ("_tasks", "_job_specs", "_cancel_events", "_last_persist",
                 "_finish_hooks", "_task_factories"):
        getattr(tasks, attr).clear()
    monkeypatch.setattr(task_store, "DB_PATH", str(tmp_path / "tasks.sqlite3"))
    task_store.init_db()
    sched._started = False
    created, hist_calls = [], []
    # 不启动真实调度循环；create_task/hist.add 用轻量替身记录调用
    monkeypatch.setattr(sched, "_loop", lambda: None)
    monkeypatch.setattr(
        sched, "create_task",
        lambda k, p, fn, *a: (created.append((k, p)) or f"p{len(created)}"))
    monkeypatch.setattr(sched.hist, "add",
                        lambda *a, **kw: hist_calls.append((a, kw)))
    yield created, hist_calls
    # 恢复全局单例，避免污染其他测试模块
    for attr in ("_tasks", "_job_specs", "_cancel_events", "_last_persist",
                 "_finish_hooks", "_task_factories"):
        container = getattr(tasks, attr)
        container.clear()
        if isinstance(container, list):
            container.extend(saved[attr])
        else:
            container.update(saved[attr])
    sched._started = saved["started"]


def _mk_download(chain=True, result=None):
    payload = {"chain": dict(CHAIN)} if chain else {}
    return tasks.create_task(
        "download", payload,
        lambda u: result if result is not None else {"scene_id": "R"})


def test_A_chain_payload_persisted_and_serializable(iso, monkeypatch):
    created, _ = iso
    monkeypatch.setattr(
        sched, "_search",
        lambda it: [{"id": "S2X", "name": "SCENE", "date": "2026-01-01"}])
    monkeypatch.setattr(sched, "load_scenes", lambda: [])
    monkeypatch.setattr(sched, "get_default_format", lambda s: "GeoTIFF")
    monkeypatch.setattr(
        sched.coverage_mod, "filter_by_coverage",
        lambda items, bbox, min_cov: (items, 0))
    item = {"kind": "optical", "source": "sentinel", "bbox": [0, 0, 1, 1],
            "days": 30, "max_cloud": 20, "min_coverage": 100, "limit": 5,
            "auto_download": True, "auto_indices": ["ndvi"], "name": "auto-task"}
    summary = sched._run_optical(item)
    dl = [p for k, p in created if k == "download"]
    assert len(dl) == 1
    payload = dl[0]
    assert json.dumps(payload)                      # 必须可 JSON 序列化
    assert payload["chain"]["indices"] == ["ndvi"]
    assert payload["chain"]["auto"] == "auto-task"
    assert payload["chain"]["fallback_scene_id"] == "SCENE"
    assert "chain_done" not in payload              # 初始未消费
    assert "自动计算" in summary


def test_B_hook_once_on_done_only(iso):
    created, calls = iso
    tid = _mk_download()
    t = _wait_done(tid)
    assert t["status"] == "done"
    sched._on_task_finish(t)
    assert len(created) == 1 and created[0][0] == "process"
    assert any(a and a[0] == "process" for a, _ in calls)
    sched._on_task_finish(t)                        # 幂等：链已消费
    assert len(created) == 1
    # 失败 / 取消 / 不存在的任务一律不触发
    for st in ("failed", "cancelled"):
        sched._on_task_finish({"task_id": "none", "status": st,
                               "payload": {"chain": dict(CHAIN)}})
    assert len(created) == 1


def test_C_consume_chain_atomic(iso):
    tid = _mk_download()
    _wait_done(tid)
    out = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        out.append(tasks.consume_chain(tid))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for x in threads:
        x.start()
    for x in threads:
        x.join()
    assert sum(r is not None for r in out) == 1
    assert tasks.get_task(tid)["payload"]["chain_done"] is True
    assert tasks.consume_chain(tid) is None


def test_D_restart_resume_and_prune_exempt(iso):
    created, _ = iso
    old = time.time() - 90000
    for i in range(2):
        task_store.upsert({
            "task_id": f"c{i}", "kind": "download",
            "payload": {"chain": dict(CHAIN)}, "status": "done",
            "progress": 1, "message": "", "result": {"scene_id": f"R{i}"},
            "error": None, "created": old})
    tasks._tasks.clear()
    tasks.recover_tasks()
    assert {"c0", "c1"} <= set(tasks._tasks)
    # prune 压力：老任务且终态数超限；未消费链任务应豁免
    for i in range(250):
        tasks._tasks[f"f{i}"] = {"task_id": f"f{i}", "status": "done",
                                 "created": old, "payload": {}}
    tasks._prune_locked()
    assert "c0" in tasks._tasks and "c1" in tasks._tasks
    assert not any(f"f{i}" in tasks._tasks for i in range(250))
    # 重启补跑链，且幂等
    sched.resume_chains()
    assert len(created) == 2 and all(k == "process" for k, _ in created)
    sched.resume_chains()
    assert len(created) == 2


def test_E_scene_id_prefers_result_then_fallback(iso):
    created, _ = iso
    tid = _mk_download(result={"scene_id": "RESULT"})
    sched._on_task_finish(_wait_done(tid))
    assert created[0][1]["scene_id"] == "RESULT"
    tid2 = _mk_download(result={"no": "sid"})
    sched._on_task_finish(_wait_done(tid2))
    assert created[1][1]["scene_id"] == "FALLBACK"


def test_F_retry_deepcopy_and_chain_semantics(iso):
    created, _ = iso
    tasks.register_task_factory("download", lambda p: (lambda u: {"scene_id": "NEW"}, ()))
    # 未领取链的任务：retry 保留 chain，可再次触发
    tid = _mk_download()
    _wait_done(tid)
    new = tasks.retry_task(tid)
    assert new is not None and new != tid
    p_new = tasks.get_task(new)["payload"]
    assert p_new.get("chain") == CHAIN and not p_new.get("chain_done")
    # 深拷贝：改新任务 payload 不得污染原任务
    p_new["chain"]["indices"] = ["ndvi", "evi"]
    assert tasks.get_task(tid)["payload"]["chain"]["indices"] == ["ndvi"]
    # 首次触发链
    sched._on_task_finish(_wait_done(new))
    assert len(created) == 1
    # 已领取链（chain_done=True）的任务 retry 后不再重复触发
    new2 = tasks.retry_task(new)
    sched._on_task_finish(_wait_done(new2))
    assert len(created) == 1
