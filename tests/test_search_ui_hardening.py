"""检索下载前端加固回归（多专家会诊本轮 4 项 UI 修复）：

1) L1 提示仅在「空结果」时红字报根因；有结果时不覆盖成功计数，改轻量提示。
2) 勾选状态用 Set 按 lastResults 稳定索引持久化，筛选/排序重建表格不丢勾选；
   批量下载从 Set 读取。
3) 灯箱/卷帘统一关闭入口（_lightboxCleanup），修复监听器叠加泄漏；灯箱图片 onerror 占位。
4) loadResults 用请求代数（_resultLoadGen），过期响应不渲染，修复切任务/连点竞态。

用静态契约断言固化，避免未来回归。
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS = os.path.join(ROOT, "frontend", "app.js")


def _js():
    with open(JS, encoding="utf-8") as f:
        return f.read()


# ---------- 修复 1：L1 提示仅空结果 ----------
def test_l1_hint_only_on_empty_results():
    js = _js()
    assert "if (!data.length && l1Hint)" in js, \
        "L1 根因提示应仅在无结果时显示"
    # 有结果的分支应带轻量提示（l1Hint 参与计数展示）
    assert "l1Hint ?" in js, "有结果时应显示轻量提示而非覆盖计数"


# ---------- 修复 2：勾选持久化 ----------
def test_selection_persists_via_set():
    js = _js()
    assert "const selectedRows = new Set()" in js
    # checkbox 渲染时按 Set 恢复勾选
    assert 'selectedRows.has(i) ? " checked" : ""' in js
    # change 委托写回 Set
    assert 'selectedRows.add(i)' in js and 'selectedRows.delete(i)' in js
    # 批量下载从 Set 读取，而非 DOM :checked
    seg = js[js.index("async function downloadSelected"):]
    seg = seg[:seg.index("st.dataset.busy = \"1\"", seg.index("async function downloadSelected"))]
    assert "[...selectedRows]" in seg, \
        "批量下载应从 selectedRows 读取，避免筛选隐藏行后丢失目标"


# ---------- 修复 3：灯箱监听器泄漏 + 裂图兜底 ----------
def test_lightbox_cleanup_unified():
    js = _js()
    assert "let _lightboxCleanup = null" in js
    # closeLightbox 调用 cleanup 并重置 onclick
    seg = js[js.index("function closeLightbox"):]
    seg = seg[:seg.index("function showLightbox")]
    assert "_lightboxCleanup()" in seg
    assert "box.onclick = null" in seg
    # 卷帘把 cleanup 注册为全局入口
    assert "_lightboxCleanup = cleanup" in js
    # 灯箱图片有 onerror 占位
    seg2 = js[js.index("function showLightbox"):]
    seg2 = seg2[:seg2.index("function showCompareLightbox")]
    assert "onerror" in seg2


# ---------- 修复 4：结果加载竞态 ----------
def test_load_results_generation_guard():
    js = _js()
    assert "let _resultLoadGen = 0" in js
    assert "const gen = ++_resultLoadGen" in js
    assert "if (gen !== _resultLoadGen) return" in js, \
        "await 后应丢弃过期响应，避免旧结果覆盖新结果"
