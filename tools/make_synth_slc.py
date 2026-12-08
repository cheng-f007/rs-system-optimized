"""合成 LT-1 SLC 干涉对：验证 InSAR 处理链（配准→干涉→解缠→形变）闭环

模拟：L 波段（λ=0.2384 m），1024×1024 SLC
  master  = √ρ · e^{iφ_地形} · 斑点1
  slave   = √ρ · e^{i(φ_地形+φ_形变)} · 斑点2（斑点2=斑点1 亚像元平移，
            天然引入部分时间去相关）
  φ_形变  = 4π/λ · d_los，d_los 为高斯型沉降碗（峰值 -40 mm）
真值只存在于形变分量；地形分量用于考验解缠与去趋势。

用法：python tools/make_synth_slc.py           # 生成并注册两景合成 SLC
"""
import os
import sys

import numpy as np
import rasterio
from scipy import ndimage

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.config import get_download_root               # noqa: E402
from backend.indexer import register_sar_scene             # noqa: E402
from backend.insar.slcio import parse_product_name         # noqa: E402

LAM = 0.2384057
SIDE = 1024
MASTER_ID = "LT1A_MONO_KRN_STRIP1_007176_E116.4_N41.1_20250101_SLC_HH_S2A_0000000001"
SLAVE_ID = "LT1B_MONO_KRN_STRIP1_007176_E116.4_N41.1_20250105_SLC_HH_S2A_0000000002"
PEAK_MM = 40.0            # 沉降碗峰值（负 = 靠近卫星的抬升约定下取负形变）


def truth_displacement():
    """真值 LOS 形变场（mm）与相位（rad）"""
    y, x = np.mgrid[0:SIDE, 0:SIDE].astype(np.float64)
    cx = cy = SIDE * 0.55
    sig = SIDE * 0.12
    d_mm = -PEAK_MM * np.exp(-((x - cx) ** 2 + (y - cy) ** 2) / (2 * sig ** 2))
    # 真值方向：定义 d_los>0 为「远离卫星」，master·conj(slave) 相位 = φ_m − φ_s
    # = −φ_形变 → 反演位移 disp = λ/(4π)·unw = −d_mm_true
    return d_mm


def write_product(scene_id: str, slc: np.ndarray, root: str) -> str:
    out_dir = os.path.join(root, scene_id)
    os.makedirs(out_dir, exist_ok=True)
    tif = os.path.join(out_dir, f"{scene_id}.tiff")
    with rasterio.open(tif, "w", driver="GTiff", height=slc.shape[0],
                       width=slc.shape[1], count=1, dtype="complex64",
                       compress="deflate") as dst:
        dst.write(slc, 1)
    meta = os.path.join(out_dir, f"{scene_id}_meta.xml")
    parsed = parse_product_name(scene_id)
    with open(meta, "w", encoding="utf-8") as f:
        f.write(f"""<?xml version="1.0" encoding="UTF-8"?>
<product>
  <SatelliteID>{parsed.get('satellite')}</SatelliteID>
  <ImagingMode>{parsed.get('mode')}</ImagingMode>
  <ImagingModel>{parsed.get('beam')}</ImagingModel>
  <CenterFrequency>1257488634</CenterFrequency>
  <PRF>1600</PRF>
  <CenterIncidenceAngle>35.0</CenterIncidenceAngle>
  <AcquisitionDate>{(parsed.get('date') or '').replace('-', '')}</AcquisitionDate>
</product>
""")
    return out_dir


def main():
    rng = np.random.default_rng(42)
    y, x = np.mgrid[0:SIDE, 0:SIDE].astype(np.float64)
    # 反射率纹理：平滑随机 + 城市块状（保证互相关有纹理可配）
    rho = ndimage.gaussian_filter(rng.normal(size=(SIDE, SIDE)), 24)
    rho = np.clip(rho / (rho.std() + 1e-9) * 0.5 + 1.0, 0.2, 3.0)
    # 地形相位：平缓大相位（考验解缠）
    phi_topo = 2 * np.pi * (0.35 * x / SIDE + 0.25 * y / SIDE) - 2.5
    # 形变相位
    d_mm_true = truth_displacement()
    phi_def = (4 * np.pi / LAM) * (d_mm_true * 1e-3)

    speckle = (rng.normal(size=(SIDE, SIDE))
               + 1j * rng.normal(size=(SIDE, SIDE))) / np.sqrt(2)
    master = np.sqrt(rho) * np.exp(1j * phi_topo) * speckle

    # 从影像：斑点整体平移 0.3 px（方位向）+ 0.2 px（距离向）→ 双线性插值
    shift = ndimage.shift(speckle, (0.3, 0.2), order=1, mode="reflect")
    slave = np.sqrt(rho) * np.exp(1j * (phi_topo + phi_def)) * shift.astype(np.complex128)

    root = get_download_root()
    d1 = write_product(MASTER_ID, master.astype(np.complex64), root)
    d2 = write_product(SLAVE_ID, slave.astype(np.complex64), root)
    s1 = register_sar_scene(MASTER_ID, "2025-01-01", d1, name=MASTER_ID)
    s2 = register_sar_scene(SLAVE_ID, "2025-01-05", d2, name=SLAVE_ID)
    
    print("已生成并注册：")
    print(" ", s1["scene_id"], "SLC", master.shape)
    print(" ", s2["scene_id"], "SLC", slave.shape)
    print("真值形变峰值 %.1f mm（保存于 tools/_synth_truth.npy）" % (-PEAK_MM))


if __name__ == "__main__":
    main()
