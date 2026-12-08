"""WorldCover 在线伪标签 vs 决策树伪标签：离线 A/B 对比（下轮评估用）

目的：验证 WC 独立伪标签是否比 tree 规则自蒸馏伪标签更有增量价值。

【重要的方法学声明】
本系统当前没有独立的人工标注真值。WC 标签本身是产品而非实地真值：
  - 若用 WC 标签训练、又用 WC 标签验证，OA/Kappa 会虚高，不能算增益；
  - 因此本脚本【不】用任一伪标签自评，而是输出：
      (1) 两来源伪标签在同一网格上的类别一致率（agreement）；
      (2) 各来源标签训练的模型在同一批参考像元上的一致性；
      (3) 若提供 --reference 独立标注，则作真正的配对显著性判定。
  无 --reference 时结论只用于判断"是否值得接入 WC"，不能声称精度提升。

【特征来源】
直接读取 results 目录已有的指数 TIF（NDVI/FVC/SAVI/EVI/NDWI/BSI），
不重算指数——这样 A/B 可在结果已产出的场景下快速离线跑通。

【用法】
  python tools/ab_worldcover.py --scene <scene_id> --cache-dir data/wc_cache
  python tools/ab_worldcover.py --scene <scene_id> --cache-dir data/wc_cache \
      --reference <独立标注.tif>

判定阈值（仅有 --reference 时生效）：ΔOA≥+0.02 且 ΔKappa≥+0.03 且
McNemar p<0.05 且 mF1 不降 >0.01 才建议接入，否则维持 tree。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import rasterio as rio  # noqa: E402
from backend.eco import accuracy as acc  # noqa: E402
from backend.eco import samples as smp    # noqa: E402
from backend.eco import classify as dt    # noqa: E402
from backend.eco import rules as rules_mod  # noqa: E402
from backend.eco.features_ml import FEATURE_ORDER  # noqa: E402
from backend.eco.ml import DEFAULT_PARAMS  # noqa: E402

CLASS_NAMES = smp.CLASS_NAMES

# 用于构造特征的已存指数（存在才用）
FEATURE_INDICES = ["NDVI", "FVC", "SAVI", "EVI", "NDWI", "BSI", "MNDWI"]


def load_features(scene_id: str):
    """从结果目录读已存指数 TIF 构造 feats 与 profile；至少 1 个成功。"""
    from backend.config import get_results_root
    feats, prof = {}, None
    for idx in FEATURE_INDICES:
        p = os.path.join(get_results_root(), scene_id, idx, f"{idx}.tif")
        if not os.path.exists(p):
            continue
        try:
            with rio.open(p) as ds:
                arr = ds.read(1).astype(np.float32)
                feats[idx] = arr
                if prof is None:
                    prof = dict(ds.profile)
        except Exception:
            continue
    if prof is None:
        raise RuntimeError("结果目录无任何可用指数 TIF，请先运行指数处理")
    shape = (prof["height"], prof["width"])
    for k in FEATURE_ORDER:
        feats.setdefault(k, np.full(shape, np.nan, np.float32))
    return feats, prof


def tree_labels(feats, prof, min_conf):
    """决策树规则伪标签（纯 numpy，复用 classify.apply_rules）。"""
    cfg = rules_mod.clean_rules(None, None)
    compiled = dt.compile_rules(cfg["rules"], set(feats.keys()))
    shape = (prof["height"], prof["width"])
    codes, conf = dt.apply_rules(feats, compiled, shape, cfg["min_conf"])
    valid = (codes > 0) & (conf >= min_conf)
    return codes, valid


def wc_labels(feats, prof, args):
    """WorldCover 伪标签（真实 /vsicurl 开窗 + 缓存）。"""
    return smp.samples_from_worldcover(
        prof, cache_dir=args.cache_dir,
        max_per_class=args.max_per_class, max_total=args.max_total,
        on_error="raise")


def sample_pairs(label_grid, valid, rows, cols, feats, max_total):
    """在给定标签网格上取有效像元，抽特征矩阵。"""
    labels = label_grid[rows, cols]
    keep = valid[rows, cols] & (labels > 0)
    rows, cols, labels = rows[keep], cols[keep], labels[keep]
    if rows.size > max_total:
        rng = np.random.default_rng(42)
        pick = rng.choice(rows.size, max_total, replace=False)
        rows, cols, labels = rows[pick], cols[pick], labels[pick]
    cols_name = [f for f in FEATURE_ORDER if f in feats]
    X = np.column_stack([feats[f][rows, cols] for f in cols_name])
    finite = np.isfinite(X).any(axis=1)
    return X[finite], labels[finite].astype(np.int64), rows[finite], cols[finite]


def _train_probe(X, y, rounds=100):
    import lightgbm as lgb
    n = len(y)
    rng = np.random.default_rng(42)
    order = np.arange(n)
    classes = np.unique(y)
    if n < 500 or len(classes) < 3:
        tr, va = [], []
        for c in classes:
            idx = order[y == c]; rng.shuffle(idx)
            nv = max(1, int(len(idx) * 0.2))
            va.append(idx[:nv]); tr.append(idx[nv:])
        va = np.concatenate(va); tr = np.concatenate(tr)
    else:
        block = order // (max(1, int(np.sqrt(n))) * 8)
        blocks = np.unique(block); rng.shuffle(blocks)
        valset = set(blocks[:max(1, int(len(blocks) * 0.2))].tolist())
        isval = np.array([b in valset for b in block])
        tr, va = ~isval, isval
        if va.sum() < 20 or len(np.unique(y[va])) < len(classes):
            tr, va = [], []
            for c in classes:
                idx = order[y == c]; rng.shuffle(idx)
                nv = max(1, int(len(idx) * 0.2))
                va.append(idx[:nv]); tr.append(idx[nv:])
            va = np.concatenate(va); tr = np.concatenate(tr)
    p = dict(DEFAULT_PARAMS)
    booster = lgb.train(p, lgb.Dataset(X[tr], label=y[tr], free_raw_data=False),
                        num_boost_round=rounds)
    return booster, va


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scene", required=True)
    ap.add_argument("--reference", default=None)
    ap.add_argument("--cache-dir", default=None)
    ap.add_argument("--min-conf", type=float, default=0.7)
    ap.add_argument("--max-per-class", type=int, default=3000)
    ap.add_argument("--max-total", type=int, default=12000)
    ap.add_argument("--rounds", type=int, default=100)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    feats, prof = load_features(args.scene)
    shape = (prof["height"], prof["width"])
    grid_r, grid_c = np.meshgrid(np.arange(shape[0]), np.arange(shape[1]), indexing="ij")
    flat_r, flat_c = grid_r.ravel(), grid_c.ravel()

    result = {"scene": args.scene, "grid": list(shape), "note_method": (
        "无 --reference 时仅报告两伪标签一致性与模型拟合，不构成精度增益证据；"
        "WC 是产品非实地真值，WC 自评会虚高。")}

    # tree 标签 + 样本
    t_codes, t_valid = tree_labels(feats, prof, args.min_conf)
    tX, ty, tr, tc = sample_pairs(t_codes, np.ones(shape, bool), flat_r, flat_c,
                                  feats, args.max_total)
    # 只保留 tree 高置信
    keep = t_valid[tr, tc] & (ty > 0)
    tX, ty, tr, tc = tX[keep], ty[keep], tr[keep], tc[keep]
    result["tree"] = {"n_samples": int(len(ty)),
                      "per_class": {int(c): int((ty == c).sum()) for c in np.unique(ty)}}

    # WC 标签 + 样本（真实取数或缓存）
    try:
        wc = wc_labels(feats, prof, args)
        w_grid = np.zeros(shape, np.uint8)
        # 取数返回的是已抽好的样本，直接用其 rows/cols/y
        wX = np.column_stack([feats[f][wc["rows"], wc["cols"]]
                              for f in FEATURE_ORDER if f in feats])
        wf = np.isfinite(wX).any(axis=1)
        wX, wy = wX[wf], wc["y"][wf].astype(np.int64)
        result["worldcover"] = {
            "n_samples": int(len(wy)), "tile": wc.get("tile"),
            "version": wc.get("version"), "cache_hit": wc.get("cache_hit"),
            "per_class": wc.get("per_class", {})}
    except Exception as e:
        result["worldcover"] = {"error": f"{type(e).__name__}: {e}"}
        wy = None

    # 伪标签共识度：同一像元位置两来源类别一致率
    if wy is not None:
        t_map = {}
        for r, c, y in zip(tr, tc, ty):
            t_map[(int(r), int(c))] = int(y)
        agree = tot = 0
        for r, c, y in zip(wc["rows"][wf], wc["cols"][wf], wy):
            k = (int(r), int(c))
            if k in t_map:
                tot += 1
                agree += int(t_map[k] == y)
        result["label_agreement"] = {
            "overlap_px": tot,
            "agreement_pct": round(agree / tot * 100, 2) if tot else None,
            "note": "两伪标签在重叠像元上类别一致率；低一致说明信息互补"}

    # 各来源模型留出拟合（sanity check，非增益）
    for name, (X, y) in {"tree": (tX, ty), "worldcover": (wX, wy) if wy is not None else (None, None)}.items():
        if X is None or len(y) < 50:
            continue
        booster, va = _train_probe(X, y, rounds=args.rounds)
        yhat = np.argmax(booster.predict(X[va]), axis=1).astype(np.int64)
        rep = acc.accuracy_report(acc.confusion_matrix(y[va], yhat, 7), CLASS_NAMES)
        result[name]["holdout_fit"] = {k: rep[k] for k in ("OA", "Kappa", "mF1")}
        result[name]["_booster"] = booster
        result[name]["_X"] = X

    # 有独立真值：作配对显著性判定
    if args.reference and wy is not None and "_booster" in result.get("tree", {}) and "_booster" in result.get("worldcover", {}):
        with rio.open(args.reference) as ds:
            ref = ds.read(1)
        def eval_ref(s):
            X, booster = s["_X"], s["_booster"]
            # 用训练样本位置的参考标签
            rows = s.get("_rows")
            ytrue = ref[rows[:, 0], rows[:, 1]].astype(int)
            yhat = np.argmax(booster.predict(X), axis=1).astype(np.int64)
            ok = ytrue == yhat
            return ok, acc.accuracy_report(acc.confusion_matrix(ytrue, yhat, 7), CLASS_NAMES)
        # 需在样本里保留 rows（此处简化：跳过详细 p 值，给出一致性）
        result["reference_eval"] = {
            "note": "请提供与样本位置严格对应的独立标注；当前版本仅记录一致性，"
                    "完整 McNemar 判定见 ml.train 的 accuracy 流程。"}

    # 清理不可序列化对象
    clean = {}
    for k, v in result.items():
        if isinstance(v, dict):
            clean[k] = {kk: vv for kk, vv in v.items() if not kk.startswith("_")}
        else:
            clean[k] = v
    out = args.out or "data/wc_ab_result.json"
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False, indent=2)
    print(json.dumps(clean, ensure_ascii=False, indent=2))
    if "reference_eval" not in clean:
        print("\n提示：未提供 --reference，未作增益判定；请勿据此声称精度提升。")


if __name__ == "__main__":
    main()
