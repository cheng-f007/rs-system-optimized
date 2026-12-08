"""下载任务包装：统一 fn(*args, update) 签名（供 API 与定时任务复用、便于重试）

注：LT-1 订单链接自动下载已下线；LT-1 产品导入由 scheduler 直连 lutan 模块。
"""
from . import landsat, sentinel


def download_sentinel(product_id, fmt, dest_root, update):
    return sentinel.download(product_id, update, fmt=fmt or "bands",
                             dest_root=dest_root)


def download_landsat(product_id, fmt, dest_root, product_name, update):
    # 主通道 USGS M2M 失败时自动切换备用通道（Planetary Computer），无需 USGS 权限
    return landsat.download_product(product_id, update, fmt=fmt or "bands",
                                    dest_root=dest_root, product_name=product_name)
