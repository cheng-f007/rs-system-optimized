"""上传失败可见性 / 主流程 / 期次命名 回归测试

固化本轮修复：
1. 四处边界上传（检索clip / 时序sclip / 矿山mt / 生态ec）的 catch 分支
   不再被紧随的 setState 覆盖错误提示（原 bug：上传失败静默）。
2. 重传失败时保留旧 AOI（成功后才 release）。
3. ZIP 场景上传成功后加入 selScenes（否则「开始处理」提示未勾选）。
4. number 空输入不读成 0（阈值静默归零）。
5. 生态子面板期次命名含「二期」（原误标「一期·本底反演」）。
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

HTML = os.path.join(ROOT, "frontend", "index.html")
APP_JS = os.path.join(ROOT, "frontend", "app.js")
ECO_JS = os.path.join(ROOT, "frontend", "eco.js")


def _read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


# ---- 1. 四处上传 catch 不得以 setState 覆盖错误 ----
UPLOAD_CASES = [
    ("检索页 clip", APP_JS, "#clip-file", "setClipState"),
    ("时序页 sclip", APP_JS, "#sclip-file", "setSeriesClipState"),
    ("矿山 mt-boundary", APP_JS, "#mt-boundary-file", "setMiningBoundaryState"),
    ("生态 ec-boundary", ECO_JS, "#ec-boundary-file", "setEcoBoundaryState"),
]


def _handler_block(js, selector):
    marker = f'$("{selector}")'
    start = js.index(marker)
    # 取该 addEventListener 回调主体（到回调结束的 }); ）
    end = js.find("});", start)
    return js[start:end + 3]


def test_upload_catch_has_return_before_setstate():
    """catch 分支必须 return，且 setState 只在 try 成功路径调用"""
    for name, path, selector, setter in UPLOAD_CASES:
        js = _read(path)
        block = _handler_block(js, selector)
        catch_pos = block.find("catch")
        set_pos = block.find(setter)
        ret_pos = block.find("return", catch_pos)
        assert catch_pos > 0, f"{name}: 未找到 catch 分支"
        assert ret_pos > catch_pos, f"{name}: catch 分支缺少 return，错误提示会被 {setter} 覆盖"
        assert set_pos > 0, f"{name}: 未找到 {setter}"


def test_upload_catch_keeps_old_aoi():
    """重传失败时恢复旧 AOI（暂存 oldAoi 且 catch 中回写）"""
    for name, path, selector, var in [
        ("检索页 clip", APP_JS, "#clip-file", "clipAoi"),
        ("时序页 sclip", APP_JS, "#sclip-file", "seriesClipAoi"),
        ("矿山 mt", APP_JS, "#mt-boundary-file", "miningClipAoi"),
        ("生态 ec", ECO_JS, "#ec-boundary-file", "ecoClipAoi"),
    ]:
        js = _read(path)
        block = _handler_block(js, selector)
        assert "oldAoi" in block, f"{name}: 未暂存旧 AOI"
        assert f"{var} = oldAoi" in block, f"{name}: catch 未恢复旧 AOI"


def test_upload_setstate_only_on_success_path():
    """setState 调用必须在 try 成功路径（return 之后）"""
    for name, path, selector, setter in UPLOAD_CASES:
        js = _read(path)
        block = _handler_block(js, selector)
        catch_pos = block.find("catch")
        ret_pos = block.find("return", catch_pos)
        set_pos = block.find(setter)
        assert set_pos > ret_pos, f"{name}: {setter} 应在 catch 的 return 之后（成功路径）"


# ---- 2. ZIP 场景上传加入 selScenes ----
def test_zip_upload_adds_to_selscenes():
    app = _read(APP_JS)
    # scene-file 上传成功分支（批量端点）：逐个把成功 scene_id 加入选中集
    start = app.index("async function uploadSceneFiles")
    block = app[start:start + 900]
    assert "selScenes.add" in block, "ZIP 上传成功后未加入 selScenes"


# ---- 3. number 空值不归零 ----
def test_number_empty_not_zero():
    app = _read(APP_JS)
    start = app.index("function readOptions")
    fn = app[start:start + 700]
    assert 'v === ""' in fn, "number 空值未拦截"
    assert "Number.isFinite" in fn, "number 非有限值未拦截"


# ---- 4. 二期命名 ----
def test_eco_has_phase2_tab():
    html = _read(HTML)
    assert "二期·生态分类（本底）" in html, "生态页缺少二期子标签"
    assert "一期·本底反演" not in html, "仍有误标的一期子标签"
    for phase in ["三期", "四期", "五期"]:
        assert phase in html, f"缺少{phase}子标签"


def test_readme_documents_phase2():
    readme = _read(os.path.join(ROOT, "README.md"))
    assert "二期·生态分类（本底）" in readme
    assert "一期为高分数据源" in readme, "未解释一期归属"
