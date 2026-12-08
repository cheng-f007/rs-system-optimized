"""生成合成高景一号 SuperView-1 L1B 产品包，用于本底反演链路自测。

用法：python tools/make_synth_gf.py [输出目录]
产物：GF2_PMS1_E109_N38_20260901_L1A0000123456/{B1..B4,PAN}.tif + .xml
"""
import os
import sys
import xml.etree.ElementTree as ET

import numpy as np
import rasterio
from rasterio.transform import from_origin

N = 64
PRODUCT = "SV1-02_20260901_L1B0000012345_1101170212345_01"


def make(out_dir: str | None = None):
    out_dir = out_dir or os.path.join(os.path.dirname(__file__), "..",
                                      "data", "synth", PRODUCT)
    os.makedirs(out_dir, exist_ok=True)
    transform = from_origin(109.40, 38.30, 4.0, 4.0)  # 4m 多光谱
    # 构造地物：草地(NIR 高)、裸土(RED/NIR 中)、水体(蓝高/NIR 低)
    yy, xx = np.mgrid[0:N, 0:N]
    veg = (xx > N * 0.6)
    water = (yy < N * 0.3) & (xx < N * 0.4)
    # 12 bit DN：反射率 × 4096（quant=10000 时按 DN/10000 定标）
    base = {"blue": 0.08, "green": 0.10, "red": 0.06, "nir": 0.12}
    for band, sfx in (("blue", "B1"), ("green", "B2"), ("red", "B3"),
                      ("nir", "B4")):
        arr = np.full((N, N), base[band], np.float32)
        arr[veg & ~water] = {"blue": 0.05, "green": 0.09, "red": 0.04,
                             "nir": 0.42}[band]
        arr[water] = {"blue": 0.14, "green": 0.12, "red": 0.05,
                      "nir": 0.01}[band]
        dn = np.clip(arr * 10000, 1, 4095).astype(np.uint16)
        with rasterio.open(os.path.join(out_dir, f"{PRODUCT}_{sfx}.tif"), "w",
                           driver="GTiff", height=N, width=N, count=1,
                           dtype="uint16", crs="EPSG:4326",
                           transform=transform, nodata=0) as dst:
            dst.write(dn, 1)
    # 全色 0.5m
    pan = np.clip(np.full((N * 4, N * 4), 800, np.uint16), 1, 4095)
    with rasterio.open(os.path.join(out_dir, f"{PRODUCT}_PAN.tif"), "w",
                       driver="GTiff", height=N * 4, width=N * 4, count=1,
                       dtype="uint16", crs="EPSG:4326",
                       transform=from_origin(109.40, 38.30, 0.5, 0.5)) as dst:
        dst.write(pan, 1)
    # 元数据 XML（定标系数 gain/offset）
    root = ET.Element("ProductMetaData")
    for k, v in (("Gain", "1.0"), ("Offset", "0.0"),
                 ("Quantization", "10000"), ("SunElevation", "58.5"),
                 ("CenterLongitude", "109.48"), ("CenterLatitude", "38.17")):
        ET.SubElement(root, k).text = v
    ET.ElementTree(root).write(os.path.join(out_dir, f"{PRODUCT}_metadata.xml"),
                               encoding="utf-8", xml_declaration=True)
    print(out_dir)
    return out_dir


if __name__ == "__main__":
    make(sys.argv[1] if len(sys.argv) > 1 else None)
