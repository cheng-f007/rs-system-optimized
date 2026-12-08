"""本轮 5 项 UI 修复的静态契约回归（用户截图反馈）：

1) 检索下载地图空白：切到 download tab 必须调用 map.invalidateSize()
   （地图在隐藏面板初始化，容器尺寸为 0，只渲染一块瓦片）。
2) AOD550 标签竖排：<sub> 在 flex-column label 内成为独立 flex item，
   改成纯文本 "AOD550"，全站不得再有 <sub> 嵌套在 label 中。
3) SHP × 边界空间匹配：区块整体用 HTML 注释包裹（保留代码、隐藏显示），
   且 spatialMatchModule 已有元素缺失时 return 的防护。
4) 上传边界后页面跳底：file input 在 focus 捕获阶段记录 panel.scrollTop，
   change blur 后恢复该滚动位置（配合既有 blur 逻辑）。
5) lightgbm 未安装提示：reason 文案须说明"安装后需重启服务"与影响范围；
   requirements.txt 已含 lightgbm 依赖。

这些测试用静态断言固化不变量，避免未来回归。
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS = os.path.join(ROOT, "frontend", "app.js")
HTML = os.path.join(ROOT, "frontend", "index.html")
ML = os.path.join(ROOT, "backend", "eco", "ml.py")
REQ = os.path.join(ROOT, "requirements.txt")


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


# ---------- 修复 1：地图 invalidateSize ----------
def test_download_tab_invalidates_map_size():
    js = _read(JS)
    assert 'b.dataset.tab === "download"' in js, "应有切到 download 的分支"
    # 分支内必须调用 map.invalidateSize()
    seg = js[js.index('b.dataset.tab === "download"'):]
    seg = seg[:seg.index("if (b.dataset.tab === \"dashboard\")")]
    assert "map.invalidateSize()" in seg, "切到检索下载页须 invalidateSize，否则地图只渲染一块瓦片"


# ---------- 修复 2：AOD550 竖排 ----------
def test_no_sub_tag_inside_label():
    html = _read(HTML)
    assert "<sub>" not in html, "label 内 <sub> 会在 flex-column 下独占一行导致竖排，改用纯文本"
    assert "AOD550 气溶胶光学厚度" in html, "AOD550 应为纯文本标签"


# ---------- 修复 3：空间匹配区块注释隐藏 ----------
def test_spatial_match_block_commented_out():
    html = _read(HTML)
    assert "用户要求暂时隐藏" in html, "空间匹配区块应带注释说明"
    # match-block 必须位于 <!-- ... --> 注释内：检查注释起止包围了 <div class="match-block">
    s = html.index("<!-- SHP × 边界 空间匹配")
    e = html.index("-->", s)
    block = html[s:e]
    assert '<div class="match-block">' in block, "match-block 必须在注释块内"
    # 注释块之外不应再有活跃的 match-block
    outside = html[:s] + html[e:]
    assert '<div class="match-block">' not in outside, "注释块外不应有活跃的 match-block"


def test_spatial_match_module_null_guard():
    js = _read(JS)
    assert "if (!shpFile || !statusEl) return;" in js, "match 模块须有元素缺失防护，注释 HTML 后不得报错"


# ---------- 修复 4：file input 焦点滚动恢复 ----------
def test_file_focus_scroll_restore():
    js = _read(JS)
    # 滚动发生在 focus 派发之前，故必须在 click 捕获阶段记录（label.file-label）
    assert 'addEventListener("click"' in js, "须在 click 捕获阶段记录滚动"
    assert "closest(\"label.file-label, .file-label\")" in js, "须识别点击的是 file label"
    assert "_fileFocusScroll" in js and "_fileFocusPanel" in js, "须记录 file input 所在 panel 与滚动位置"
    # focus 兜底（异步恢复）+ change blur 后恢复：至少两处 scrollTop 赋值
    assert js.count("scrollTop = st") >= 1 or js.count("scrollTop = _fileFocusScroll") >= 1, \
        "须在 focus 兜底或 change 后恢复滚动位置"
    assert ".scrollTop = _fileFocusScroll" in js, "change blur 后须恢复原滚动位置"


# ---------- 修复2补充：param doc-btn 的 grid 布局（? 不能被挤到输入框下方） ----------
def test_doc_btn_label_uses_grid_not_flexwrap():
    css = _read(os.path.join(ROOT, "frontend", "style.css"))
    assert "label:not(.chk):has(> .doc-btn)" in css, "非复选框参数行须用 grid 精确放置问号"
    assert "grid-template-columns: 1fr auto" in css, "文案与问号同行"
    assert "grid-column: 1 / -1" in css, "input/select 须跨整行"
    assert "label.chk:has(> .doc-btn)" in css, "复选框保留 flex 横排，避免被 grid 拆行"
    # 旧的 flex-wrap 规则必须移除（否则问号被挤到第三行）
    assert "label:has(> .doc-btn) { display: flex; align-items: center; flex-wrap: wrap" not in css


# ---------- 修复 5：lightgbm 提示文案 ----------
def test_lightgbm_reason_mentions_restart():
    ml = _read(ML)
    assert "重启后端服务" in ml, "未安装提示须说明安装后需重启服务"
    assert "pip install lightgbm" in ml, "未安装提示须给出安装命令"


def test_lightgbm_in_requirements():
    req = _read(REQ).lower()
    assert "lightgbm" in req, "requirements.txt 须包含 lightgbm 依赖"
