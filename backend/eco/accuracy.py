"""分类精度评价：混淆矩阵 + OA/Kappa/PA/UA/F1/AWA，纯 numpy 实现（不依赖 sklearn）

所有指标基于混淆矩阵 M[N,N]（行=参考/真实类，列=预测类），类别编码 0..N-1。
专家裁决：精度评价去处不引 sklearn；McNemar 的卡方尾概率用 scipy.stats.chi2。
"""
import numpy as np


def _rnd(v, n: int = 4):
    """round 后过滤 NaN/Inf，保证可 JSON 序列化"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f, n) if np.isfinite(f) else None


def confusion_matrix(y_true, y_pred, n_classes: int) -> np.ndarray:
    """混淆矩阵 M[i,j]=真实 i 被判为 j 的样本数，O(N) 向量化无 sklearn。"""
    y_true = np.asarray(y_true, dtype=np.int64).ravel()
    y_pred = np.asarray(y_pred, dtype=np.int64).ravel()
    if y_true.shape != y_pred.shape:
        raise ValueError("y_true 与 y_pred 长度不一致")
    valid = ((y_true >= 0) & (y_true < n_classes) &
             (y_pred >= 0) & (y_pred < n_classes))
    idx = y_true[valid] * n_classes + y_pred[valid]
    return np.bincount(idx, minlength=n_classes * n_classes).reshape(
        n_classes, n_classes)


def accuracy_report(M: np.ndarray, class_names: dict | None = None) -> dict:
    """从混淆矩阵计算完整精度指标。

    OA=trace/N；Kappa=(po-pe)/(1-pe)；PA=diag/行和(召回)；UA=diag/列和(查准)；
    F1=2·PA·UA/(PA+UA)；AWA=Σ(PA_i·support_i)/N；mF1=各类 F1 宏平均。
    """
    M = np.asarray(M, dtype=float)
    n = float(M.sum())
    diag = np.diag(M)
    rows = M.sum(axis=1)   # 每类真实样本数（support）
    cols = M.sum(axis=0)   # 每类预测数
    with np.errstate(divide="ignore", invalid="ignore"):
        OA = diag.sum() / n if n > 0 else 0.0
        po = OA
        pe = np.sum(rows * cols) / (n * n) if n > 0 else 0.0
        kappa = (po - pe) / (1 - pe) if (1 - pe) > 1e-12 else 0.0
        PA = np.where(rows > 0, diag / np.maximum(rows, 1), np.nan)
        UA = np.where(cols > 0, diag / np.maximum(cols, 1), np.nan)
        denom = PA + UA
        F1 = np.where(np.isfinite(PA) & np.isfinite(UA) & (denom > 0),
                      2 * PA * UA / np.maximum(denom, 1e-12), np.nan)
    AWA = float(np.nansum(PA * rows) / n) if n > 0 else 0.0
    mF1 = float(np.nanmean(F1)) if np.isfinite(F1).any() else 0.0
    per_class = []
    for i in range(M.shape[0]):
        per_class.append({
            "code": i, "name": (class_names or {}).get(i, str(i)),
            "support": int(rows[i]), "PA": _rnd(PA[i]),
            "UA": _rnd(UA[i]), "F1": _rnd(F1[i]),
        })
    return {
        "N": int(n), "OA": _rnd(OA), "Kappa": _rnd(kappa),
        "AWA": _rnd(AWA), "mF1": _rnd(mF1),
        "matrix": M.astype(int).tolist(), "per_class": per_class,
    }


def mcnemar(correct_a, correct_b) -> dict:
    """配对 McNemar 检验（连续性校正）。

    correct_a/b：两分类器在同一验证集上的 0/1 正确性向量。
    b=A对B错，c=A错B对；chi2=(|b-c|-1)^2/(b+c)；p<0.05 判差异显著。
    """
    a = np.asarray(correct_a, dtype=bool).ravel()
    b_ = np.asarray(correct_b, dtype=bool).ravel()
    if a.shape != b_.shape:
        raise ValueError("两分类器长度不一致")
    b = int(np.sum(a & ~b_))
    c = int(np.sum(~a & b_))
    n = b + c
    if n == 0:
        return {"b": b, "c": c, "chi2": 0.0, "p": 1.0,
                "significant": False, "better": "tie",
                "note": "两分类器预测完全一致"}
    try:
        from scipy.stats import chi2 as chi2_dist
        chi2 = (abs(b - c) - 1) ** 2 / n
        p = float(chi2_dist.sf(chi2, 1))
    except Exception:
        # 无 scipy 时给临界值判断（df=1, alpha=0.05 -> 3.841）
        chi2 = (abs(b - c) - 1) ** 2 / n
        p = None
    return {"b": b, "c": c, "chi2": round(chi2, 4),
            "p": round(p, 6) if p is not None else None,
            "significant": bool(p < 0.05) if p is not None else bool(chi2 > 3.841),
            "better": "B(ML)" if c > b else "A(tree)" if b > c else "tie"}


def area_adjusted_estimate(M, A_total: float, area_weights=None) -> dict:
    """基于混淆矩阵的面积无偏估计（Olofsson/Goodchild 良好实践）。

    Â_k = Σ_i A_i · M[i,k]/row_i，A_i 为参考类 i 的真实面积。
    无 area_weights 时以样本行边际比例×A_total 作 A_i 的近似（等概率抽样退化式）。
    """
    M = np.asarray(M, dtype=float)
    rows = M.sum(axis=1)
    n = M.sum()
    if n <= 0 or A_total <= 0:
        return {"areas_km2": [], "note": "无有效样本或面积"}
    if area_weights is None:
        A_i = (rows / n) * A_total
        basis = "样本行边际比例×总面积（等概率近似）"
    else:
        A_i = np.asarray(area_weights, dtype=float) * A_total
        basis = "用户提供的参考类面积权重"
    with np.errstate(divide="ignore", invalid="ignore"):
        frac = M / np.maximum(rows[:, None], 1)
    A_hat = np.nansum(A_i[:, None] * frac, axis=0)
    return {
        "areas_km2": [round(float(v), 4) for v in A_hat],
        "pct": [round(float(v) / A_hat.sum() * 100, 2) if A_hat.sum() > 0 else 0
                for v in A_hat],
        "basis": basis,
        "note": "面积校正估计，参考类面积先验越准结果越可靠",
    }


def spatial_block_ids(rows, cols, block_size: int = 64) -> np.ndarray:
    """把样本像元坐标映射到空间块 id，供空间分块 CV 使用（防空间自相关虚高）。"""
    rows = np.asarray(rows, dtype=np.int64)
    cols = np.asarray(cols, dtype=np.int64)
    return (rows // block_size) * 100000 + (cols // block_size)


def spatial_holdout(rows, cols, val_frac: float = 0.2, block_size: int = 64,
                    seed: int = 42):
    """按空间块划分 train/val 索引（块级划分，避免随机划分泄漏）。"""
    bid = spatial_block_ids(rows, cols, block_size)
    blocks = np.unique(bid)
    rng = np.random.default_rng(seed)
    rng.shuffle(blocks)
    n_val = max(1, int(len(blocks) * val_frac))
    val_blocks = set(blocks[:n_val].tolist())
    is_val = np.array([int(x) in val_blocks for x in bid])
    return np.nonzero(~is_val)[0], np.nonzero(is_val)[0], len(blocks)
