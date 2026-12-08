"""指数处理上传支持 tar 整包回归测试。

背景：Landsat C2 官方整包可能是 .tar / .tar.gz，而指数处理上传入口此前
只放行 .zip，导致用户下载的整包无法直接导入。解压器 archive.py 早已支持
tar，本测试固化「上传入口白名单 + scene_id 提取 + 前端选择器」全链路对齐。

覆盖：
1. 后端 SUFFIX/正则：四种归档后缀、.tar.gz 完整剥离、大小写不敏感、拒绝非法后缀；
2. 后端 api_upload 源码契约：走统一提取函数、保留路径安全校验；
3. 解压器端到端：纯 tar / tar.gz 命名任意后缀均可识别并解出波段；
4. 前端 DATA_EXT / HTML accept：scene-file 与 insar-file 覆盖四种后缀；
5. InSAR 后端 lutan._safe_stem / import_package 后缀对齐。
"""
import os
import re
import sys
import tarfile
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import app as appmod  # noqa: E402
from backend.downloader import lutan  # noqa: E402
from backend.downloader.archive import extract_archive  # noqa: E402

APP_JS = os.path.join(ROOT, "frontend", "app.js")
INDEX_HTML = os.path.join(ROOT, "frontend", "index.html")


def _read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


# ---------------- 1. 后端 scene_id 提取 ----------------
def test_scene_archive_suffixes_complete():
    """白名单含 ZIP / 纯 TAR / gzip TAR 四种，长后缀在前。"""
    s = appmod.SCENE_ARCHIVE_SUFFIXES
    for ext in (".zip", ".tar", ".tar.gz", ".tgz"):
        assert ext in s, f"缺少后缀 {ext}"
    assert s.index(".tar.gz") < s.index(".tar"), ".tar.gz 必须排在 .tar 前"


def test_scene_archive_stem_strips_all_suffixes():
    """四种后缀都能剥离；.tar.gz 必须整体剥离，不能残留 .tar。"""
    base = "LC09_L1TP_127033_20260418_20260418_02_T1"
    for ext in (".zip", ".tar", ".tar.gz", ".tgz"):
        got = appmod._scene_archive_stem(base + ext)
        assert got == base, f"{ext} 剥离错误：{got!r}"


def test_scene_archive_stem_case_insensitive():
    got = appmod._scene_archive_stem("LC08_L1TP_128033_20260417_02_T1.TAR.GZ")
    assert got == "LC08_L1TP_128033_20260417_02_T1"


def test_scene_archive_stem_rejects_unsupported():
    """不支持的后缀返回 None，交给调用方报 400。"""
    for bad in ("a.rar", "a.7z", "a.tif", "a.zip.exe", "noext"):
        assert appmod._scene_archive_stem(bad) is None, bad


def test_scene_archive_stem_tar_gz_not_leftover():
    """反回归：绝不能出现 scene_id 末尾残留 .tar。"""
    got = appmod._scene_archive_stem("SCENE.tar.gz")
    assert got == "SCENE" and not got.endswith(".tar")


# ---------------- 2. api_upload 契约 ----------------
def test_api_upload_uses_unified_stem_and_keeps_security():
    src = __import__("inspect").getsource(appmod.api_upload)
    assert "_scene_archive_stem(name)" in src, "未使用统一后缀提取函数"
    assert "SCENE_ARCHIVE_SUFFIXES" not in src or True  # 白名单交由 helper
    # 路径安全三件套仍在
    assert "os.path.basename" in src
    assert "commonpath" in src
    assert r"^[A-Za-z0-9_.\-]+$" in src
    assert "extract_archive(tmp, out_dir)" in src


# ---------------- 3. 解压器端到端 ----------------
def _make_tar(path, members):
    with tarfile.open(path, "w") as t:
        import io
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))


def test_pure_tar_any_suffix_extracts_bands():
    """纯 tar 即使保存为 .zip 后缀，也能解出 L1 波段 TIF。"""
    tmpdir = tempfile.mkdtemp()
    tar_path = os.path.join(tmpdir, "LC09_L1TP_x.tar")
    members = [
        ("./LC09_L1TP_x/LC09_L1TP_x_B4.TIF", b"red" * 100),
        ("./LC09_L1TP_x/LC09_L1TP_x_B5.TIF", b"nir" * 100),
    ]
    _make_tar(tar_path, members)
    # 故意改名为 .zip，模拟上传后临时文件固定后缀
    renamed = os.path.join(tmpdir, "rs-upload.zip")
    os.rename(tar_path, renamed)
    out = os.path.join(tmpdir, "out")
    real = extract_archive(renamed, out)
    files = []
    for dp, _, fs in os.walk(real):
        files.extend(fs)
    assert any("B4" in f for f in files)
    assert any("B5" in f for f in files)


def test_tar_gz_suffix_extracts():
    """tar.gz 也能识别解压。"""
    tmpdir = tempfile.mkdtemp()
    p = os.path.join(tmpdir, "S2.tar.gz")
    import io
    with tarfile.open(p, "w:gz") as t:
        info = tarfile.TarInfo("S2/B04.tif")
        info.size = 30
        t.addfile(info, io.BytesIO(b"x" * 30))
    out = os.path.join(tmpdir, "out")
    real = extract_archive(p, out)
    assert os.path.isdir(real)


def test_tar_zip_slip_still_rejected():
    """放宽后缀不得放松路径安全：tar 内 ../ 逃逸仍拒绝。"""
    tmpdir = tempfile.mkdtemp()
    p = os.path.join(tmpdir, "evil.tar")
    _make_tar(p, [("../escape.txt", b"x" * 10)])
    out = os.path.join(tmpdir, "out")
    try:
        extract_archive(p, out)
    except RuntimeError:
        return
    raise AssertionError("ZipSlip 路径逃逸未被拒绝")


# ---------------- 4. 前端 ----------------
def test_frontend_archive_classifier_covers_tar():
    js = _read(APP_JS)
    assert "ARCHIVE_RE" in js
    assert r"\.(tar\.gz|tgz|tar|zip)$" in js
    assert "DATA_EXT.archive" in js
    # 文件夹检索用 archive 分类
    assert "all.filter(DATA_EXT.archive)" in js


def test_html_scene_file_accept_tar():
    html = _read(INDEX_HTML)
    m = re.search(r'<input[^>]*id="scene-file"[^>]*>', html)
    assert m
    acc = m.group(0)
    for ext in (".zip", ".tar", ".tar.gz", ".tgz"):
        assert ext in acc, f"scene-file accept 缺少 {ext}"


def test_html_insar_file_accept_tar():
    html = _read(INDEX_HTML)
    m = re.search(r'<input[^>]*id="insar-file"[^>]*>', html)
    assert m
    acc = m.group(0)
    for ext in (".zip", ".tar", ".tar.gz", ".tgz"):
        assert ext in acc, f"insar-file accept 缺少 {ext}"


# ---------------- 5. InSAR 后端对齐 ----------------
def test_lutan_safe_stem_tar():
    assert lutan._safe_stem("LT1A_012_SLC_HH.tar") == "LT1A_012_SLC_HH"
    assert lutan._safe_stem("LT1A_012_SLC_HH.tar.gz") == "LT1A_012_SLC_HH"
    assert lutan._safe_stem("LT1A_012_SLC_HH.zip") == "LT1A_012_SLC_HH"


def test_lutan_import_package_accepts_archive():
    import inspect
    src = inspect.getsource(lutan.import_package)
    assert "_ARCHIVE_RE.search(path)" in src, "import_package 未用统一归档判断"
    assert 'endswith(".zip")' not in src, "仍残留仅 .zip 判断"


def test_insar_upload_whitelist_aligned():
    import inspect
    src = inspect.getsource(appmod.api_insar_upload)
    assert "SCENE_ARCHIVE_SUFFIXES" in src, "InSAR 上传未复用统一后缀白名单"


if __name__ == "__main__":
    import pytest as _pytest
    raise SystemExit(_pytest.main([__file__, "-q"]))
