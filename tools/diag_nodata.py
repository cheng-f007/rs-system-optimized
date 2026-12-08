# -*- coding: utf-8 -*-
"""NDVI 空值归因诊断（mask=none 复现）：逐规则统计被置 NaN 的像元"""
import json
import os
import sys

import numpy as np
import rasterio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SCENE_ID = "S2C_MSIL2A_20260914T032511_N0512_R018_T49SCC_20260914T061818.SAFE"
SCENE_DIR = os.path.join("data", "downloads", SCENE_ID)
RES_DIR = os.path.join("data", "results", SCENE_ID)

from backend.indices import preprocess, pipeline            # noqa: E402
from backend.indices.utils import REFL_MIN, REFL_MAX        # noqa: E402


def main():
    scenes = json.load(open("data/scenes.json", encoding="utf-8"))
    scene = next(s for s in scenes if s.get("scene_id") == SCENE_ID)
    bbox = [109.42142399, 38.22641819, 109.59428064, 38.37793864]
    gopts = {"mask": "none", "dilate": 0, "max_px": "0", "preprocess": "product"}

    band0 = scene["bands"].get("red") or next(iter(scene["bands"].values()))
    prof = pipeline.__dict__ and __import__("backend.indices.utils", fromlist=["read_profile"]).read_profile(band0, bbox=bbox)
    ctx = pipeline.SceneCtx(scene, prof, bbox, gopts)

    red = ctx.refl("red")
    nir = ctx.refl("nir")
    raw_red = ctx.raw("red")
    raw_nir = ctx.raw("nir")

    print(f"网格: {red.shape}")
    print(f"mask=none 时 ctx.mask 是否为 None: {ctx.mask is None}")
    for k, rec in ctx.pp_bands.items():
        print(f"  [{k}] nodata_pct={rec.get('nodata_pct')} method={rec.get('method')}")

    ndvi = np.clip((nir - red) / (nir + red + 1e-10), -1, 1)
    nan = ~np.isfinite(ndvi)
    print(f"\nNDVI NaN: {int(nan.sum())} ({nan.mean()*100:.2f}%)")

    # 归因（在 refl 层面逐规则统计）
    for key, refl, raw in (("red", red, raw_red), ("nir", nir, raw_nir)):
        dn_le0 = raw <= 0
        lo = np.isfinite(refl) & False  # refl 已是 NaN 的位置无法区分规则，用 raw 重算
        cal = (raw.astype(np.float32) - 1000.0) / 10000.0
        r_lo = (cal < REFL_MIN) & (raw > 0)
        r_hi = (cal > REFL_MAX) & (raw > 0)
        print(f"\n[{key}] DN<=0: {int(dn_le0.sum())} ({dn_le0.mean()*100:.2f}%)  "
              f"refl<-0.05: {int(r_lo.sum())} ({r_lo.mean()*100:.2f}%)  "
              f"refl>1.6: {int(r_hi.sum())}")

    # NDVI NaN 且两个波段都因 refl<-0.05 被杀的占比
    cal_r = (raw_red.astype(np.float32) - 1000.0) / 10000.0
    cal_n = (raw_nir.astype(np.float32) - 1000.0) / 10000.0
    killed_lo = (cal_r < REFL_MIN) | (cal_n < REFL_MIN)
    killed_0 = (raw_red <= 0) | (raw_nir <= 0)
    print(f"\nNDVI NaN 中: 由 refl<-0.05 造成 {int((nan & killed_lo & ~killed_0).sum())}, "
          f"由 DN<=0 造成 {int((nan & killed_0).sum())}, "
          f"其他 {int((nan & ~killed_lo & ~killed_0).sum())}")

    # FVC.tif NaN 与新计算 NaN 的空间一致性
    fvc_path = os.path.join(RES_DIR, "FVC", "FVC.tif")
    with rasterio.open(fvc_path) as src:
        fvc = src.read(1)
    print(f"\nFVC.tif shape={fvc.shape}, ctx 网格={red.shape} "
          f"(若一致可直接对位比较)")
    if fvc.shape == red.shape:
        old_nan = ~np.isfinite(fvc)
        both = old_nan & nan
        print(f"原 FVC NaN: {int(old_nan.sum())}, 本次 mask=none NaN: {int(nan.sum())}, "
              f"重叠: {int(both.sum())} ({(both.sum() / max(old_nan.sum(), 1)) * 100:.1f}%)")


if __name__ == "__main__":
    main()
