"""临时脚本：由真实 L2 地表反射率合成一景 L1（TOA）数据，用于端到端验证 6S 链路

流程：SR(真值) --6S 正演(AOD=0.25)--> TOA --C2 L1 系数反算--> DN --写 TIF+MTL--> 注册场景
之后跑预处理，检查反演的 AOD 与还原的地表反射率能否回到真值。
"""
import json
import os
import sys

import numpy as np
import rasterio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, indexer                     # noqa: E402
from backend.indices import preprocess, registry, sixs  # noqa: E402
from backend.indices.pipeline import _prepare           # noqa: E402

SRC_ID = "LC81270332021214LGN00"
NEW_ID = "LC08_L1TP_127033_20210802_SYNTH"
TRUE_AOD = 0.25
MULT, ADD = 2.0e-5, -0.1
BAND_NO = {"blue": 2, "green": 3, "red": 4, "nir": 5, "swir1": 6, "swir2": 7}


def main():
    src = config.get_scene(SRC_ID)
    g = registry.clean_global({"max_px": "600", "preprocess": "product"})
    ctx = _prepare(src, None, g)
    meta = preprocess.read_meta(src)
    se = float(meta["sun_elevation"])
    sin_se = np.sin(np.deg2rad(se))
    geom = sixs.geom_of(meta, {"atmo": "mls"})
    atmo, aero = {"wv": 2.5, "o3": 0.30}, {"model": "rural"}
    print("太阳高度角", se, "geom", geom)

    out_dir = os.path.join(os.path.dirname(src["root"]), NEW_ID)
    os.makedirs(out_dir, exist_ok=True)

    for key, bn in BAND_NO.items():
        if key not in ctx.paths:
            continue
        sr, _ = preprocess.calibrate(ctx.raw(key), key, src["source"],
                                     "L2", meta, 0.0)
        lut = sixs.Lut("landsat", key, geom, atmo, aero, 0.05).build()
        toa = sixs.toa_of(np.nan_to_num(sr, nan=0.0), lut.at(TRUE_AOD)["coef"])
        dn = np.round((toa * sin_se - ADD) / MULT)
        dn = np.clip(np.nan_to_num(dn, nan=0.0), 0, 65535).astype(np.uint16)
        with rasterio.open(ctx.paths[key]) as s:
            prof = s.profile.copy()
        prof.update(dtype="uint16", count=1, nodata=0)
        path = os.path.join(out_dir, f"{NEW_ID}_B{bn}.TIF")
        with rasterio.open(path, "w", **prof) as d:
            d.write(dn, 1)
        print("写出", os.path.basename(path), dn.shape, "DN 中位", int(np.median(dn[dn > 0])))

    lines = ["GROUP = LANDSAT_METADATA_FILE",
             "  GROUP = PRODUCT_CONTENTS",
             f"    SPACECRAFT_ID = \"LANDSAT_8\"",
             f"    PROCESSING_LEVEL = \"L1TP\"",
             "  END_GROUP = PRODUCT_CONTENTS",
             "  GROUP = IMAGE_ATTRIBUTES",
             f"    DATE_ACQUIRED = {meta['date']}",
             f"    SUN_ELEVATION = {se:.6f}",
             f"    SUN_AZIMUTH = {float(meta.get('sun_azimuth') or 0):.6f}",
             "  END_GROUP = IMAGE_ATTRIBUTES",
             "  GROUP = LEVEL1_RADIOMETRIC_RESCALING"]
    for key, bn in BAND_NO.items():
        lines.append(f"    REFLECTANCE_MULT_BAND_{bn} = {MULT:.6E}")
        lines.append(f"    REFLECTANCE_ADD_BAND_{bn} = {ADD:.6E}")
        lines.append(f"    RADIANCE_MULT_BAND_{bn} = {1.0e-2:.6E}")
        lines.append(f"    RADIANCE_ADD_BAND_{bn} = {-50.0:.6E}")
    lines += ["  END_GROUP = LEVEL1_RADIOMETRIC_RESCALING",
              "  GROUP = LEVEL1_THERMAL_CONSTANTS",
              "    K1_CONSTANT_BAND_10 = 774.8853",
              "    K2_CONSTANT_BAND_10 = 1321.0789",
              "  END_GROUP = LEVEL1_THERMAL_CONSTANTS",
              "END_GROUP = LANDSAT_METADATA_FILE", "END"]
    mtl = os.path.join(out_dir, f"{NEW_ID}_MTL.txt")
    with open(mtl, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("写出 MTL", mtl)

    scene = indexer.register_scene(NEW_ID, "landsat", meta["date"], None,
                                   out_dir, name=NEW_ID + "_展示")
    print("已注册", scene["scene_id"], list(scene["bands"]))

    rep = pipeline_preview(NEW_ID)


def pipeline_preview(sid):
    from backend.indices import pipeline
    return pipeline.preprocess_preview(sid, None, {"preprocess": "atcorr",
                                                   "pp_method": "6s",
                                                   "pp_aod": "auto",
                                                   "max_px": "600"})


if __name__ == "__main__":
    main()
