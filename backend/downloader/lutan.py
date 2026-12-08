"""陆探一号（LT-1）数据接入：官方产品包导入

陆探一号（L 波段差分干涉 SAR，LT1A/LT1B 双星）由中国资源卫星应用中心
（CRESDA，https://data.cresda.cn）统一分发。其数据政策为：注册账号 →
数据检索 → 订单申请 → 审核通过后自行下载产品 ZIP/目录。
**没有公开的免鉴权检索 API**，故本模块只负责「导入通道」：

  * 在 CRESDA 官网完成检索/订购/下载后（可用 /api/lutan/assist 生成官网
    检索引导），把产品 ZIP 或解压目录交给本系统（界面导入），自动解析
    产品名与元数据并注册为 SAR 场景，立即可用于 InSAR 处理。

说明：原「订单链接自动下载」通道已下线——CRESDA 下载链接需实名审核、
时效性与稳定性差，且自动下载不符其数据政策。

L1A SLC 产品包内容（每景一个目录/压缩包）：
  SAR 影像数据 .tiff（复数） / RPC 参数 .rpc / 影像元信息 .meta.xml
  入射角 .incidence.xml / 浏览图与拇指图 .jpg
"""
import os
import re

from ..config import get_download_root
from ..indexer import register_sar_scene
from .archive import extract_archive


# LT-1 产品包支持的归档后缀（与影像整包一致：ZIP / 纯 TAR / gzip TAR）
_ARCHIVE_RE = re.compile(r"(\.tar\.gz|\.tgz|\.tar|\.zip)$", re.I)


def _safe_stem(name: str) -> str:
    stem = _ARCHIVE_RE.sub("", os.path.basename(name))
    stem = re.sub(r"[^\w.\-]+", "_", stem).strip("._")
    if not stem or stem in (".", ".."):
        raise RuntimeError("无法从文件名解析出场景标识")
    return stem


def _find_date(root_or_name: str) -> str | None:
    m = re.search(r"_(\d{8})_", root_or_name) or re.search(r"(\d{8})", root_or_name)
    if m:
        d = m.group(1)
        return f"{d[:4]}-{d[4:6]}-{d[6:]}"
    return None


def import_package(path: str, update=None, dest_root: str | None = None) -> dict:
    """导入 LT-1 产品包（ZIP / 解压目录），注册为 SAR 场景并返回场景记录"""
    update = update or (lambda p, m="": None)
    path = os.path.abspath(os.path.expanduser(path.strip().strip('"')))
    if not os.path.exists(path):
        raise RuntimeError(f"路径不存在：{path}")
    if os.path.isdir(path):
        root = path
        scene_id = os.path.basename(path.rstrip("\\/"))
        update(0.3, "扫描 SLC 影像与元数据…")
    elif _ARCHIVE_RE.search(path):
        scene_id = _safe_stem(path)
        root = os.path.join(dest_root or get_download_root(), scene_id)
        # 不能仅凭目录存在就跳过：上次解压中断的半截残留会被注册为完整场景。
        # 只有目录非空且已含 SLC 影像/元数据才复用。
        has_slc = os.path.isdir(root) and any(
            f.lower().endswith((".tif", ".tiff", ".xml", ".h5"))
            for _, _, fs in os.walk(root) for f in fs)
        if has_slc:
            update(0.4, "扫描 SLC 影像与元数据…（复用已解压目录）")
        else:
            if os.path.isdir(root):
                # 残留目录：清空后重解，避免新旧文件混合注册为完整场景
                import shutil
                shutil.rmtree(root, ignore_errors=True)
            os.makedirs(root, exist_ok=True)
            update(0.2, f"解压 {os.path.basename(path)} …")
            extract_archive(path, root)
        update(0.4, "扫描 SLC 影像与元数据…")
    else:
        raise RuntimeError("请提供 LT-1 产品整包（.zip/.tar/.tar.gz/.tgz）或解压后的目录")

    scene = register_sar_scene(scene_id=scene_id, date=_find_date(scene_id),
                               root=root, name=scene_id)
    pols = list((scene.get("sar") or {}).get("slc") or {})
    update(1.0, f"已注册 {scene_id}（极化 {','.join(pols)}）")
    return scene


def info() -> dict:
    """数据源说明（前端展示用）"""
    return {
        "source": "lutan",
        "label": "陆探一号 LT-1（L 波段差分干涉 SAR）",
        "satellites": ["LT1A", "LT1B"],
        "beams": {"STRIP1": "3 m / 50 km", "STRIP2": "12 m / 100 km",
                  "STRIP3": "3 m / 50 km 双极化", "STRIP4": "6 m / 30 km 全极化",
                  "STRIP5": "20-30 m / 150-250 km", "SCAN": "30 m / 400 km"},
        "distribution": "中国资源卫星应用中心 https://data.cresda.cn（注册账号，订单审核）",
        "channels": ["官网检索助手（/api/lutan/assist）", "官方 ZIP/目录导入"],
        "note": ("CRESDA 无公开免鉴权检索接口：先在检索页用「陆探一号」检索助手"
                 "生成官网检索引导，按条件在 data.cresda.cn 检索订购；"
                 "审核通过后把产品 ZIP 拖入本系统「InSAR 形变」页导入即可。"),
    }
