"""水体与裸土类指数：NDWI / MNDWI / BSI"""
import numpy as np

from .common import emit
from .utils import normalized_diff


def run_ndwi(ctx, save: bool = True) -> dict:
    p = ctx.p("NDWI")
    green = ctx.refl("green")
    water_th = float(p.get("water_th", 0.0))
    if p.get("formula", "mndwi") == "mndwi" and "swir1" in ctx.paths:
        arr = normalized_diff(green, ctx.refl("swir1"))
        used = "MNDWI"
    else:
        arr = normalized_diff(green, ctx.refl("nir"))
        used = "NDWI"
    arr = np.clip(arr, -1, 1).astype(np.float32)
    return emit(ctx, "NDWI", arr,
                extra={"formula": used, "water_th": water_th,
                       "note": f"实际使用 {used}；> {water_th} 判为水体"
                               f"（浑浊煤泥水/尾矿库建议 0.1~0.2 更严，"
                               f"或用分级图目视调整）"},
                save=save)


def run_bsi(ctx, save: bool = True) -> dict:
    blue, red = ctx.refl("blue"), ctx.refl("red")
    nir, swir1 = ctx.refl("nir"), ctx.refl("swir1")
    arr = normalized_diff(swir1 + red, nir + blue)
    arr = np.clip(arr, -1, 1).astype(np.float32)
    return emit(ctx, "BSI", arr, extra={"note": "值越大裸土/建设/采坑暴露越强"}, save=save)
