# -*- coding: utf-8 -*-
"""数据看板 + 陆探检索独立模块 + 导航重分类 回归测试（静态契约）"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
APP = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "frontend" / "style.css").read_text(encoding="utf-8")


def test_nav_has_five_groups():
    for g in ["概览", "数据获取", "分析处理", "专题应用", "系统管理"]:
        assert f'data-sep="{g}"' in HTML, f"缺少分组 {g}"
    assert HTML.count('class="rail-sep"') == 5


def test_nav_has_12_tabs_and_panels():
    tabs = set(re.findall(r'data-tab="([a-z]+)"', HTML))
    expected = {"dashboard", "download", "lutan", "process", "series", "insar",
                "buildings", "mining", "eco", "schedule", "history", "settings"}
    assert tabs == expected, f"tab 不匹配: {tabs ^ expected}"
    for t in expected:
        assert f'id="tab-{t}"' in HTML, f"缺少 panel #{t}"


def test_dashboard_is_default_active():
    assert 'data-tab="dashboard"' in HTML
    m = re.search(r'<button class="tab active" data-tab="([a-z]+)"', HTML)
    assert m and m.group(1) == "dashboard"


def test_lutan_radio_removed_from_search():
    # 检索下载页数据源 radio 不再含 lutan
    radio = re.findall(r'name="source" value="([a-z]+)"', HTML)
    assert "lutan" not in radio, "检索页仍残留 lutan radio"
    assert "sentinel" in radio and "landsat" in radio


def test_lutan_has_independent_inputs():
    for ident in ["tab-lutan", "lt-map", "lt-x1", "lt-y1", "lt-x2", "lt-y2",
                  "lt-start", "lt-end", "lt-min-coverage", "btn-lutan-assist",
                  "lt-aoi-file", "btn-lt-rect", "btn-lt-clear"]:
        assert f'id="{ident}"' in HTML, f"陆探页缺少 {ident}"


def test_lutan_reuses_assist_api_and_modal():
    assert "/api/lutan/assist" in APP
    assert "$(\"#lutan-modal\")" in APP or "#lutan-modal" in APP
    assert "function initLutan" in APP or "initLutan = function" in APP


def test_dashboard_reads_existing_apis():
    for api in ["/api/history", "/api/tasks", "/api/scenes", "/api/storage", "/api/schedules"]:
        assert api in APP, f"看板未使用 {api}"
    assert "function initDashboard" in APP


def test_dashboard_disk_reads_top_level():
    # 修复：/api/storage 的 free/total 在顶层，兼容 disk 子对象
    assert re.search(r"storage\.disk\s*\|\|\s*storage", APP), "磁盘读取未兼容顶层 free/total"


def test_insar_text_points_to_lutan_page():
    assert "「陆探检索」页" in HTML, "InSAR 文案未指向陆探检索页"


def test_tab_switch_inits_dashboard_and_lutan():
    assert 'b.dataset.tab === "dashboard"' in APP and "initDashboard()" in APP
    assert 'b.dataset.tab === "lutan"' in APP and "initLutan()" in APP


def test_no_new_nested_scroll_container():
    # 看板 CSS 只 grid，不新增 max-height / overflow-y:auto 内滚
    # 从注释块的 "/* ====" 起点切，避免残留半截注释文字干扰
    start = CSS.rindex("/* ====", 0, CSS.index("数据看板（本地资产驾驶舱）"))
    end = CSS.index("陆探一号检索助手（独立模块）")
    dash_css = re.sub(r"/\*.*?\*/", "", CSS[start:end], flags=re.S)
    assert "max-height" not in dash_css
    assert "overflow-y" not in dash_css


def test_rail_sep_styles_exist():
    assert ".rail-sep" in CSS
    assert "@media (max-width: 860px)" in CSS
