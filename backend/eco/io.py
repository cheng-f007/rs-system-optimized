"""分类结果落盘：GeoTIFF + PNG + stats.json + meta.json + area.csv"""
import json
import os
from datetime import datetime

import numpy as np

from ..indices.utils import save_result
from .rules import ECO_COLORS, ECO_CLASSES
from .stats import write_eco_csv


def _hex2rgb(h: str) -> tuple:
    """#RRGGBB -> (R, G, B) 元组，供 save_result 的色带/分级预览使用"""
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def save_eco_result(scene: dict, codes: np.ndarray, profile: dict,
                    stats: dict, meta: dict) -> dict:
    """调用现有 save_result 写分类栅格/预览/符号化，再补写生态元数据。"""
    pseudo = dict(scene or {})
    # save_result 需要 index 名，分类用 ECO 作为产品名
    keys = sorted(ECO_COLORS)                       # 0..6（含未分类 0）
    rgb_colors = [_hex2rgb(ECO_COLORS[k]) for k in keys]
    info = save_result(pseudo, "ECO", codes.astype(np.uint8), profile,
                       extra={"index": "ECO", "eco": True,
                              "note": meta.get("note", ""),
                              "classes": ECO_CLASSES},
                       ramp=rgb_colors, vmin=0, vmax=6,
                       class_arr=codes, class_colors=rgb_colors,
                       # class_stats 只含有效类（0 不计入面积）；class_labels/
                       # colors 含 0 共 7 项，二者用途不同：前者进 info["classes"]
                       # 面积表，后两者进符号化/预览，长度各自独立无约束。
                       class_stats=stats["classes"],
                       class_breaks=[0.5, 1.5, 2.5, 3.5, 4.5, 5.5],
                       class_labels=[ECO_CLASSES[k] for k in keys],
                       total_px=stats["valid_pixels"])
    out_dir = os.path.dirname(info["tif"])
    meta["generated"] = datetime.now().isoformat(timespec="seconds")
    meta["tif"] = info["tif"]
    meta["stats"] = stats
    with open(os.path.join(out_dir, "eco_meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    csv_path = os.path.join(out_dir, "eco_area.csv")
    write_eco_csv(csv_path,
                  ["编码", "类别", "像元数", "面积_km2", "占比_%"],
                  [[c["code"], c["label"], c["pixels"], c["area_km2"], c["pct"]]
                   for c in stats["classes"]])
    info["eco_meta"] = os.path.join(out_dir, "eco_meta.json")
    info["eco_csv"] = csv_path
    info["classes"] = stats["classes"]
    info["stats"] = stats
    return info
