# -*- coding: utf-8 -*-
"""把本系统生成的指数符号化文件转成 ArcGIS .lyr（在 ArcGIS 的 Python 环境运行）

系统在每次指数计算时会在结果目录写出：
  <指数>_symbology.json   断点 / 颜色 / 标签（本脚本的数据来源）
  <指数>_class.tif        分类栅格（uint8，内嵌 colormap，打开即配色；255=NoData）
  <指数>.clr              ESRI 调色板

用法（三选一）：
  1. ArcMap 命令行：  python make_lyr.py "F:\\...\\results"        （递归转换整个结果根目录）
  2. ArcMap 命令行：  python make_lyr.py "F:\\...\\results\\<场景>\\FVC"
  3. 在 ArcMap「Python 窗口」中：
     execfile(u"F:/WorkBuddy/2026-11-10-15-05-43/rs-system/tools/make_lyr.py")
     make_lyr(r"F:/WorkBuddy/2026-11-10-15-05-43/rs-system/data/results")

生成规则：
  - 有 <指数>_class.tif  → 直接由该分类栅格生成 .lyr（内嵌 colormap，
    颜色与系统预览完全一致，ArcMap 加载 .lyr 即所见即所得）
  - 无分类栅格（连续指数，如 NDVI）→ 按 symbology.json 的断点构建
    分级渲染（ClassBreakValues/Labels），颜色用 ArcGIS 默认色带
    （arcpy.mapping 不支持给栅格分级逐类指定颜色）；
    如需与预览完全一致，请改用 _class.tif 或 _class.lyrx（ArcGIS Pro）。

兼容 Python 2.7（ArcMap 10.x 自带）与 Python 3（ArcGIS Pro / 开源环境）。
"""
import io
import json
import os
import sys

if sys.version_info[0] == 2:
    # ArcMap 的 Python 2.7 默认按 ascii 隐式解码，中文字符串拼接/混用时直接抛
    # UnicodeDecodeError；统一设为 utf-8 是 arcpy 工具脚本的标准处理方式
    reload(sys)
    sys.setdefaultencoding("utf-8")


def _to_unicode(s):
    """Python 2 下把命令行传入的字节路径安全解码为 unicode
    （Git Bash 传 UTF-8，cmd 传 GBK/mbcs，逐个尝试）"""
    if sys.version_info[0] >= 3 or isinstance(s, unicode):
        return s
    for enc in ("utf-8", "mbcs"):
        try:
            return s.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return s.decode("utf-8", "replace")


def _pp(msg):
    """兼容 Py2 控制台打印中文（stdout 为 ascii 时以 UTF-8 字节输出）"""
    if sys.version_info[0] >= 3:
        print(msg)
    else:
        print(msg.encode("utf-8") if isinstance(msg, unicode) else msg)


def _load_json(path):
    if sys.version_info[0] >= 3:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    with io.open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _iter_symbology(root):
    """递归收集含 *_symbology.json 的指数目录；跳过隐藏目录"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        if any(fn.endswith("_symbology.json") for fn in filenames):
            yield dirpath


def _find_sym(index_dir):
    """定位目录内的 <指数>_symbology.json（兼容旧版裸名 symbology.json）"""
    plain = os.path.join(index_dir, "symbology.json")
    if os.path.exists(plain):
        return plain
    try:
        for fn in sorted(os.listdir(index_dir)):
            if fn.endswith("_symbology.json"):
                return os.path.join(index_dir, fn)
    except OSError:
        pass
    return None


def convert_one(index_dir):
    """转换单个指数目录，返回 (.lyr 路径, 说明) 或 (None, 跳过原因)"""
    sym_path = _find_sym(index_dir)
    if not sym_path:
        return None, "无 *_symbology.json"
    sym = _load_json(sym_path)
    index = sym.get("index") or os.path.basename(index_dir)
    import arcpy
    import arcpy.mapping as mp

    class_tif = os.path.join(index_dir, index + "_class.tif")
    if os.path.exists(class_tif):
        # 分类栅格已内嵌 colormap：加载即得到与预览完全一致的配色
        lyr = mp.Layer(class_tif)
        lyr.name = index + "_分类"
        out = os.path.join(index_dir, index + ".lyr")
        lyr.saveACopy(out)
        return out, "由内嵌配色的分类栅格生成（颜色与预览完全一致）"

    # 连续指数：按断点构建分级渲染
    src = os.path.join(index_dir, index + ".tif")
    if not os.path.exists(src):
        return None, "缺 " + index + ".tif"
    breaks = sym.get("breaks") or []
    labels = sym.get("labels") or []
    if not breaks:
        return None, "symbology.json 无断点"
    lyr = mp.Layer(src)
    sym_obj = lyr.symbology
    if sym_obj.type != "RasterClassify":
        return None, "栅格不支持分级渲染（type=%s）" % sym_obj.type
    n = len(breaks) + 1
    vmin = sym.get("vmin")
    vmax = sym.get("vmax")
    if vmin is None:      # 旧 symbology.json 无范围：按断点间距回推
        step0 = (breaks[1] - breaks[0]) if len(breaks) > 1 else 1.0
        vmin = breaks[0] - step0
    if vmax is None:
        step0 = (breaks[-1] - breaks[-2]) if len(breaks) > 1 else 1.0
        vmax = breaks[-1] + step0
    step = (vmax - vmin) / n if vmax > vmin else 1.0
    vals = [vmin + step * (i + 1) for i in range(n)]   # 各类上界
    labs = labels[:n] if len(labels) == n else \
        ["%.3g - %.3g" % (vmin + step * i, vmin + step * (i + 1))
         for i in range(n)]
    sym_obj.classBreakValues = vals
    sym_obj.classBreakLabels = labs
    sym_obj.classBreakDescriptions = labs
    out = os.path.join(index_dir, index + ".lyr")
    mp.SaveToLayerFile(lyr, out, "RELATIVE")
    return out, "分级断点已按预览写入（颜色为 ArcGIS 默认色带）"


def make_lyr(root):
    root = _to_unicode(root)
    if not os.path.isdir(root):
        _pp(u"[跳过] 目录不存在: %s" % root)
        return
    dirs = []
    if _find_sym(root):
        dirs.append(root)
    else:
        dirs.extend(sorted(_iter_symbology(root)))
    if not dirs:
        _pp(u"[跳过] 未找到任何 *_symbology.json: %s" % root)
        return
    ok = fail = 0
    for d in dirs:
        try:
            out, note = convert_one(d)
            if out:
                ok += 1
                _pp(u"[OK] %s ← %s" % (out, note))
            else:
                fail += 1
                _pp(u"[跳过] %s：%s" % (d, note))
        except Exception as e:
            fail += 1
            if "--traceback" in sys.argv:
                import traceback
                _pp(traceback.format_exc())
            _pp(u"[失败] %s：%s: %s" % (d, type(e).__name__, e))
    _pp(u"\n完成：%d 个生成，%d 个跳过/失败" % (ok, fail))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        _pp(u"用法: python make_lyr.py <结果根目录 或 某个指数目录>")
        sys.exit(1)
    make_lyr(sys.argv[1])
