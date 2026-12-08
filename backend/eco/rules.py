"""六大生态系统类别定义、制图配色与知识决策树规则表

阈值均为经验值（待实地标定），集中在此文件便于调整；每次分类写入
meta.json 留档，跨期对比时校验阈值版本一致。

依赖说明（事实）：
  MNDWI / BSI 含 SWIR 波段 → 仅哨兵-2 / Landsat 可用；
  高分 GF-1/2/6 与高景 SV-1 只有 4 波段（蓝绿红近红），无 SWIR：
    - 水体用 NDWI=(G−NIR)/(G+NIR) 代理
    - 建设用地用可见光亮度 + NDVI 低值代理
  LST 需热红外 → 仅 Landsat。规则表按可用指数自动降级，不硬判缺失特征。
"""
import re

# 类别编码（0 保留给无效/云/未分类）
ECO_CLASSES = {0: "无效/未分类", 1: "森林", 2: "灌丛", 3: "草地",
               4: "湿地/水体", 5: "农田", 6: "城镇建设用地"}
# 制图配色（景观专家建议：绿系森林→灌丛→草地，teal 湿地，黄农田，红灰城镇）
ECO_COLORS = {
    0: "#E0E0E0", 1: "#1B5E20", 2: "#66BB6A", 3: "#AED581",
    4: "#00838F", 5: "#FBC02D", 6: "#C62828",
}
# 规则中用到的指数key -> 中文名（前端展示用）
INDEX_LABELS = {
    "NDVI": "NDVI 植被指数", "EVI": "EVI 增强植被指数",
    "FVC": "FVC 植被覆盖度", "MNDWI": "MNDWI 水体指数",
    "NDWI": "NDWI 水体指数", "BSI": "BSI 裸土指数",
    "BSI4B": "BSI4B 四波段裸土/建筑代理", "LST": "LST 地表温度",
}

# 默认决策树规则（按优先级短路，先判到的类先赋值）
# 每条规则: {code, name, all:[ [指数, 比较符, 阈值], ... ]}
# 阈值经验值待标定；四波段传感器自动用 NDWI/BSI4b 降级。
DEFAULT_RULES = [
    {"code": 4, "name": "湿地/水体",
     "all": [["MNDWI", ">", 0.10], ["NDVI", "<", 0.35]],
     "alt": [["NDWI", ">", 0.15], ["NDVI", "<", 0.35]],
     "note": "MNDWI>0.1 判水体（浑浊尾矿库可上调）；四波段传感器用 NDWI 代理"},
    {"code": 6, "name": "城镇建设用地",
     "all": [["NDVI", "<", 0.30], ["BSI", ">", 0.05]],
     "alt": [["NDVI", "<", 0.28], ["BSI4B", ">", 0.20]],
     "note": "低植被 + 高裸土/建筑；裸土与城镇难分，配合纹理/亮度二次判别"},
    {"code": 5, "name": "农田",
     "all": [["NDVI", ">", 0.50], ["FVC", ">", 0.60]],
     "note": "单景易与森林/灌丛混淆，低置信；有物候时按「高峰低谷」复核"},
    {"code": 1, "name": "森林",
     "all": [["NDVI", ">", 0.65], ["FVC", ">", 0.75], ["EVI", ">", 0.50]],
     "note": "高 NDVI+FVC+EVI；单景下与高覆盖农田/灌丛重叠，输出置信度"},
    {"code": 2, "name": "灌丛",
     "all": [["NDVI", ">", 0.45], ["NDVI", "<", 0.65],
             ["FVC", ">", 0.45], ["FVC", "<", 0.75]],
     "note": "中等植被覆盖；与草地边界模糊，软分+置信度提示"},
    {"code": 3, "name": "草地",
     "all": [["NDVI", ">", 0.25], ["NDVI", "<", 0.45],
             ["FVC", ">", 0.20], ["FVC", "<", 0.50]],
     "note": "低覆盖植被；干旱矿区与裸土/排土场易混，建议结合矿业专题层"},
]

# 对外暴露的规则表别名（__init__.py 与前端规则面板引用 ECO_RULES）
ECO_RULES = DEFAULT_RULES

# 可编辑参数（前端规则面板）
RULE_PARAMS = {}
for _i, _rule in enumerate(DEFAULT_RULES):
    for _j, _cond in enumerate(_rule["all"]):
        _key = f"r{_i}c{_j}_th"
        RULE_PARAMS[_key] = {"type": "number", "default": float(_cond[2]),
                             "label": f"{_rule['name']}·{_cond[0]}阈值",
                             "min": -2.0, "max": 100.0, "step": 0.01}
    for _j, _cond in enumerate(_rule.get("alt") or []):
        _key = f"r{_i}a{_j}_th"
        RULE_PARAMS[_key] = {"type": "number", "default": float(_cond[2]),
                             "label": f"{_rule['name']}·{_cond[0]}(四波段)阈值",
                             "min": -2.0, "max": 100.0, "step": 0.01}
RULE_PARAMS["min_conf"] = {"type": "number", "default": 0.35,
                           "label": "最低置信度（低于此值标未分类）",
                           "min": 0.0, "max": 1.0, "step": 0.05}


def default_rules() -> dict:
    """返回规则的深拷贝（避免调用方修改全局）"""
    import copy
    return copy.deepcopy(DEFAULT_RULES)


def clean_rules(raw: dict | None, overrides: dict | None = None) -> dict:
    """按 RULE_PARAMS 校验并合并阈值（非法值回落默认），返回规则列表副本。"""
    import copy
    rules = default_rules()
    val = {}
    for k, spec in RULE_PARAMS.items():
        v = (overrides or {}).get(k, None)
        if v is None and raw:
            v = _extract(raw, k)
        if v is None:
            val[k] = spec["default"]
            continue
        try:
            f = float(v)
            val[k] = max(spec["min"], min(spec["max"], f))
        except (TypeError, ValueError):
            val[k] = spec["default"]
    # 套用阈值到规则
    for i, rule in enumerate(rules):
        for j, cond in enumerate(rule["all"]):
            cond[2] = val[f"r{i}c{j}_th"]
        for j, cond in enumerate(rule.get("alt") or []):
            cond[2] = val[f"r{i}a{j}_th"]
    return {"rules": rules, "thresholds": val, "min_conf": val["min_conf"]}


def _extract(raw, key: str):
    """从前端原始 rules 结构中提取对应阈值（按规则序号/条件序号定位）"""
    m = re.match(r"r(\d+)([ca])(\d+)_th", key)
    if not m:
        return None
    i, kind, j = int(m.group(1)), m.group(2), int(m.group(3))
    try:
        rules = raw.get("rules", raw) if isinstance(raw, dict) else raw
        rule = rules[i]
        conds = rule["all"] if kind == "c" else rule.get("alt") or []
        return conds[j][2]
    except (IndexError, KeyError, TypeError):
        return None


def rules_payload() -> dict:
    """供 /api/eco/rules 返回"""
    return {"classes": ECO_CLASSES, "colors": ECO_COLORS,
            "rules": default_rules(), "params": RULE_PARAMS,
            "index_labels": INDEX_LABELS}
