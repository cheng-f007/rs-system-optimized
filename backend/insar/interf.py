"""干涉图生成、相干性、多视与 Goldstein 滤波"""
import numpy as np
from scipy import ndimage


def interferogram(master: np.ndarray, slave: np.ndarray) -> np.ndarray:
    """干涉复数：master · conj(slave)（相位 = 相位差）"""
    return (master * np.conj(slave)).astype(np.complex64)


def coherence(master: np.ndarray, slave: np.ndarray, box: int = 5,
              looks: int = 1) -> np.ndarray:
    """空间相干性（归一化复相关幅度）

    γ = |Σ m·s*| / sqrt(Σ|m|²·Σ|s|²)，滑动窗口统计。
    - 窗口随多视数 looks 自适应取 7~11（默认 box=None 时生效；显式 box 会被
      放大到至少自适应值），窗口越大估计偏差越小；
    - 去小样本正偏：γ_corr = (γ − 1/L)/(1 − 1/L)，L = box²·looks² 为等效独立视数。
    新增 looks 关键字参数，旧调用（仅 box）完全兼容。
    """
    looks = max(1, int(looks or 1))
    adaptive = int(np.clip(4 + 2 * looks, 7, 11))
    box = adaptive if box is None else int(box)
    box = int(np.clip(box, 3, 15))
    if looks > 1:
        box = max(box, adaptive)
    num = ndimage.uniform_filter(np.real(master * np.conj(slave)), box) \
        + 1j * ndimage.uniform_filter(np.imag(master * np.conj(slave)), box)
    mm = ndimage.uniform_filter(np.abs(master) ** 2, box)
    ss = ndimage.uniform_filter(np.abs(slave) ** 2, box)
    den = np.sqrt(np.maximum(mm * ss, 1e-20))
    out = np.abs(num) / den
    # 小样本偏差校正（等效独立视数）
    L = max(float(box * box * looks * looks), 2.0)
    bias = 1.0 / L
    out = (out - bias) / (1.0 - bias)
    return np.clip(out, 0.0, 1.0).astype(np.float32)


def multilook(arr: np.ndarray, rg: int = 1, az: int = 1) -> np.ndarray:
    """多视（块平均；复数输入即复均值多视，保留相位）"""
    if rg <= 1 and az <= 1:
        return arr
    h, w = arr.shape
    h2, w2 = (h // az) * az, (w // rg) * rg
    a = arr[:h2, :w2]
    if np.iscomplexobj(a):
        return a.reshape(h2 // az, az, w2 // rg, rg).mean(axis=(1, 3))
    return a.reshape(h2 // az, az, w2 // rg, rg).mean(axis=(1, 3)).astype(np.float32)


def goldstein(phase: np.ndarray, alpha: float = 0.5, win: int = 32,
              coh: np.ndarray | None = None, step: int | None = None) -> np.ndarray:
    """Goldstein & Werner (1998) 干涉相位滤波（标准频域实现）

    对每个重叠窗口：
      1) 乘棋盘因子 (-1)^(x+y)，把频谱零频移到中心；
      2) FFT；3) 低通：用平滑后的幅度谱构造 H = (|FFT|/max)^α；
      4) 给定相干性时按 Zebker & Chen (2005) 在频域乘 γ^β（β=1）——
         γ 越低 H 越小，低相干区平滑越强（取代原来空域保守混合）；
      5) IFFT 后再乘棋盘因子还原； Hann 窗加权拼接。
    """
    z = np.exp(1j * np.asarray(phase, np.float32))
    h, w = z.shape
    step = step or max(win // 2, 8)
    out = np.zeros(z.shape, np.complex64)
    acc = np.zeros(z.shape, np.float32)
    hann = np.hanning(win + 2)[1:-1, None] * np.hanning(win + 2)[None, 1:-1]
    coh_arr = None
    if coh is not None:
        coh_arr = np.nan_to_num(np.asarray(coh, np.float32), nan=0.0)
    for r in range(0, max(h - win, 1), step):
        for c in range(0, max(w - win, 1), step):
            r2, c2 = min(r + win, h), min(c + win, w)
            ph = z[r:r2, c:c2]
            if ph.shape[0] < 8 or ph.shape[1] < 8:
                continue
            # 1) 棋盘因子：把相位Spectrum的载频/低频置于中心
            yy = np.arange(ph.shape[0])[:, None]
            xx = np.arange(ph.shape[1])[None, :]
            sign = np.where((yy + xx) % 2 == 0, 1.0, -1.0).astype(np.float32)
            patch = ph * sign
            # 2) FFT + 3) 低通滤波器
            spec = np.fft.fft2(patch)
            sm = ndimage.uniform_filter(np.abs(spec), 3, mode="constant")
            peak = float(sm.max())
            wgt = (sm / peak) ** alpha if peak > 1e-12 else np.zeros_like(sm)
            if coh_arr is not None:
                # Zebker & Chen：频域乘 γ^β，低相干 → 更强平滑
                gamma = float(np.clip(np.nanmean(
                    coh_arr[r:r2, c:c2]), 0.0, 1.0))
                wgt = wgt * (gamma ** 1.0)
            # 4) IFFT + 5) 还原棋盘因子
            filtered = np.fft.ifft2(spec * wgt) * sign
            k = hann[:ph.shape[0], :ph.shape[1]]
            out[r:r2, c:c2] += (filtered * k).astype(np.complex64)
            acc[r:r2, c:c2] += k
    acc = np.maximum(acc, 1e-6)
    out = out / acc
    return np.angle(out).astype(np.float32)


def residues(phase: np.ndarray) -> np.ndarray:
    """残差（缠绕相位的环路积分，±1 周期/像元）—— 解缠质量诊断"""
    ph = np.asarray(phase, np.float32)
    dx = np.angle(np.exp(1j * (ph[:, 1:] - ph[:, :-1])))
    dy = np.angle(np.exp(1j * (ph[1:, :] - ph[:-1, :])))
    r = np.zeros_like(ph)
    r[:-1, :-1] = (dx[1:, :] - dx[:-1, :] + dy[:, 1:] - dy[:, :-1]) / (2 * np.pi)
    return r
