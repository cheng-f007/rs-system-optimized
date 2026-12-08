"""指数输出统一封装：色阶范围、分级统计、落盘"""
import numpy as np

from . import registry
from .utils import classify, save_result, stats


def emit(ctx, name: str, arr: np.ndarray, extra: dict | None = None,
         save: bool = True, vmin=None, vmax=None, scheme: str | None = None,
         breaks=None, labels=None, unit: str | None = None,
         symmetric: bool = False) -> dict:
    spec = registry.SPECS.get(name)
    if spec is None:
        raise RuntimeError(f"未注册的指数：{name}")
    rng = spec.get("range")
    if vmin is None and rng:
        vmin = rng[0]
    if vmax is None and rng:
        vmax = rng[1]

    # 整景重试：计算期用了整景像元（未并入边界掩膜），输出期按原边界裁剪，
    # 边界外一律置 NoData。裁剪放在 emit 统一入口，保证 TIF/预览/统计口径
    # 一致；total_px（边界内像元数）继续作为 stats 分母，valid_pct 才正确。
    if getattr(ctx, "full_scene", False) and getattr(ctx, "inside", None) is not None:
        arr = arr.copy()
        arr[~ctx.inside] = np.nan

    if not save:
        # extra 一并回传：时序/多期场景需要复用基准景的归一化区间与赋权信息，
        # 丢弃 extra 会让「固定区间」模式无法自动取得基准值。
        return {"scene_id": ctx.scene["scene_id"], "index": name,
                "stats": stats(arr, ctx.total_px), "arr": arr.astype(np.float32),
                "extra": extra or {}}

    cls_arr = cls_stats = colors = None
    discrete_preview = False
    schema = registry.CLASS_SCHEMES.get(scheme or spec.get("classes") or "")
    if schema:
        b = breaks if breaks is not None else schema.get("breaks")
        lab = labels or schema["labels"]
        if b is not None and len(b) == len(lab) - 1:
            cls_arr, cls_stats = classify(arr, list(b), list(lab), ctx.total_px)
            colors = registry.CLASS_COLORS[schema["color"]]
            breaks, labels = list(b), list(lab)
            discrete_preview = bool(schema.get("discrete_preview"))

    info = save_result(ctx.scene, name, arr, ctx.profile, extra=extra,
                       ramp_name=spec.get("ramp", "veg"), vmin=vmin, vmax=vmax,
                       symmetric=symmetric,
                       class_arr=cls_arr, class_stats=cls_stats,
                       class_colors=colors, class_breaks=breaks,
                       class_labels=labels, total_px=ctx.total_px,
                       discrete_preview=discrete_preview)
    info["unit"] = unit or spec.get("unit")
    return info
