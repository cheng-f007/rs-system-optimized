"""复配准：幅度互相关估计偏移 → 多项式拟合 → 双线性重采样从影像

干涉要求主从影像配准到 1/8 像元以内，否则相干性急剧下降。
这里采用 InSAR 通用做法（无 DEM/轨道精细模型时的标准回退方案）：
  1) 主从影像幅度图上按规则网格取窗口，FFT 归一化互相关找整数偏移；
  2) 抛物线拟合求亚像元偏移；
  3) 二次多项式拟合偏移场（吸收轨道误差造成的缓变偏移）；
  4) 按偏移场对从影像双线性重采样。
"""
import numpy as np
from scipy import ndimage
from scipy.signal import fftconvolve


def _ncc_offset(patch_m: np.ndarray, patch_s: np.ndarray,
                search: int) -> tuple:
    """归一化互相关找 (az, rg) 整数偏移，返回 (drow, dcol, ncc 峰值)

    patch_m 尺寸 (h, w)；patch_s 是四周各多留 search 像元的窗口，
    即 (h+2·search, w+2·search)。若 master[r,c] ≈ slave[r+drow, c+dcol]，
    返回 (drow, dcol) 及该偏移处的归一化相关峰值。

    用 scipy.signal.fftconvolve 一次 FFT 得到整幅 (2·search+1)² 互相关面，
    取代原来的暴力逐偏移滑窗：大搜索范围下快一个数量级，峰值位置与精度一致。
    """
    m = np.asarray(patch_m, np.float64)
    s = np.asarray(patch_s, np.float64)
    m = m - m.mean()
    nm = np.linalg.norm(m)
    if nm < 1e-9 or s.std() < 1e-9:
        return 0, 0, 0.0
    h, w = m.shape
    kernel = np.ones((h, w), np.float64)
    # corr[i,j] = Σ m[u,v]·s[u+i,v+j]；valid 输出形状恰为 (2s+1, 2s+1)
    corr = fftconvolve(s, m[::-1, ::-1], mode="valid")
    # 各偏移处 sub 的局部方差（利用 m 零均值：Σm·(s−mean)=Σm·s）
    sum_s = fftconvolve(s, kernel, mode="valid")
    sum_s2 = fftconvolve(s * s, kernel, mode="valid")
    var_s = sum_s2 - sum_s * sum_s / (h * w)
    grid = np.clip(corr / (nm * np.sqrt(np.maximum(var_s, 0.0)) + 1e-12),
                   -1.0, 1.0)
    gy, gx = np.unravel_index(np.argmax(grid), grid.shape)
    drow, dcol = gy - search, gx - search
    ncc = float(grid[gy, gx])
    # 抛物线亚像元拟合（在 ncc 峰邻域上，与原暴力实现同一公式）
    sub_r = sub_c = 0.0
    if 0 < gy < grid.shape[0] - 1:
        a, b, c = grid[gy - 1, gx], grid[gy, gx], grid[gy + 1, gx]
        if a - 2 * b + c < 0:
            sub_r = 0.5 * (a - c) / (a - 2 * b + c)
    if 0 < gx < grid.shape[1] - 1:
        a, b, c = grid[gy, gx - 1], grid[gy, gx], grid[gy, gx + 1]
        if a - 2 * b + c < 0:
            sub_c = 0.5 * (a - c) / (a - 2 * b + c)
    return drow + sub_r, dcol + sub_c, max(min(ncc, 1.0), 0.0)


def estimate_offsets(amp_m: np.ndarray, amp_s: np.ndarray,
                     win: int = 64, step: int = 128, search: int = 6,
                     min_ncc: float = 0.15) -> dict:
    """网格化估计主从影像偏移，返回 {rows, cols, drow, dcol, ncc, mean, ok}

    rows/cols 是各窗口中心坐标；drow/dcol 是「从影像相对主影像」的偏移
    （含亚像元）。win 为半窗宽，窗口之间间隔 step。
    """
    h, w = amp_m.shape
    centers, drows, dcols, nccs = [], [], [], []
    for r in range(win + search, h - win - search, step):
        for c in range(win + search, w - win - search, step):
            pm = amp_m[r - win:r + win, c - win:c + win]
            ps = amp_s[r - win - search:r + win + search,
                       c - win - search:c + win + search]
            drow, dcol, ncc = _ncc_offset(pm, ps, search)
            if ncc < min_ncc:
                continue
            centers.append((r, c))
            drows.append(float(drow))
            dcols.append(float(dcol))
            nccs.append(ncc)
    if len(centers) < 6:
        return {"rows": np.zeros((0,)), "cols": np.zeros((0,)),
                "drow": np.zeros((0,)), "dcol": np.zeros((0,)),
                "ncc": np.zeros((0,)), "mean": (0.0, 0.0), "ok": False}
    rows = np.array([p[0] for p in centers], float)
    cols = np.array([p[1] for p in centers], float)
    return {"rows": rows, "cols": cols,
            "drow": np.array(drows), "dcol": np.array(dcols),
            "ncc": np.array(nccs),
            "mean": (float(np.median(drows)), float(np.median(dcols))),
            "ok": True}


def fit_polynomial(offsets: dict, order: int = 2) -> tuple:
    """二次多项式拟合偏移场：drow(az), dcol(rg) 关于 (row, col)

    返回 (poly_row, poly_col) —— 两个可调用函数；样本不足时退化为常数偏移。
    """
    rows, cols = offsets["rows"], offsets["cols"]
    if rows.size < 6:
        mr, mc = offsets.get("mean", (0.0, 0.0))
        return (lambda r, c: np.full_like(np.asarray(r, float), mr, dtype=float),
                lambda r, c: np.full_like(np.asarray(c, float), mc, dtype=float))
    terms = [np.ones_like(rows), rows, cols]
    if order >= 2:
        terms += [rows * cols, rows ** 2, cols ** 2]
    A = np.stack(terms, axis=1)
    coef_r, *_ = np.linalg.lstsq(A, offsets["drow"], rcond=None)
    coef_c, *_ = np.linalg.lstsq(A, offsets["dcol"], rcond=None)

    def poly(vals, coef):
        rr, cc = vals
        out = coef[0] + coef[1] * rr + coef[2] * cc
        if len(coef) >= 6:
            out = (out + coef[3] * rr * cc + coef[4] * rr ** 2
                   + coef[5] * cc ** 2)
        return out

    return (lambda r, c: poly((np.asarray(r, float), np.asarray(c, float)), coef_r),
            lambda r, c: poly((np.asarray(r, float), np.asarray(c, float)), coef_c))


def resample(slave: np.ndarray, poly_row, poly_col,
             return_mask: bool = False):
    """按偏移场对从影像重采样：master[r,c] ↔ slave[r+drow, c+dcol]

    偏移在窗口里是「slave 相对 master」的偏移，因此采样点 = 网格 + 偏移。
    用三次 B 样条（order=3）插值复数 SLC，较双线性更锐利、亚像元配准更准。
    边界外填 0；return_mask=True 时额外返回有效像元 mask（排除插值核触及
    边界的零填充区域），供调用方写 nodata。默认仍只返回数组，签名兼容。
    """
    h, w = slave.shape
    rr, cc = np.meshgrid(np.arange(h, dtype=float), np.arange(w, dtype=float),
                         indexing="ij")
    dr = poly_row(rr, cc)
    dc = poly_col(rr, cc)
    sr, sc = rr + dr, cc + dc
    coords = np.stack([sr, sc])
    out = ndimage.map_coordinates(slave, coords, order=3, mode="constant",
                                  cval=0.0 + 0.0j).astype(slave.dtype)
    if not return_mask:
        return out
    # 三次样条核半径约 2 像元：采样中心离边缘 >= 2 才视为有效
    valid = ((sr >= 1.5) & (sr <= h - 2.5) & (sc >= 1.5) & (sc <= w - 2.5))
    return out, valid


def align_shape(master: np.ndarray, slave: np.ndarray) -> tuple:
    """尺寸略有差异时先裁到公共尺寸（同景产品一般一致或差几行）"""
    h = min(master.shape[0], slave.shape[0])
    w = min(master.shape[1], slave.shape[1])
    return master[:h, :w], slave[:h, :w]
