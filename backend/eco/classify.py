"""知识决策树分类：numpy 逐像元判定，输出类别编码栅格 + 置信度

不依赖 sklearn。按规则优先级短路赋值；置信度 = 满足条件的规则数 / 总规则数，
低于阈值的像元归为 0（未分类），提示人工复核。
"""
import numpy as np

from ..indices.pipeline import compute_array, get_scene
from .rules import clean_rules, default_rules


def features(scene_id: str, bbox=None, gopts=None, params=None,
             adjust=None, clip=None) -> tuple[dict, dict]:
    """按需计算分类所需指数，返回 (特征字典, profile)

    四波段传感器（GF/SV1，无 SWIR）自动用 NDWI 替代 MNDWI、BSI4B 替代 BSI。
    """
    sc = get_scene(scene_id)
    if not sc:
        raise RuntimeError(f"场景 {scene_id} 不存在")
    four_band = sc.get("source") == "gf"
    # NDVI/FVC 所有光学传感器都有；NDWI(G-NIR)、EVI(蓝绿红近红) 四波段也能算
    need = ["NDVI", "FVC", "NDWI", "EVI"]
    feats = {}
    prof = None
    for idx in need:
        try:
            arr, p = compute_array(scene_id, idx, bbox, None, gopts, adjust, clip)
        except Exception:
            continue      # 缺波段/无热红外时不阻断，规则自动降级
        feats[idx] = arr
        prof = p
    if prof is None:
        raise RuntimeError("无法计算任何分类特征（NDVI/FVC/NDWI/EVI 均失败）")
    # MNDWI（需 SWIR）与 BSI（需 SWIR）：仅三波段以上传感器额外计算
    if not four_band:
        for idx in ("MNDWI", "BSI"):
            try:
                arr, p = compute_array(scene_id, idx, bbox, None, gopts, adjust, clip)
                feats[idx] = arr
                prof = p
            except Exception:
                pass
    # 四波段裸土/建筑代理 BSI4B = (RED - BLUE)/(RED + BLUE)
    # 裸土与建筑 RED>BLUE 为正，健康植被 RED<BLUE 为负；与低 NDVI 联判城镇。
    # 直接读反射率波段（不经指数注册表，避免把 BSI4B 混入 9 类标准化产品）。
    if four_band and "NDVI" in feats:
        try:
            from ..indices.pipeline import _prepare
            ctx = _prepare(sc, bbox, gopts or {}, None, clip, adjust)
            blue = ctx.refl("blue")
            red = ctx.refl("red")
            with np.errstate(divide="ignore", invalid="ignore"):
                bsi = (red - blue) / (red + blue)
            feats["BSI4B"] = bsi.astype(np.float32)
        except Exception:
            # 退化：无法读取波段时置中性值，alt 规则不会误命中
            feats["BSI4B"] = np.zeros_like(feats["NDVI"], np.float32)
    return feats, prof


def compile_rules(rules: list[dict], available: set | None = None) -> list[tuple[int, list]]:
    """校验规则结构并编译为 (code, [(index, op, threshold), ...])

    available: 可用的特征键集合。若某条规则的主判据 all 里有缺失特征
    （典型：四波段传感器无 MNDWI/BSI），且该规则定义了 alt 替代判据，
    则改用 alt，实现按传感器自动降级；否则沿用 all。
    """
    out = []
    op_map = {">": np.greater, "<": np.less, ">=": np.greater_equal,
              "<=": np.less_equal}
    for rule in rules:
        code = int(rule.get("code", 0))
        primary = rule.get("all") or []
        alt = rule.get("alt") or []
        conds = primary
        if available is not None and alt:
            need = {str(c[0]) for c in primary if len(c) >= 3}
            if not need.issubset(available):
                alt_need = {str(c[0]) for c in alt if len(c) >= 3}
                if alt_need.issubset(available):
                    conds = alt
        compiled = []
        for c in conds:
            if len(c) != 3:
                continue
            idx, op, th = c[0], op_map.get(c[1]), float(c[2])
            if op is not None:
                compiled.append((idx, op, th))
        if compiled:
            out.append((code, compiled))
    return out


def apply_rules(feats: dict, compiled: list, shape: tuple,
                min_conf: float = 0.35) -> tuple[np.ndarray, np.ndarray]:
    """逐像元判定，返回 (类别编码 uint8, 置信度 float32)

    所有规则为「与」条件（全命中才算该类），按优先级短路赋值。
    置信度按「歧义度」度量：某像元同时被 N 条规则命中 → 置信度 1/N，
    只有一条命中 → 1.0。用于标记森林/灌丛/草地/农田等单景重叠区，
    低于 min_conf 的像元归为 0（未分类），提示人工复核。
    """
    codes = np.zeros(shape, np.uint8)
    matched = np.zeros(shape, np.int16)   # 每个像元命中的规则数（歧义度）
    first = np.zeros(shape, np.uint8)     # 首个命中的规则编码（优先级）
    for code, conds in compiled:
        ok = np.ones(shape, bool)
        for idx, op, th in conds:
            arr = feats.get(idx)
            if arr is None:
                ok &= False
                continue
            valid = np.isfinite(arr)
            ok &= valid & op(arr, th)
        newly = ok & (matched == 0)   # 首次命中者决定类别（短路优先级）
        first[newly] = code
        matched[ok] += 1
    any_hit = matched > 0
    codes[any_hit] = first[any_hit]
    with np.errstate(divide="ignore", invalid="ignore"):
        conf = np.where(any_hit, 1.0 / np.maximum(matched, 1), 0.0).astype(np.float32)
    # 低置信（多类重叠）或未命中 → 未分类
    codes[(conf < min_conf) | ~any_hit] = 0
    return codes, conf


def classify_scene(scene_id: str, bbox=None, clip=None, gopts=None,
                   params=None, rules=None, overrides=None,
                   update=None) -> dict:
    """分类主入口：计算特征 → 决策树判定 → 落盘 → 返回统计

    rules: 规则列表（None 用默认）；overrides: 阈值覆盖字典
    """
    from .stats import area_stats
    from .io import save_eco_result

    cfg = clean_rules(rules or default_rules(), overrides)
    feats, prof = features(scene_id, bbox, gopts, params, None, clip)
    compiled = compile_rules(cfg["rules"], set(feats.keys()))
    codes, conf = apply_rules(feats, compiled,
                              (prof["height"], prof["width"]),
                              cfg["min_conf"])
    sc = get_scene(scene_id)
    stats = area_stats(codes, prof)
    meta = {
        "scene_id": scene_id,
        "date": sc.get("date") if sc else None,
        "source": sc.get("source") if sc else None,
        "thresholds": cfg["thresholds"],
        "min_conf": cfg["min_conf"],
        "rules_version": "v1",
        "note": "知识决策树（非样本训练）；阈值为经验值待标定；"
                "森林/灌丛/草地单景下重叠，低置信像元已归未分类",
        "confidence_mean": round(float(np.nanmean(conf)), 4)
        if np.isfinite(conf).any() else None,
    }
    return save_eco_result(sc, codes, prof, stats, meta)
