"""LST 温度产品：L2 为地表温度（ST_B10），L1 为热红外亮温（K1/K2），支持摄氏度/开尔文与温度距平"""
import numpy as np

from .common import emit
from .registry import CLASS_SCHEMES

K2C = 273.15


def run_lst(ctx, save: bool = True) -> dict:
    p = ctx.p("LST")
    arr = ctx.st()
    if not np.isfinite(arr).any():
        raise ctx.st_nodata_error()

    unit = p.get("unit", "C")
    arr_c = arr - K2C if unit == "C" else arr
    anomaly = bool(p.get("anomaly", False))
    if anomaly:
        arr = (arr_c - float(np.nanmean(arr_c))).astype(np.float32)
    else:
        arr = arr_c.astype(np.float32)

    u = "℃" if unit == "C" else "K"
    # 距平模式的 arr 已减均值，其 mean≈0；mean_value 必须记录**原始温度**
    # 均值（距平基准），否则界面显示「均值 0℃」误导。
    extra = {"unit": u, "unit_symbol": u,
             "mean_value": round(float(np.nanmean(arr_c)), 2)}
    if anomaly:
        extra["note"] = f"温度距平：相对本景均值（{extra['mean_value']}{u}），红=偏热、蓝=偏冷"
        return emit(ctx, "LST", arr, extra=extra, save=save,
                    symmetric=True, vmin=None, vmax=None)
    # L1 热红外经 K1/K2 反演得到的是亮温（BT），未做发射率校正，物理上不等于
    # 地表温度（LST）；只有 C2 L2 的 ST_B10 才是地表温度产品。按 level 如实标注，
    # 避免把亮温误当作地表温度用于生态/干旱评价。
    if getattr(ctx, "level", "L2") == "L1":
        extra["note"] = ("Landsat C2 L1 热红外亮温（K1/K2 反演，未做发射率校正，"
                         "非地表温度；如需地表温度请改用 C2 L2 ST_B10 产品）")
    else:
        extra["note"] = "Landsat C2 L2 地表温度产品（已含发射率校正）"
    # 分级方案：矿区等区域地表温度年较差大，固定 0/10/20/30℃ 断点会让
    # 夏季绝大多数像元落进「酷热」一档失去区分度。默认按景分位自适应
    # （P2/P25/P50/P75/P98，四舍五入到整数度），可切回全国通用固定断点。
    if p.get("class_mode", "auto") == "auto":
        v = arr[np.isfinite(arr)]
        breaks = sorted({round(float(x), 1) for x in
                         np.percentile(v, [2, 25, 50, 75, 98])})
        if len(breaks) >= 4:           # 温度过于集中时退回固定断点
            labels = [f"最低 {breaks[0]:g}{u} 以下", f"低温 {breaks[0]:g}~{breaks[1]:g}{u}",
                      f"中温 {breaks[1]:g}~{breaks[2]:g}{u}",
                      f"高温 {breaks[2]:g}~{breaks[3]:g}{u}",
                      f"极热 {breaks[3]:g}{u} 以上"]
            extra["note"] += "；分级断点按本景 P2/P25/P50/P75/P98 自适应"
            extra["class_breaks"] = breaks
            return emit(ctx, "LST", arr, extra=extra, save=save,
                        breaks=breaks, labels=labels)
    base = CLASS_SCHEMES["LST"]["breaks_k"]
    breaks = [b - K2C for b in base] if unit == "C" else base
    return emit(ctx, "LST", arr, extra=extra, save=save,
                breaks=breaks, labels=CLASS_SCHEMES["LST"]["labels"])
