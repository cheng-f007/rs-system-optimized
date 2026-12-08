"""指数元数据：所需波段、默认色阶、参数项、分级方案

前端的「算法参数面板」与后端的参数校验都以本表为唯一来源。
"""
import json

# ---------------- 色带唯一数据源 ----------------
# 连续色带（预览着色）与分级配色（分级图）统一在此定义，消除历史上
# registry.CLASS_COLORS 与 utils.RAMPS 双源不一致的问题（RSEI 的 eco
# 曾在 RAMPS 缺失、静默回退 veg）。离散色值沿用原 CLASS_COLORS，连续色值
# 沿用原 RAMP_*，保证既有预览与分级图外观不变。
RAMP_DEFS = {
    # NDVI 专用 6 段色带：严格对应物理区间 [-1,1]，配色取自用户参考图。
    # 主预览走 6 段纯色分级（class_preview），continuous 仅作连续观感备选。
    # 区间映射：-1~0 砖红 / 0~0.2 橙 / 0.2~0.4 黄 / 0.4~0.6 绿 / 0.6~0.8 青 / 0.8~1 深蓝
    "ndvi": {
        "label": "NDVI 六段（-1~1）",
        "continuous": [(194, 82, 60), (238, 161, 19), (255, 255, 0),
                       (0, 220, 0), (32, 154, 143), (11, 44, 123)],
        "discrete": [(194, 82, 60), (238, 161, 19), (255, 255, 0),
                     (0, 220, 0), (32, 154, 143), (11, 44, 123)],
    },
    "veg": {
        "label": "植被绿",
        "continuous": [(165, 0, 38), (215, 48, 39), (244, 109, 67), (253, 174, 97),
                       (254, 224, 139), (255, 255, 191), (217, 239, 139), (166, 217, 106),
                       (102, 189, 99), (26, 152, 80), (0, 104, 55)],
        "discrete": [(215, 48, 39), (244, 109, 67), (253, 174, 97), (166, 217, 106),
                     (26, 152, 80)],
    },
    "temp": {
        "label": "温度",
        "continuous": [(49, 54, 149), (69, 117, 180), (116, 173, 209), (171, 217, 233),
                       (224, 243, 248), (255, 255, 191), (253, 174, 97), (244, 109, 67),
                       (215, 48, 39), (165, 0, 38)],
        "discrete": [(49, 54, 149), (116, 173, 209), (255, 255, 191), (253, 141, 60),
                     (189, 0, 38)],
    },
    "dry": {
        "label": "干度/裸土",
        "continuous": [(255, 255, 204), (255, 237, 160), (254, 217, 118), (254, 178, 76),
                       (253, 141, 60), (240, 59, 32), (189, 0, 38), (128, 0, 38)],
        "discrete": [(33, 102, 172), (146, 197, 222), (255, 255, 191), (253, 141, 60),
                     (178, 24, 43)],
    },
    "eco": {
        "label": "生态绿",
        # 生态连续色带复用植被渐变（此前 RAMPS 无 eco 而静默回退 veg），现显式补齐
        "continuous": [(165, 0, 38), (215, 48, 39), (244, 109, 67), (253, 174, 97),
                       (254, 224, 139), (255, 255, 191), (217, 239, 139), (166, 217, 106),
                       (102, 189, 99), (26, 152, 80), (0, 104, 55)],
        "discrete": [(189, 0, 38), (253, 141, 60), (255, 255, 191), (102, 189, 99),
                     (0, 104, 55)],
    },
    "water": {
        "label": "水体蓝",
        "continuous": [(139, 69, 19), (196, 148, 92), (222, 184, 135), (245, 245, 245),
                       (198, 219, 239), (158, 202, 225), (107, 174, 214), (66, 146, 198),
                       (33, 113, 181), (8, 69, 148)],
        "discrete": [(139, 69, 19), (222, 184, 135), (245, 245, 245), (107, 174, 214),
                     (8, 69, 148)],
    },
    "diverge": {
        "label": "发散（红白蓝）",
        "continuous": [(178, 24, 43), (244, 165, 130), (255, 255, 255),
                       (146, 197, 222), (33, 102, 172)],
        "discrete": [(178, 24, 43), (244, 165, 130), (255, 255, 255),
                     (146, 197, 222), (33, 102, 172)],
    },
}

# 分级配色（低 -> 高），由 RAMP_DEFS 派生，保持向后兼容
CLASS_COLORS = {k: v["discrete"] for k, v in RAMP_DEFS.items()}


def ramp_payload() -> dict:
    """供 /api/ramps 返回：色带清单（键、名称、连续色值供前端图例渐变）"""
    return {k: {"label": v["label"], "continuous": v["continuous"]}
            for k, v in RAMP_DEFS.items()}

# 分级断点与标签
CLASS_SCHEMES = {
    # NDVI 6 段分级：严格 [-1,1]，与参考图色块一一对应。
    # classify 用 np.digitize(right=False) 左闭右开，第 i 类=[breaks[i-1],breaks[i])，
    # 首类 (-inf,0)，末类 [0.8,+inf)；NDVI 已 clip 到 [-1,1]，端点自然钳制。
    "NDVI": {"breaks": [0, 0.2, 0.4, 0.6, 0.8], "color": "ndvi",
             "labels": ["-1 - 0（非植被/水体）", "0 - 0.2（稀疏）",
                        "0.2 - 0.4（低覆盖）", "0.4 - 0.6（中覆盖）",
                        "0.6 - 0.8（高覆盖）", "0.8 - 1（茂密植被）"],
             "discrete_preview": True},
    "FVC": {"breaks": [0.2, 0.4, 0.6, 0.8], "color": "veg",
            "labels": ["低覆盖 <20%", "中低 20-40%", "中 40-60%",
                       "中高 60-80%", "高覆盖 >80%"]},
    "LST": {"breaks_k": [273.15, 283.15, 293.15, 303.15], "color": "temp",
            "labels": ["严寒 <0℃", "低温 0-10℃", "中温 10-20℃",
                       "高温 20-30℃", "酷热 >30℃"]},
    "TVDI": {"breaks": [0.2, 0.4, 0.6, 0.8], "color": "dry",
             "labels": ["湿润 <0.2", "正常 0.2-0.4", "轻旱 0.4-0.6",
                        "中旱 0.6-0.8", "重旱 >0.8"]},
    # UTFVI 分级阈值取 Guha et al. 2020 的通用 5 段（0/0.005/0.01/0.015/0.02）
    "UTFVI": {"breaks": [0.0, 0.005, 0.010, 0.015, 0.020], "color": "temp",
              "labels": ["优 <0", "良 0-0.005", "中 0.005-0.01",
                         "较差 0.01-0.015", "差 0.015-0.02", "极差 >0.02"]},
    "RSEI": {"breaks": [0.2, 0.4, 0.6, 0.8], "color": "eco",
             "labels": ["差 <0.2", "较差 0.2-0.4", "中 0.4-0.6",
                        "良 0.6-0.8", "优 >0.8"]},
}

# 全局预处理选项（不区分指数）
GLOBAL_PARAMS = {
    # ---- 预处理（辐射定标 / 大气校正）：界面在「指数处理 → 2. 预处理」独立区块，
    #      这里只负责默认值、取值校验与历史重跑，不在「算法参数」里重复渲染 ----
    "preprocess": {"type": "select", "default": "product", "hidden": True,
                   "label": "预处理流程",
                   "options": {"product": "沿用产品自带反射率（L2 已含定标+大气校正）",
                               "calib": "仅辐射定标（DN → 反射率）",
                               "atcorr": "辐射定标 + 大气校正（DOS）"},
                   "hint": "L2 产品本身已是地表反射率；atcorr 在 L2 上做残余大气校正，"
                           "在 L1 上从 TOA 反演地表反射率"},
    # 自动匹配开关：默认 0 以兼容历史任务回放；界面默认勾选并提交 1。
    "pp_auto": {"type": "select", "default": "0", "hidden": True,
                "label": "预处理自动匹配",
                "options": {"0": "手动选择（按界面设置）",
                            "1": "自动匹配（按 L1/L2 产品级别）"},
                "hint": "开启后逐景按产品级别自动选择预处理流程；关闭后使用人工设置。"},
    "pp_method": {"type": "select", "default": "6s", "hidden": True,
                  "label": "大气校正方法",
                  "options": {"6s": "6S 辐射传输（专业：气溶胶自反演）",
                              "rt": "简化辐射传输 RT（6S 思路，无需外部引擎）",
                              "dos": "暗像元法 DOS（逐波段 1% 分位）",
                              "dos_swir": "SWIR 参考 DOS（气溶胶按波长外推）"}},
    "pp_aod": {"type": "text", "default": "auto", "hidden": True,
               "label": "550 nm 气溶胶光学厚度",
               "hint": "auto=由影像暗像元自反演；也可填固定值（0–2，晴天 0.05–0.15、"
                       "轻霾 0.2–0.4、重污染 >0.6）"},
    "pp_wv": {"type": "number", "default": 0.0, "hidden": True,
              "label": "大气可降水（g/cm²，0=按大气模型）",
              "min": 0, "max": 8, "step": 0.1,
              "hint": "6S 用：0 表示按所选大气模型取默认值"},
    "pp_vis": {"type": "number", "default": 23.0, "hidden": True,
               "label": "能见度（km）", "min": 1, "max": 100, "step": 1,
               "hint": "仅简化 RT 用：晴天 30–40、城市/轻霾 15–25、重污染 <10"},
    "pp_atmo": {"type": "select", "default": "mls", "hidden": True,
                "label": "大气模型",
                "options": {"tropical": "Tropical 热带（纬度<30°）",
                            "mls": "Mid-Latitude Summer 中纬夏季",
                            "mlw": "Mid-Latitude Winter 中纬冬季",
                            "sas": "Sub-Arctic Summer 亚寒带夏季",
                            "saw": "Sub-Arctic Winter 亚寒带冬季"}},
    "pp_aerosol": {"type": "select", "default": "rural", "hidden": True,
                   "label": "气溶胶模型",
                   "options": {"rural": "Continental 大陆/乡村",
                               "urban": "Urban 城市/工业",
                               "maritime": "Maritime 海洋/海岸",
                               "desert": "Desert 沙漠/沙尘"}},
    "pp_elev": {"type": "number", "default": 0.0, "hidden": True,
                "label": "地面平均高程（km）", "min": 0, "max": 6, "step": 0.1,
                "hint": "高原必须填（如 1.2 表示 1200m），否则 Rayleigh 路径长度偏高"},
    "pp_pct": {"type": "number", "default": 1.0, "hidden": True,
               "label": "暗像元分位（%）", "min": 0.1, "max": 10.0, "step": 0.1,
               "hint": "取该分位的像元作为暗目标（路径辐射）。雾霾重可调大，"
                       "清爽影像保持 0.5–1%"},
    "pp_alpha": {"type": "number", "default": 1.3, "hidden": True,
                 "label": "气溶胶波长指数 α", "min": 0.5, "max": 2.0, "step": 0.1,
                 "hint": "仅 SWIR 参考 DOS 生效：路径辐射 ∝ λ^-α，1.0–1.5 较常见"},
    "mask": {"type": "select", "default": "cloud", "label": "云掩膜策略",
             "options": {"cloud": "剔除云/云阴影（推荐）",
                         "strict": "严格：再剔除雪与饱和像元",
                         "none": "不做云掩膜"}},
    "dilate": {"type": "number", "default": 1, "label": "掩膜膨胀像元",
               "min": 0, "max": 6, "step": 1,
               "hint": "去云后外扩若干像元，抑制云边缘残影"},
    "max_px": {"type": "select", "default": "0", "label": "最大计算像元数（防内存溢出）",
               "options": {"0": "不限制（原分辨率，推荐小范围 AOI）",
                           "60000000": "6000 万（单景全幅可用）",
                           "25000000": "2500 万（大影像推荐）",
                           "10000000": "1000 万（内存紧张时）"},
               "allow_custom_int": True,   # 允许接口传入任意正整数
               "hint": "超过阈值时按比例降采样后再计算，输出分辨率相应变粗（像元尺寸变大）"},
}

SPECS = {
    "NDVI": {
        "label": "NDVI 归一化植被指数", "group": "植被",
        "formula": "(NIR - RED) / (NIR + RED)",
        "desc": "最常用的植被长势指标，严格取值 -1~1，植被越茂盛越接近 1；"
                "配色按 6 段分级（砖红/橙/黄/绿/青/深蓝）。",
        "needs": ["red", "nir"], "thermal": False,
        "ramp": "ndvi", "range": [-1, 1], "classes": "NDVI", "params": {},
    },
    "FVC": {
        "label": "FVC 植被覆盖度", "group": "植被",
        "formula": "(NDVI - NDVI_soil) / (NDVI_veg - NDVI_soil)",
        "desc": "像元二分法估算植被覆盖度（0-1），端元自动按分位数取并做物理约束。",
        "needs": ["red", "nir"], "thermal": False,
        "ramp": "veg", "range": [0, 1], "classes": "FVC",
        "params": {
            "endmember": {"type": "select", "default": "auto", "label": "端元确定方式",
                          "options": {"auto": "自动（分位 + 物理约束，推荐）",
                                      "percentile": "纯分位（5% / 95%）",
                                      "fixed": "手动指定"}},
            "soil": {"type": "number", "default": 0.05, "label": "纯裸土 NDVI",
                     "min": -0.3, "max": 0.4, "step": 0.01},
            "veg": {"type": "number", "default": 0.85, "label": "纯植被 NDVI",
                    "min": 0.3, "max": 1.0, "step": 0.01},
        },
    },
    "SAVI": {
        "label": "SAVI 土壤调节植被指数", "group": "植被",
        "formula": "((NIR - RED) / (NIR + RED + L)) × (1 + L)",
        "desc": "引入土壤调节因子 L，适合矿区、荒漠等稀疏植被区。",
        "needs": ["red", "nir"], "thermal": False,
        "ramp": "veg", "range": [-0.2, 0.9],
        "params": {"l": {"type": "number", "default": 0.5, "label": "土壤调节因子 L",
                         "min": 0, "max": 1, "step": 0.1}},
    },
    "EVI": {
        "label": "EVI 增强型植被指数", "group": "植被",
        "formula": "2.5 × (NIR - RED) / (NIR + 6×RED - 7.5×BLUE + L)；"
                   "EVI2 = 2.5 × (NIR - RED) / (NIR + 2.4×RED + L)",
        "desc": "抑制大气与土壤影响，高覆盖区不易饱和；L 越大对土壤背景抑制越强。"
                "哨兵-2 建议用 EVI2（免蓝波段，避免 20m 蓝波段升采样与气溶胶误差）。",
        "needs": ["blue", "red", "nir"], "thermal": False,
        "ramp": "veg", "range": [-0.2, 0.9],
        "params": {"l": {"type": "number", "default": 1.0,
                         "label": "土壤调节因子 L",
                         "min": 0.2, "max": 2.0, "step": 0.1},
                   "formula": {"type": "select", "default": "evi",
                               "label": "计算式",
                               "options": {"evi": "EVI（三波段标准式）",
                                           "evi2": "EVI2（两波段，免蓝，哨兵-2 推荐）"}}},
    },
    "NDWI": {
        "label": "NDWI 水体指数", "group": "水体/裸土",
        "formula": "MNDWI = (GREEN - SWIR1) / (GREEN + SWIR1)（默认）；"
                   "NDWI = (GREEN - NIR) / (GREEN + NIR)（可选）",
        "desc": "识别水体、尾矿库与积水区。默认用 MNDWI（SWIR1 抑制建筑/裸地噪声，"
                "矿区推荐）；可在参数中切换为 McFeeters 原始 NDWI（G-NIR，注意建筑区易误判为水）。",
        "needs": ["green", "nir"], "thermal": False,
        "ramp": "water", "range": [-0.8, 0.8],
        "params": {"formula": {"type": "select", "default": "mndwi",
                               "label": "计算式",
                               "options": {"mndwi": "MNDWI（GREEN-SWIR1，默认，矿区推荐）",
                                           "ndwi": "NDWI（GREEN-NIR，McFeeters 1996 原始式）"}},
                   "water_th": {"type": "number", "default": 0.0,
                                "label": "水体判定阈值",
                                "min": -0.5, "max": 0.8, "step": 0.05,
                                "hint": "指数大于该值判为水体。浑浊煤泥水/尾矿库"
                                        "建议 0.1~0.2 更严，减少湿裸地误判"}},
    },
    "BSI": {
        "label": "BSI 裸土指数", "group": "水体/裸土",
        "formula": "((SWIR1 + RED) - (NIR + BLUE)) / ((SWIR1 + RED) + (NIR + BLUE))",
        "desc": "反映裸土、排土场、采坑与建设用地暴露程度，与植被呈负相关。",
        "needs": ["blue", "red", "nir", "swir1"], "thermal": False,
        "ramp": "dry", "range": [-0.6, 0.8], "params": {},
    },
    "LST": {
        "label": "LST 地表温度", "group": "热环境",
        "formula": "L2: ST_B10 × 0.00341802 + 149.0（K，地表温度）；"
                   "L1: K2/ln(K1/L+1)（K，热红外亮温，未做发射率校正）",
        "desc": "Landsat C2 L2 为地表温度产品；L1 由热红外波段反演亮温（非地表温度）。"
                "可输出摄氏度与距平（相对区域均值）。",
        "needs": ["st"], "thermal": True,
        "ramp": "temp", "range": None, "classes": "LST",
        "params": {
            "unit": {"type": "select", "default": "C", "label": "温度单位",
                     "options": {"C": "摄氏度 ℃（推荐）", "K": "开尔文 K"}},
            "anomaly": {"type": "checkbox", "default": False,
                        "label": "输出温度距平（LST - 区域均值，突出热异常）"},
            "class_mode": {"type": "select", "default": "auto", "label": "分级断点",
                           "options": {"auto": "按本景分位自适应（P2/25/50/75/98，推荐）",
                                       "fixed": "全国通用固定 0/10/20/30℃"}},
        },
    },
    "TVDI": {
        "label": "TVDI 温度植被干旱指数", "group": "热环境",
        "formula": "(LST - LST_min) / (LST_max - LST_min)",
        "desc": "构建 NDVI-LST 特征空间，干湿边分别线性拟合，值越大越干旱。",
        "needs": ["red", "nir", "st"], "thermal": True,
        "ramp": "dry", "range": [0, 1], "classes": "TVDI",
        "params": {
            "bins": {"type": "number", "default": 20, "label": "NDVI 分组数",
                     "min": 8, "max": 40, "step": 2},
            "fit": {"type": "select", "default": "robust", "label": "边线拟合方式",
                    "options": {"robust": "稳健拟合（剔除离群后再拟合，推荐）",
                                "simple": "普通最小二乘"}},
            "dry_pct": {"type": "number", "default": 95, "label": "干边分位（%）",
                        "min": 85, "max": 99, "step": 1},
            "wet_pct": {"type": "number", "default": 5, "label": "湿边分位（%）",
                        "min": 1, "max": 15, "step": 1},
            "edge_mode": {"type": "select", "default": "per_scene",
                          "label": "干湿边模式",
                          "options": {"per_scene": "逐景拟合（默认，单景出图）",
                                      "fixed": "锁定基准景边线（跨期可比）"},
                          "hint": "逐景拟合时干湿边随各景 NDVI/LST 分布漂移，"
                                  "同一地块跨期差值混入拟合漂移；做多年对比请选固定边线。"},
            "edge_fixed": {"type": "json", "default": None,
                           "label": "固定干湿边",
                           "placeholder": '{"dry":[截距,斜率],"wet":[截距,斜率],"ndvi":[lo,hi]}',
                           "hint": "从基准景 stats.json 的 dry_edge_coeff / "
                                   "wet_edge_coeff / ndvi_range 三项复制填入。"},
        },
    },
    "RSEI": {
        "label": "RSEI 遥感生态指数", "group": "综合生态",
        "formula": "PCA1(绿度, 湿度, 干度, 热度)",
        "desc": "绿度/湿度/干度/热度四分量主成分合成，0-1，越大生态越好。",
        "needs": ["blue", "green", "red", "nir", "swir1", "swir2"], "thermal": True,
        "ramp": "eco", "range": [0, 1], "classes": "RSEI",
        "params": {
            "weight_method": {"type": "select", "default": "pca",
                              "label": "分量赋权法",
                              "options": {"pca": "PCA 第一主成分（徐涵秋 2013，推荐）",
                                          "entropy": "熵权法（按像元间离散度定权）",
                                          "critic": "CRITIC（离散度 × 指标冲突性）",
                                          "equal": "等权（各分量 1/4）"},
                              "hint": "PCA 取方差最大方向；其余三法先按「干/热取反」"
                                      "效益化再加权求和。不同赋权法的 RSEI 不具可比性。"},
            "norm_mode": {"type": "select", "default": "per_scene",
                          "label": "归一化模式",
                          "options": {"per_scene": "逐景拉伸（默认，单景出图）",
                                      "fixed": "锁定基准区间（跨期可比）"},
                          "hint": "逐景拉伸会把每景都拉满 0–1，退化年与健康年均值都趋近 0.5，"
                                  "年际差异被抹平。多年对比请选固定区间并填入下方两项。"},
            "norm_comp_range": {"type": "json", "default": None,
                                "label": "固定分量区间",
                                "placeholder": '[[lo,hi],[lo,hi],[lo,hi],[lo,hi]]',
                                "hint": "顺序为 绿度/湿度/干度/热度（无热红外时 3 组），"
                                        "取自基准景 stats.json 的 component_norm_range。"},
            "norm_score_range": {"type": "json", "default": None,
                                 "label": "固定得分区间",
                                 "placeholder": "[lo,hi]",
                                 "hint": "取自基准景 stats.json 的 score_norm_range；"
                                         "缺省时得分仍按本景拉伸，只锁分量。"},
            "standardize": {"type": "select", "default": "corr",
                            "label": "PCA 标准化",
                            "options": {"corr": "相关系数矩阵（推荐）",
                                        "cov": "协方差矩阵"}},
            "water_mask": {"type": "checkbox", "default": False,
                           "label": "剔除水体（MNDWI 超过阈值，避免水面拉低生态值）"},
            "water_th": {"type": "number", "default": 0.1,
                         "label": "水体剔除阈值（MNDWI）",
                         "min": -0.2, "max": 0.6, "step": 0.05,
                         "hint": "浑浊尾矿库/煤泥水 MNDWI 常在 0~0.2，可调低到 0.05 减少漏剔"},
            "allow_no_heat": {"type": "checkbox", "default": True,
                              "label": "无热红外时按 3 分量计算（哨兵-2 可用）"},
        },
    },
    "NDBI": {
        "label": "NDBI 归一化建筑指数", "group": "城市与热环境",
        "formula": "(SWIR1 - NIR) / (SWIR1 + NIR)",
        "desc": "突出不透水面与建成区，矿区可用来跟踪硬化面积（道路、厂房、排土场平台）。",
        "needs": ["nir", "swir1"], "thermal": False,
        "ramp": "diverge", "range": [-1, 1],
    },
    "IBI": {
        "label": "IBI 建筑用地指数", "group": "城市与热环境",
        "formula": "[2·SWIR1/(SWIR1+NIR)] / [NIR/(NIR+RED) + GREEN/(GREEN+SWIR1)]",
        "desc": "Xu 2008 比值式，比 NDBI 更抗裸土干扰；值越大建筑用地越集中（截断于 2.0）。",
        "needs": ["green", "red", "nir", "swir1"], "thermal": False,
        "ramp": "dry", "range": [0, 2],
    },
    "UTFVI": {
        "label": "UTFVI 城市热岛强度", "group": "城市与热环境",
        "formula": "(LST - LST_mean) / LST",
        "desc": "按本景均温归一的归一化热岛强度，用于复垦区热环境改善评价。"
                "因按本景均温定标，跨景数值不可直接比较。",
        "needs": ["st"], "thermal": True,
        "ramp": "temp", "range": [-0.1, 0.2], "classes": "UTFVI",
    },
}

ORDER = ["NDVI", "FVC", "SAVI", "EVI", "NDWI", "BSI",
         "LST", "TVDI", "RSEI", "NDBI", "IBI", "UTFVI"]


def default_params(index: str) -> dict:
    spec = SPECS.get(index, {})
    return {k: v.get("default") for k, v in (spec.get("params") or {}).items()}


def clean_params(index: str, params: dict | None) -> dict:
    """按注册表校验并合并用户参数（非法值回落到默认）"""
    out = default_params(index)
    spec = SPECS.get(index, {}).get("params") or {}
    for k, v in (params or {}).items():
        if k not in spec or v is None:
            continue
        kind = spec[k]["type"]
        try:
            if kind == "number":
                f = float(v)
                if "min" in spec[k]:
                    f = max(f, float(spec[k]["min"]))
                if "max" in spec[k]:
                    f = min(f, float(spec[k]["max"]))
                out[k] = int(f) if isinstance(spec[k]["default"], int) else f
            elif kind == "checkbox":
                out[k] = bool(v) if not isinstance(v, str) else v.lower() in (
                    "1", "true", "yes", "on")
            elif kind == "select":
                out[k] = v if v in spec[k]["options"] else spec[k]["default"]
            elif kind == "json":
                # 结构化参数（固定区间、固定干湿边等）：接受已解析对象或 JSON 字符串。
                # 深层形状由各指数自行校验并给出可操作报错，这里只保证是 list/dict，
                # 避免把半截字符串塞进计算导致难以定位的 TypeError。
                val = v
                if isinstance(v, str):
                    if not v.strip():
                        continue
                    val = json.loads(v)
                if isinstance(val, (list, dict)):
                    out[k] = val
        except (TypeError, ValueError):
            continue
    return out


def clean_global(opts: dict | None) -> dict:
    out = {k: v.get("default") for k, v in GLOBAL_PARAMS.items()}
    for k, v in (opts or {}).items():
        if k not in GLOBAL_PARAMS or v is None:
            continue
        spec = GLOBAL_PARAMS[k]
        try:
            if spec["type"] == "select":
                sv = str(v)
                if sv in spec["options"]:
                    out[k] = sv
                elif spec.get("allow_custom_int") and sv.isdigit():
                    out[k] = sv
            elif spec["type"] == "number":
                f = float(v)
                f = max(min(f, float(spec["max"])), float(spec["min"]))
                out[k] = int(f) if isinstance(spec.get("default"), int) else f
            elif spec["type"] == "text":
                sv = str(v).strip()
                if sv.lower() in ("auto", "none", ""):
                    out[k] = "auto"
                else:
                    try:
                        out[k] = str(round(max(min(float(sv), 2.0), 0.0), 3))
                    except ValueError:
                        out[k] = "auto"
        except (TypeError, ValueError):
            continue
    return out


def specs_payload() -> dict:
    """供 /api/indices 返回（去掉内部字段）"""
    return {"order": ORDER, "specs": SPECS, "global": GLOBAL_PARAMS,
            "class_colors": CLASS_COLORS, "class_schemes": CLASS_SCHEMES,
            "ramps": ramp_payload()}
