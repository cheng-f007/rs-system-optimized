"""重试重复任务 Bug 回归（2026-12-07 紧急修复）。

现象：下载失败任务点「重试」后，失败任务被复制、界面多出任务。
根因：taskAction 重试成功分支只 taskEls.delete(id) 删 Map 映射、未删 DOM 节点；
      后端 /api/tasks 仍返回旧失败任务 → 下次 pollTasks 时 renderTask 判新重新
      appendChild，旧节点从未 remove、pruneTaskNodes 也遍历不到 → 永久重复节点。

修复：
  1) taskAction 重试分支不再删 taskEls/finalized 映射，交 renderTask 原地更新；
  2) 新增 onTaskActionClick 入口：in-flight 去重锁 + 按钮禁用，防连点重复建任务；
  3) fullSceneRetryFromCard 走任务级端点时也加去重锁。

本测试用「函数切片 + 成对断言」避免假通过：全仓有 20+ 处 .remove()，
裸字符串断言无法防住本 bug，须限定在重试相关函数作用域内。
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS = os.path.join(ROOT, "frontend", "app.js")


def _js():
    with open(JS, encoding="utf-8") as f:
        return f.read()


def _slice(start_marker, end_marker):
    js = _js()
    a = js.index(start_marker)
    b = js.index(end_marker, a)
    return js[a:b]


def test_no_mapping_delete_in_retry_action():
    """核心：taskAction 重试成功分支不得再删 taskEls/finalized 映射。

    删映射会让 renderTask 下次 poll 重建重复节点（本 bug 根因）。
    """
    seg = _slice("async function taskAction(id, action)", "/* 任务轮询")
    assert "taskEls.delete" not in seg, \
        "taskAction 不得删 taskEls 映射（会导致重试后失败任务重复）"
    assert "finalized.delete" not in seg, \
        "taskAction 不得删 finalized 集合"


def test_retry_uses_dedup_entry():
    """重试/整景重试按钮必须走带去重锁的 onTaskActionClick，而非裸 taskAction。"""
    js = _js()
    assert 'onTaskActionClick(e, t.task_id, "retry")' in js, \
        "重试按钮应走去重入口"
    assert 'onTaskActionClick(e, t.task_id, "retry-full-scene")' in js, \
        "整景重试按钮也应走去重入口"
    # 重试类按钮不得绕过去重入口裸调 taskAction（cancel 按钮可裸调，不需去重）
    seg = _slice("function renderTask(t)", "async function taskAction")
    assert 'addEventListener("click", () => taskAction(t.task_id, "retry"))' not in seg, \
        "重试按钮不得绕过去重入口直接调 taskAction"
    assert 'addEventListener("click", () => taskAction(t.task_id, "retry-full-scene"))' not in seg, \
        "整景重试按钮不得绕过去重入口直接调 taskAction"


def test_inflight_lock_declared_and_used():
    """去重锁必须声明，并在入口函数中 add/delete 配对使用。"""
    js = _js()
    assert "const actionInFlight = new Set()" in js, "应声明重试去重锁"
    seg = _slice("function onTaskActionClick", "async function taskAction")
    assert "actionInFlight.has(id)" in seg, "入口应检查在途锁"
    assert "actionInFlight.add(id)" in seg, "入口应加锁"
    assert "actionInFlight.delete(id)" in seg, "入口 finally 应解锁"
    # 加锁判断必须在按钮点击处理之前（防连点）
    assert seg.index("actionInFlight.has(id)") < seg.index("actionInFlight.add(id)")


def test_button_disabled_during_submit():
    """提交中按钮应禁用，防用户连点（连点是独立重复源）。"""
    seg = _slice("function onTaskActionClick", "async function taskAction")
    assert "btn.disabled = true" in seg, "提交时应禁用按钮"
    assert 'btn.textContent = "提交中…"' in seg, "提交中应有反馈文案"
    assert "btn.disabled = false" in seg, "结束时应恢复按钮"


def test_catch_rethrows_for_finally_cleanup():
    """taskAction 失败时应 rethrow，让入口 finally 解锁并恢复按钮。"""
    seg = _slice("async function taskAction(id, action)", "/* 任务轮询")
    assert "throw err" in seg, "失败应 rethrow 以便入口 finally 清理"


def test_full_scene_retry_from_card_uses_lock():
    """结果卡片整景重试走任务级端点时，也应有去重锁。"""
    seg = _slice("async function fullSceneRetryFromCard", "async function loadResults")
    assert "actionInFlight.has(hit.task_id)" in seg, \
        "结果卡片整景重试应检查在途锁"
    assert "actionInFlight.add(hit.task_id)" in seg and "actionInFlight.delete(hit.task_id)" in seg, \
        "结果卡片整景重试应加锁/解锁配对"


def test_no_unhandled_rejection_in_entry():
    """入口的 taskAction 调用应有 catch 兜底，避免未处理 Promise rejection。"""
    seg = _slice("function onTaskActionClick", "async function taskAction")
    assert "taskAction(id, action).catch(() => {})" in seg, \
        "入口应 catch 兜底，防止 console 未处理 rejection"
