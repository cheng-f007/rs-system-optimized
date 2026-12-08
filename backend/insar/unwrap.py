"""相位解缠：DCT 最小二乘法（Ghiglia & Romero 1994）

最小二乘解缠求 φ 使 ‖∇φ − Wrap∇φ‖² 最小，等价于解带 Neumann 边界的
Poisson 方程 ∇²φ = div(Θ)。通过 DCT 变换在对角化域直接求解，无迭代、
对大图也能秒级完成。相比枝切法，最小二乘对残差点「平滑抹过」，
适合快视级形变分析；要求高精度时建议外部 SNAPHU 精化解缠。
"""
import numpy as np
from scipy.fft import dctn, idctn


def _poisson_rhs(dx: np.ndarray, dy: np.ndarray) -> np.ndarray:
    """由缠绕梯度构造 div(Θ)：(h, w) 网格上

    rho[i,j] = dx[i,j] − dx[i,j−1] + dy[i,j] − dy[i−1,j]
    其中 dx 的最后一列、dy 的最后一行视为 0（Neumann 边界）。
    dx 形状 (h, w−1)，dy 形状 (h−1, w)。
    """
    h, w = dx.shape[0], dy.shape[1]
    rho = np.zeros((h, w), np.float64)
    rho[:, :-1] += dx
    rho[:, 1:] -= dx
    rho[:-1, :] += dy
    rho[1:, :] -= dy
    return rho


def unwrap_ls(phase: np.ndarray, pad: int = 32) -> np.ndarray:
    """最小二乘相位解缠，输入输出均为 radians 的二维数组

    先做镜像填充再解缠：镜像使边界法向导数趋于 0（Neumann 条件自然满足），
    可明显削弱最小二乘解的边缘伪影。
    """
    ph = np.asarray(phase, np.float32)
    if pad > 0 and min(ph.shape) > 4 * pad:
        ph = np.pad(ph, pad, mode="reflect")
        return unwrap_ls(ph, pad=0)[pad:-pad, pad:-pad]
    dx = np.angle(np.exp(1j * (ph[:, 1:] - ph[:, :-1]))).astype(np.float64)
    dy = np.angle(np.exp(1j * (ph[1:, :] - ph[:-1, :]))).astype(np.float64)
    rho = _poisson_rhs(dx, dy)

    h, w = rho.shape
    # Neumann 边界的 Poisson 方程 DCT 求解：
    #   φ_hat(m,n) = ρ_hat(m,n) / (2cos(πm/M) + 2cos(πn/N) − 4)，(m,n)≠(0,0)
    p = dctn(rho, type=2, norm="ortho")
    mm, nn = np.meshgrid(np.arange(h), np.arange(w), indexing="ij")
    denom = (2.0 * np.cos(np.pi * mm / h) + 2.0 * np.cos(np.pi * nn / w) - 4.0)
    denom[0, 0] = 1.0                   # 常数项不可观（任意整体偏移），置非零
    phi_hat = p / denom
    phi_hat[0, 0] = 0.0                 # 去掉常数分量（解缠对整体偏移不敏感）
    out = idctn(phi_hat, type=2, norm="ortho")
    return out.astype(np.float32)


def quality_gate(phase: np.ndarray, threshold: float = 0.002) -> dict:
    """解缠质量门控：按残差点密度判断是否低置信度。

    残差点来自 interf.residues（缠绕相位的 2π 环路积分）；密度 = n_res / 像元数。
    超过 threshold 时建议改用 SNAPHU 精解缠，并在 report 标记 low_confidence。
    """
    from .interf import residues
    ph = np.asarray(phase, np.float32)
    n_res = int(np.sum(np.abs(residues(ph)) > 0.5))
    density = n_res / max(int(ph.size), 1)
    low_confidence = bool(density > threshold)
    return {
        "residues": n_res,
        "density": round(density, 6),
        "threshold": threshold,
        "low_confidence": low_confidence,
        "suggestion": ("残差点密度超限，最小二乘解缠置信度低：建议 SNAPHU 精解缠，"
                       "并检查配准/相干性或缩短时间基线"
                       if low_confidence else "残差点密度正常，可用于快视级判读"),
    }


def fit_surface(phase: np.ndarray, mask: np.ndarray | None = None,
                order: int = 2) -> tuple:
    """拟合缓变趋势面（轨道误差 / 平地残余），返回 (趋势面, 系数)"""
    h, w = phase.shape
    rr, cc = np.meshgrid(np.arange(h, dtype=np.float64) / max(h - 1, 1),
                         np.arange(w, dtype=np.float64) / max(w - 1, 1),
                         indexing="ij")
    terms = [np.ones_like(rr), rr, cc]
    if order >= 2:
        terms += [rr * cc, rr ** 2, cc ** 2]
    A = np.stack([t.ravel() for t in terms], axis=1)
    b = np.asarray(phase, np.float64).ravel()
    if mask is not None:
        sel = np.asarray(mask, bool).ravel()
        if sel.sum() >= 30:
            A, b = A[sel], b[sel]
    coef, *_ = np.linalg.lstsq(A, b, rcond=None)
    trend = sum(c * t for c, t in zip(coef, terms))
    return trend.astype(np.float32), coef
