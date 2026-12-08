"""数据处理批量上传 / 文件夹检索回归测试。

固化本轮需求：
1. 三大数据处理入口（影像 ZIP / TIF / InSAR 产品包）支持多选；
2. 每个入口提供文件夹上传，自动递归检索其中所有支持文件并分类导入；
3. 后端提供批量端点（复用单文件逻辑），部分失败隔离、单文件端点保持兼容。
本测试以静态契约 + 轻量单元为主，不依赖真实遥感数据。
"""
import inspect
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import app as appmod  # noqa: E402

APP_JS = os.path.join(ROOT, "frontend", "app.js")
INDEX_HTML = os.path.join(ROOT, "frontend", "index.html")
STYLE_CSS = os.path.join(ROOT, "frontend", "style.css")


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# ---------------- 后端批量端点 ----------------
def test_upload_batch_endpoint_exists_with_list_signature():
    """POST /api/upload/batch 存在，且接收 list[UploadFile]。"""
    fn = getattr(appmod, "api_upload_batch", None)
    assert fn is not None, "缺少 api_upload_batch"
    sig = inspect.signature(fn)
    assert "files" in sig.parameters
    assert "list" in str(sig.parameters["files"].annotation)


def test_insar_upload_batch_endpoint_exists_with_list_signature():
    """POST /api/insar/upload/batch 存在，且接收 list[UploadFile]。"""
    fn = getattr(appmod, "api_insar_upload_batch", None)
    assert fn is not None, "缺少 api_insar_upload_batch"
    sig = inspect.signature(fn)
    assert "files" in sig.parameters
    assert "list" in str(sig.parameters["files"].annotation)


def test_all_batch_routes_registered():
    """三个批量端点（含既有 upload-tif）都在 FastAPI 路由表中。"""
    paths = {getattr(r, "path", "") for r in appmod.app.routes}
    assert "/api/upload/batch" in paths
    assert "/api/insar/upload/batch" in paths
    assert "/api/upload-tif" in paths


def test_batch_endpoints_isolate_partial_failures():
    """批量端点对每个文件独立 try，失败写入 failed 而非中断。"""
    src = inspect.getsource(appmod.api_upload_batch)
    assert "for f in files" in src
    assert "failed.append" in src
    assert "ok.append" in src
    assert "except HTTPException" in src
    # 直接复用单文件端点，保证处理逻辑零分叉
    assert "await api_upload(" in src
    insar_src = inspect.getsource(appmod.api_insar_upload_batch)
    assert "for f in files" in insar_src
    assert "failed.append" in insar_src
    assert "await api_insar_upload(" in insar_src


def test_single_file_endpoints_still_exist():
    """向后兼容：单文件端点仍在，旧客户端不受影响。"""
    assert hasattr(appmod, "api_upload")
    assert hasattr(appmod, "api_insar_upload")
    assert hasattr(appmod, "api_upload_tif")


# ---------------- 前端多选 / 文件夹入口 ----------------
def test_three_primary_inputs_have_multiple():
    """三大数据处理入口均带 multiple 属性。"""
    html = _read(INDEX_HTML)
    for fid in ("tif-file", "scene-file", "insar-file"):
        m = re.search(r'<input[^>]*id="%s"[^>]*>' % re.escape(fid), html)
        assert m, "缺少 input#" + fid
        assert re.search(r'\bmultiple\b', m.group(0)), fid + " 未开启多选"


def test_folder_inputs_use_webkitdirectory():
    """指数处理与 InSAR 各有文件夹入口，均用 webkitdirectory 递归检索。"""
    html = _read(INDEX_HTML)
    for fid in ("scene-folder", "insar-folder"):
        m = re.search(r'<input[^>]*id="%s"[^>]*>' % re.escape(fid), html)
        assert m, "缺少文件夹入口 input#" + fid
        tag = m.group(0)
        assert "webkitdirectory" in tag and "directory" in tag


def test_folder_label_styled_distinct():
    """文件夹入口有独立视觉样式。"""
    css = _read(STYLE_CSS)
    assert ".folder-label" in css


def test_frontend_calls_batch_endpoints():
    """前端批量上传走 batch 端点；TIF 继续走既有 upload-tif。"""
    js = _read(APP_JS)
    assert '"/api/upload/batch"' in js
    assert '"/api/insar/upload/batch"' in js
    assert '"/api/upload-tif"' in js


def test_frontend_folder_handlers_bound():
    """两个文件夹 input 均绑定 change 处理。"""
    js = _read(APP_JS)
    for fid in ("scene-folder", "insar-folder"):
        assert '$("#%s").addEventListener("change"' % fid in js, fid + " 未绑定 change"


# ---------------- 前端后缀分类工具 ----------------
def test_frontend_ext_classifiers_present():
    """后缀分类函数覆盖场景包 / TIF / InSAR 产品包。"""
    js = _read(APP_JS)
    assert "DATA_EXT" in js
    assert r"\.(tif|tiff)$" in js
    assert r"\.(zip|tar\.gz|tgz|tar)$" in js
    assert "webkitdirectory" in _read(INDEX_HTML)


def test_folder_scan_reports_found_and_skipped():
    """文件夹检索后 toast 报告发现数与跳过数，体验透明。"""
    js = _read(APP_JS)
    assert "检索到" in js
    assert "跳过" in js


if __name__ == "__main__":
    import pytest as _pytest
    raise SystemExit(_pytest.main([__file__, "-q"]))
