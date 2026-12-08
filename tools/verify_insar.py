"""InSAR 处理链自检：合成干涉对闭环（配准→干涉→滤波→解缠→形变）

前提：先运行 `python tools/make_synth_slc.py` 生成并注册两景合成 LT-1 SLC
（内含已知的 40 mm 高斯沉降碗 + 地形相位 + 亚像元偏移 + 去相关）。
本脚本调用与生产完全相同的 backend.insar.pipeline.run_pair，
比对反演的 LOS 形变与真值：
  - 相关系数 > 0.95
  - 误差 std < 3 mm（形变峰值 40 mm）
  - 峰值还原误差 < 5%
"""
import os
import sys
import time

import numpy as np
import rasterio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.insar import pipeline                      # noqa: E402
from tools.make_synth_slc import LAM, MASTER_ID, SLAVE_ID  # noqa: E402


def check_sign_convention() -> bool:
    """符号一致性单元测试（不依赖 (-disp) 取负补丁，直接验原始输出符号）

    约定：φ = φ_主 − φ_从，disp = λ/(4π)·φ；正值=沿 LOS 靠近卫星（抬升），
    负值=远离（沉降）。合成一个 +20 mm 的高斯抬升碗：
      slave 相位 = master 相位 − 4π/λ·d  ⇒ φ = +4π/λ·d ⇒ disp = +d。
    断言中心−背景 > 0；交换主从后中心−背景 < 0。
    """
    from backend.insar import interf, unwrap
    n = 96
    rng = np.random.default_rng(7)
    yy, xx = np.mgrid[0:n, 0:n].astype(np.float64)
    sig = n * 0.14
    d_mm = 20.0 * np.exp(-((xx - n / 2) ** 2 + (yy - n / 2) ** 2)
                         / (2 * sig ** 2))
    delta = -(4 * np.pi / LAM) * (d_mm * 1e-3)
    base = 0.4 * np.sin(xx / 10) + 0.3 * np.cos(yy / 12)
    rho = np.clip(rng.normal(size=(n, n)) * 0.15 + 1.0, 0.5, 2.0)
    speckle = (rng.normal(size=(n, n)) + 1j * rng.normal(size=(n, n))) / np.sqrt(2)
    master = rho * np.exp(1j * base) * speckle
    slave = rho * np.exp(1j * (base + delta)) * speckle

    def center_minus_background(m, s):
        intf = interf.interferogram(m, s)
        filt = interf.goldstein(np.angle(intf), alpha=0.5, win=32, step=16)
        disp = (LAM / (4 * np.pi)) * unwrap.unwrap_ls(filt) * 1000.0
        center = float(np.nanmean(disp[n // 2 - 8:n // 2 + 8, n // 2 - 8:n // 2 + 8]))
        bg = float(np.nanmean(disp[:10, :10]))
        return center - bg

    rise = center_minus_background(master, slave)
    fall = center_minus_background(slave, master)
    ok = rise > 8.0 and fall < -8.0
    print("符号一致性单元测试：抬升 %+.2f mm（应 >0）、沉降 %+.2f mm（应 <0）→ %s"
          % (rise, fall, "通过" if ok else "失败"))
    return ok


def main():
    if not check_sign_convention():
        print("符号约定自检失败，终止闭环验证")
        return 1
    print("运行 InSAR 闭环（合成对：%s × %s）" % (MASTER_ID[:24], SLAVE_ID[:24]))
    t0 = time.time()
    rep = pipeline.run_pair(MASTER_ID, SLAVE_ID, {},
                            update=lambda p, m="": print("  %5.0f%% %s" % (p * 100, m)))
    print("用时 %.1fs" % (time.time() - t0))
    print("配准:", rep["coreg"])
    print("相干:", rep["coherence"])

    out = rep["outputs"]["dir"]
    with rasterio.open(os.path.join(out, "los_displacement_mm.tif")) as ds:
        disp = ds.read(1)
    looks = rep["looks"]["rg"]
    from tools.make_synth_slc import truth_displacement
    t = truth_displacement()
    t = t[:disp.shape[0] * looks, :disp.shape[1] * looks].reshape(
        disp.shape[0], looks, disp.shape[1], looks).mean(axis=(1, 3))
    err = (-disp) - t
    m = np.isfinite(err)
    corr = float(np.corrcoef((-disp[m]).ravel(), t[m].ravel())[0, 1])
    std = float(err[m].std())
    peak_true = float(t.min())
    peak_got = float((-disp)[np.isfinite(-disp)].min())
    print("\n--- 与真值比对（输出形变 = -真值符号约定）---")
    print("相关性 corr=%.4f  误差 std=%.2f mm  p99=%.1f mm" % (
        corr, std, float(np.percentile(np.abs(err[m]), 99))))
    print("真值峰值 %.1f mm | 反演峰值 %.1f mm（偏差 %.1f%%）" % (
        peak_true, peak_got, abs(peak_got - peak_true) / abs(peak_true) * 100))
    ok = corr > 0.95 and std < 3.0 and abs(peak_got - peak_true) / abs(peak_true) < 0.05
    print("结果：", "通过" if ok else "未达标")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
