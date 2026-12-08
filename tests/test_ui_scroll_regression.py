"""UI 滚动回归：各类控件不得形成嵌套滚动容器 / 吞噬滚轮，导致无法上滑回页首。

真实缺陷（两轮）：
  1) 指数处理页上传场景后，#scene-list（.scene-list.multi）因 max-height 形成内部滚动条；
     用户把列表滚到底后指针停在列表上连续上滚，前若干帧被列表消费，外层 .panel
     （唯一可滚容器，body overflow:hidden）纹丝不动。
  2) 上传边界/数据后，file input 是视觉隐藏的 position:absolute 元素，选择文件后
     焦点停留其上造成滚动锚定异常；同时 number 输入框在 Chrome 物理滚轮悬停时会
     步进改值并阻止祖先滚动，鼠标停在预处理数字框上即「滚不动」。

修复：场景列表去高度上限且不开内滚；上传后统一 blur 隐藏 file input；
      main 上委托 wheel 让 number 框滚轮让位给 .panel 滚动（键盘调值保留）。

本测试用静态断言固化这些不变量，避免未来回归。
"""
import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSS = os.path.join(ROOT, "frontend", "style.css")
HTML = os.path.join(ROOT, "frontend", "index.html")
JS = os.path.join(ROOT, "frontend", "app.js")


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def _rule(css: str, selector: str) -> str | None:
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    return m.group(1) if m else None


def test_scene_list_multi_has_no_max_height():
    """`.scene-list.multi` 不得设置具体 max-height"""
    body = _rule(_read(CSS), ".scene-list.multi")
    assert body, "未找到 .scene-list.multi 规则"
    for hit in re.findall(r"max-height\s*:\s*([^;]+);", body):
        assert hit.strip().lower() == "none", (
            f".scene-list.multi 的 max-height 必须为 none，实际：{hit.strip()}")


def test_scene_list_base_has_no_inner_scroll():
    """`.scene-list` 基础规则不得设置具体 max-height，也不得 overflow-y:auto/scroll"""
    body = _rule(_read(CSS), ".scene-list")
    assert body, "未找到 .scene-list 规则"
    for hit in re.findall(r"max-height\s*:\s*([^;]+);", body):
        assert hit.strip().lower() == "none", f".scene-list max-height 应为 none：{hit}"
    assert not re.search(r"overflow-y\s*:\s*(auto|scroll)", body), (
        ".scene-list 不得开启纵向内滚（overflow-y:auto/scroll）")


def test_scene_list_multi_overflow_visible():
    """.scene-list.multi 应显式 overflow:visible，确保不开内滚"""
    body = _rule(_read(CSS), ".scene-list.multi")
    assert body and re.search(r"overflow\s*:\s*visible", body), (
        ".scene-list.multi 应包含 overflow:visible")


def test_no_scene_list_max_height_in_media_query():
    """媒体查询中不得再给 .scene-list 设具体 max-height（如 180px）"""
    css = _read(CSS)
    for hit in re.findall(r"\.scene-list\s*\{[^}]*max-height\s*:\s*([^;}]+)", css):
        assert hit.strip().lower() == "none", (
            f"媒体查询里 .scene-list max-height 应为 none：{hit.strip()}")


def test_all_scene_list_containers_use_multi_class():
    """所有场景列表容器必须带 multi 类，确保修复对所有页面生效"""
    html = _read(HTML)
    containers = re.findall(r'<div[^>]*class="([^"]*scene-list[^"]*)"[^>]*>', html)
    assert containers, "未找到任何场景列表容器"
    for cls in containers:
        assert "multi" in cls.split(), f"场景列表容器缺少 multi 类：{cls}"


def test_panel_is_scroll_container():
    """.panel 必须保留 overflow-y:auto（唯一可滚容器）"""
    body = _rule(_read(CSS), ".panel")
    assert body and re.search(r"overflow-y\s*:\s*auto", body)


def test_file_input_blur_after_change():
    """上传后须 blur 隐藏 file input，避免焦点锚定导致无法上滑"""
    js = _read(JS)
    assert re.search(r'type\s*===\s*"file"', js), "未找到 file input 类型判断"
    assert re.search(r"\w+\.blur\(\)", js), "未找到对 file input 的 blur 调用"


def test_number_input_wheel_delegation():
    """须在 main 上委托 wheel，命中 number 框时 preventDefault 并滚动 panel"""
    js = _read(JS)
    assert re.search(r'''querySelector\("main"\)\.addEventListener\("wheel"''', js), (
        "未在 main 上注册 wheel 委托")
    assert re.search(r'type\s*!==\s*"number"', js), "未判断 number 类型"
    assert re.search(r"preventDefault\(\)", js), "wheel 委托未调用 preventDefault"
    assert re.search(r"\.scrollTop\s*\+=", js), "wheel 委托未滚动 panel"
