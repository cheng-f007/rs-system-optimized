/* ============================================================
 * param-docs.js — 参数说明预览文案（纯数据，无逻辑、无依赖）
 * ------------------------------------------------------------
 * 与 app.js 的 PARAM_DOCS 全局常量配合：点击参数旁「?」弹出说明。
 * 文案数据来源：backend/indices/registry.py（指数/全局参数）、
 *   backend/eco/rules.py（22 项规则 note/比较符）、README.md 功能章节。
 * key 规则：
 *   static.<控件id>        静态 HTML 参数
 *   global.<data-key>      预处理/全局参数（registry.GLOBAL_PARAMS）
 *   idx.<指数>.<data-key>  指数专属参数（registry.SPECS[].params）
 *   eco.<data-rule-key>    生态 22 项规则阈值（eco.RULE_PARAMS）
 * 字段：name / meaning / range / default / effect / tip
 * 说明：名称/取值/默认运行时优先取后端元数据，此处为兜底与补充语义。
 * ============================================================ */
const PARAM_DOCS = {
  /* ---------- 静态：检索下载 ---------- */
  "static.product-level": {
    name: "产品级别",
    meaning: "哨兵-2 数据产品级别。L2A 是地表反射率（已做定标与大气校正）；L1C 是大气顶层 TOA 反射率。",
    range: "L2A（默认）/ L1C",
    default: "L2A",
    effect: "L1C 需系统自行做辐射定标与大气校正才能反演地表参数；L2A 可直接使用。两者反射率不可直接混用于跨期差值。",
    tip: "日常指数计算选 L2A；需要自定义大气校正流程时选 L1C。"
  },
  "static.max-cloud": {
    name: "最大云量 %",
    meaning: "官方元数据记录的云量上限，超过该值的影像不返回。",
    range: "0–100（步长 5）",
    default: "20",
    effect: "阈值越小，返回结果越少但可用影像质量越高。",
    tip: "矿区雨季建议 10–20；晴天可放宽到 30 以提高检索命中。"
  },
  "static.min-coverage": {
    name: "最低重叠度 %",
    meaning: "影像景 footprint 与检索边界（AOI）的最小重叠比例，低于阈值的影像不返回。",
    range: "0–100（默认 100）",
    default: "100",
    effect: "默认 100% 要求影像完整覆盖 AOI；调低可纳入边缘景。优先按景 footprint 多边形精确计算，无多边形时按矩形近似。",
    tip: "AOI 较大或位于景边缘时，可调低到 90–95 以避免漏检。"
  },
  "static.dl-format": {
    name: "下载格式",
    meaning: "哨兵/Landsat 影像落盘与预处理方式。",
    range: "哨兵：所需波段 JP2 / 转 GeoTIFF / 官方整包 ZIP；Landsat：精简波段 / 完整产品包",
    default: "随数据源",
    effect: "仅所需波段体积最小；转 GeoTIFF 便于 GIS 直接打开；整包 ZIP 保留全部元数据与质量文件。",
    tip: "只做指数处理选「所需波段」即可；需要归档或二次分析选整包。"
  },

  /* ---------- 静态：空间匹配 ---------- */
  "static.match-basis": {
    name: "覆盖度基准",
    meaning: "计算覆盖度百分比时分母取谁。要素基准=要素被边界覆盖的比例；边界基准=边界被要素覆盖的比例。",
    range: "feature（要素基准）/ boundary（边界基准）",
    default: "feature",
    effect: "两种基准结果不同：小要素落在大边界内时要素基准接近 100%，但边界基准可能很低。",
    tip: "想知道「哪些地块在矿界内」选要素基准；想知道「矿界被哪些地块覆盖」选边界基准。"
  },
  "static.match-min-coverage": {
    name: "最低覆盖度 %",
    meaning: "空间匹配时要素需达到的覆盖度阈值，达标者才列为匹配。",
    range: "0–100（步长 1）",
    default: "80",
    effect: "阈值越高匹配越严格，结果越少。面积按 LAEA 等积投影（米制）计算，避免经纬度畸变。",
    tip: "边界绘制较粗略时用 70–80；边界精确时用 90 以上。"
  },

  /* ---------- 静态：时序分析 ---------- */
  "static.series-norm": {
    name: "相对辐射归一化",
    meaning: "差值/时序计算前，把目标期反射率线性拉齐到参考期基准（目标≈gain×参考+bias），抵消残留大气、太阳高度角与传感器响应差异造成的假变化。",
    range: "开 / 关",
    default: "关",
    effect: "可减少跨期假变化，但会引入归一化误差；LST 为物理温度自动跳过。",
    tip: "跨期大气差异明显时开启；同批次、同季相数据可关闭。"
  },
  "static.diff-norm": {
    name: "差值辐射归一化方法",
    meaning: "归一化估计方法。pif=伪不变特征法，迭代剔除变化像元后用稳定地物做最小二乘；hist=直方图匹配，三点定线。",
    range: "none / pif（推荐）/ hist（快速）",
    default: "none",
    effect: "pif 更稳健但计算慢；hist 快但对云残留敏感。LST 自动跳过归一化。",
    tip: "正式分析选 pif；快速预览选 hist。"
  },

  /* ---------- 静态：InSAR ---------- */
  "static.insar-alpha": {
    name: "Goldstein 滤波 α",
    meaning: "Goldstein & Werner 自适应相位滤波强度参数，取值 0–1。",
    range: "0–1（默认 0.5–0.7 常用）",
    default: "由系统默认",
    effect: "α 越大滤波越强、噪声越少，但相位细节与分辨率损失越多；α=0 表示不滤波。",
    tip: "相干性低（矿区植被/失相干区）可增大到 0.7–0.9；高相干区用小值保留细节。"
  },
  "static.insar-cohmin": {
    name: "形变统计相干下限",
    meaning: "统计形变时只纳入相干性高于该阈值的像元，低相干像元视为不可靠而排除。",
    range: "0–1",
    default: "由系统默认",
    effect: "阈值越高统计越可靠但有效像元越少。",
    tip: "地下开采沉降区相干通常较好，可用 0.3–0.4；植被覆盖区需降低或谨慎判读。"
  },
  "static.insar-detrend": {
    name: "去轨道趋势（一次平面）",
    meaning: "从解缠相位中拟合并去除一次平面，消除轨道残差/长波误差。",
    range: "开 / 关",
    default: "关",
    effect: "去除大范围系统性倾斜，但若真实形变本身是大范围趋势会被一并削弱。",
    tip: "形变局限在局部（如矿区沉降漏斗）时开启可突出局部信号；区域整体沉降慎用。"
  },

  /* ---------- 静态：矿山专题 ---------- */
  "static.mt-water-formula": {
    name: "水体判据",
    meaning: "尾矿库/积水提取所用的水体指数。MNDWI（GREEN-SWIR1）比 NDWI（GREEN-NIR）对建成区水体更稳健。",
    range: "mndwi / ndwi",
    default: "mndwi",
    effect: "MNDWI 更能抑制建筑与裸土干扰；NDWI 为经典原始式。",
    tip: "矿区含大量裸土/建筑，推荐 MNDWI。"
  },
  "static.mt-water-th": {
    name: "水体阈值",
    meaning: "水体指数大于该值判为水体像元。",
    range: "约 -0.5–0.8",
    default: "由系统默认",
    effect: "阈值越低判为水体越多，可能把湿裸地误判为水；越高越保守。",
    tip: "浑浊煤泥水/尾矿库可适当提高阈值减少误判。"
  },
  "static.mt-dump-th": {
    name: "BSI 差值阈值",
    meaning: "排土场变化检测中，BSI（裸土指数）差值超过该阈值才判为显著变化。",
    range: "按 BSI 量纲",
    default: "由系统默认",
    effect: "阈值越大越保守，只捕捉强裸土变化。",
    tip: "结合「NDVI 交叉验证」勾选可减少植被季节变化造成的假阳性。"
  },

  /* ---------- 静态：生态共用/各期 ---------- */
  "static.ec-growth-idx": {
    name: "距平指数",
    meaning: "植被长势动态分析所用的指数（NDVI/EVI），计算全域均值与区域基线距平。",
    range: "NDVI / EVI",
    default: "NDVI",
    effect: "距平反映相对气候波动，无气象数据，不能作为退化归因。",
    tip: "高覆盖区 EVI 不易饱和，可优先选 EVI。"
  },
  "static.ec-trans-conn": {
    name: "连通邻域",
    meaning: "景观格局分析中定义连通/邻接的邻域规则：4-邻域（上下左右）或 8-邻域（含对角）。",
    range: "4 / 8",
    default: "由系统默认",
    effect: "8-邻域会把对角相接也视为连通，斑块更聚合、边界更短。",
    tip: "与历史/文献对比时保持邻域口径一致。"
  },
  "static.ec-ml-source": {
    name: "样本来源（伪标签通道）",
    meaning: "零标注训练的标签来源。tree=用决策树高置信像元作伪标签；local=本地标签 GeoTIFF（需同网格）。",
    range: "tree / local",
    default: "tree",
    effect: "tree 无需人工标注但与决策树误差相关（自蒸馏）；local 用独立标签但需自行准备。",
    tip: "无实地标注用 tree；有可靠标签 GeoTIFF 用 local 以获得独立验证。"
  },
  "static.ec-ml-rounds": {
    name: "boosting 轮数",
    meaning: "LightGBM 训练的最大迭代轮数。",
    range: "正整数",
    default: "由系统默认",
    effect: "轮数越多拟合越充分，但过多可能过拟合且训练更慢。",
    tip: "默认通常足够；样本少时不宜过大。"
  },
  "static.ec-ml-minconf": {
    name: "引导置信度",
    meaning: "tree 通道生成伪标签时，只保留决策树置信度高于该值的像元作为训练样本。",
    range: "0–1",
    default: "由系统默认",
    effect: "越高样本越纯净但数量越少；越低样本多但噪声大。",
    tip: "默认 0.8 左右；类别样本不足时可适度降低。"
  },

  /* ---------- 静态：自动任务 ---------- */
  "static.sch-days": {
    name: "回看天数",
    meaning: "每次定时任务执行时，向前检索多少天内的新影像。",
    range: "正整数（天）",
    default: "由系统默认",
    effect: "回看越长越不易漏检，但检索与去重耗时增加。",
    tip: "每天执行的任务回看 3–7 天即可。"
  },
  "static.sch-cloud": {
    name: "最大云量 %",
    meaning: "自动检索时允许的官方云量上限。",
    range: "0–100",
    default: "由系统默认",
    effect: "越小自动下载影像质量越高，但可能长时间无符合条件的新影像。",
    tip: "雨季可放宽，避免任务空跑。"
  },
  "static.sch-limit": {
    name: "每次最多景数",
    meaning: "单次任务执行自动下载/处理的最大影像数量。",
    range: "正整数",
    default: "由系统默认",
    effect: "限制单次任务负载，避免一次命中过多影像拖垮队列。",
    tip: "结合执行间隔设置，避免积压。"
  },
  "static.sch-interval": {
    name: "执行间隔",
    meaning: "定时任务的触发周期。",
    range: "每天 / 每 3 天 / 每周",
    default: "由系统默认",
    effect: "间隔越短检索越及时，但请求与计算更频繁。",
    tip: "重新启用已停用任务会在 30 秒内立即执行一次。"
  },

  /* ---------- 全局参数（registry.GLOBAL_PARAMS） ---------- */
  "global.pp_auto": {
    name: "预处理自动匹配",
    meaning: "上传后按产品级别自动选择预处理流程：L1 用辐射定标+大气校正，L2 沿用产品地表反射率。",
    range: "0=手动 / 1=自动",
    default: "0（界面默认勾选并提交 1）",
    effect: "开启后逐景匹配，批次中可混合 L1/L2；关闭后完全按界面选择的流程与方法执行。",
    tip: "自动结果会写入预处理报告；取消勾选即可人工覆盖。"
  },
  "global.preprocess": {
    name: "预处理流程",
    meaning: "辐射定标与大气校正的处理级别。product=沿用产品自带反射率；calib=仅辐射定标；atcorr=辐射定标+大气校正。",
    range: "product / calib / atcorr",
    default: "product",
    effect: "L2 产品本身已是地表反射率；在 L2 上做 atcorr 属残余校正，在 L1 上则是从 TOA 反演地表反射率。",
    tip: "L2A 数据选 product；L1C 数据需要地表反射率时选 atcorr。"
  },
  "global.pp_method": {
    name: "大气校正方法",
    meaning: "大气校正算法。6S=辐射传输（气溶胶自反演）；rt=简化辐射传输；dos/dos_swir=暗像元法。",
    range: "6s / rt / dos / dos_swir",
    default: "6s",
    effect: "6S 最专业需外部引擎；RT 为 6S 思路的简化实现（仅对 TOA 成立）；DOS 基于暗像元统计，最轻量。",
    tip: "无 6S 引擎时用 rt；快速批处理用 dos。"
  },
  "global.pp_aod": {
    name: "550 nm 气溶胶光学厚度",
    meaning: "大气校正用的 AOD550 参数。auto=由影像暗像元自反演；也可填固定值。",
    range: "auto 或 0–2",
    default: "auto",
    effect: "气溶胶估计直接影响反射率反演精度。晴天 0.05–0.15、轻霾 0.2–0.4、重污染 >0.6。",
    tip: "有 AERONET 实测值时填实测；否则用 auto。"
  },
  "global.pp_wv": {
    name: "大气可降水（g/cm²）",
    meaning: "大气柱水汽总量，0 表示按所选大气模型默认值。",
    range: "0–8（0=按模型）",
    default: "0",
    effect: "水汽影响特定波段吸收，6S/RT 校正时会用到。",
    tip: "干旱矿区水汽低，可保留 0；湿润区有探空数据可填实测。"
  },
  "global.pp_vis": {
    name: "能见度（km）",
    meaning: "水平能见度，简化辐射传输 RT 方法用它推算气溶胶。",
    range: "1–100",
    default: "23",
    effect: "仅 RT 方法使用；能见度越低表示气溶胶越重。",
    tip: "仅在 pp_method=rt 时有效；霾天调低。"
  },
  "global.pp_atmo": {
    name: "大气模型",
    meaning: "辐射传输计算采用的标准大气模式。",
    range: "标准大气类型（如中纬度夏季/冬季、热带、亚北极等）",
    default: "中纬度夏季",
    effect: "决定温度/压强/水汽垂直廓线，影响校正系数。",
    tip: "按影像成像季节与纬度选择。"
  },
  "global.pp_aerosol": {
    name: "气溶胶模型",
    meaning: "气溶胶类型模式（如大陆型、海洋型、城市型等）。",
    range: "气溶胶类型选项",
    default: "大陆型",
    effect: "不同模型散射/吸收特性不同，影响反射率反演。",
    tip: "矿区工业粉尘可选大陆/城市型。"
  },
  "global.pp_elev": {
    name: "地面平均高程（km）",
    meaning: "研究区地面平均海拔，单位 km。",
    range: "0–6",
    default: "0",
    effect: "高原地区大气薄，不填会导致校正偏差。",
    tip: "西部高原矿区务必按实际海拔填写（如 1.2 表示 1200 m）。"
  },
  "global.pp_pct": {
    name: "暗像元分位（%）",
    meaning: "暗像元法（DOS）取每个波段反射率累积分布的该分位作为暗像元参考。",
    range: "0.1–10",
    default: "1",
    effect: "分位越大暗像元越亮，校正后整体反射率越高；雾霾重时需调大。",
    tip: "影像无纯净暗目标时可适当调大到 2–5。"
  },
  "global.pp_alpha": {
    name: "气溶胶波长指数 α",
    meaning: "描述气溶胶随波长变化的指数，仅 dos_swir 方法按波长外推气溶胶时使用。",
    range: "0.5–2",
    default: "1.3",
    effect: "α 越大细粒子（如烟尘）占比越高。",
    tip: "仅在 pp_method=dos_swir 时有效。"
  },
  "global.mask": {
    name: "云掩膜策略",
    meaning: "计算指数时剔除哪些无效像元。cloud=剔除云/云阴影；strict=再剔除雪与饱和像元；none=不做掩膜。",
    range: "cloud / strict / none",
    default: "cloud",
    effect: "掩膜越严格有效像元越少；关闭后结果卡会标注剩余空值来源。",
    tip: "有积雪/饱和像元时选 strict；需要保留全部像元分析时选 none。"
  },
  "global.dilate": {
    name: "掩膜膨胀像元",
    meaning: "云掩膜后向外扩展若干像元，抑制云边缘残影。",
    range: "0–6",
    default: "1",
    effect: "外扩越大越能去除云边残影，但会损失更多有效像元。",
    tip: "云边残影明显时调到 2–3。"
  },
  "global.max_px": {
    name: "最大计算像元数（防内存溢出）",
    meaning: "单景像元数超过该上限时自动降采样后再计算，防止内存溢出。",
    range: "0（不限）/ 6000 万 / 2500 万 / 1000 万（可自定义）",
    default: "0",
    effect: "降采样后输出分辨率变粗（像元尺寸变大），结果标注「降采样」。",
    tip: "全幅大影像选 2500 万；小范围 AOI 可不限制。"
  },

  /* ---------- 指数专属参数（registry.SPECS[].params） ---------- */
  "idx.FVC.endmember": {
    name: "端元确定方式（FVC）",
    meaning: "像元二分法确定纯植被与纯裸土 NDVI 端元的方式。",
    range: "auto / percentile / fixed",
    default: "auto",
    effect: "auto=分位+物理约束（推荐）；percentile=纯 5%/95% 分位；fixed=手动指定 soil/veg。",
    tip: "无先验知识用 auto；有实测端元用 fixed。"
  },
  "idx.FVC.soil": {
    name: "纯裸土 NDVI（FVC）",
    meaning: "像元二分法中纯裸土像元的 NDVI 值。",
    range: "-0.3–0.4（步长 0.01）",
    default: "0.05",
    effect: "该值越高，反演的植被覆盖度整体越低。",
    tip: "仅在 endmember=fixed 时生效；结合研究区裸土样本设定。"
  },
  "idx.FVC.veg": {
    name: "纯植被 NDVI（FVC）",
    meaning: "像元二分法中纯植被像元的 NDVI 值。",
    range: "0.3–1.0（步长 0.01）",
    default: "0.85",
    effect: "该值越低，反演的覆盖度整体越高。",
    tip: "仅在 endmember=fixed 时生效；高覆盖植被可取 0.85–0.95。"
  },
  "idx.SAVI.l": {
    name: "土壤调节因子 L（SAVI）",
    meaning: "SAVI 中抑制土壤背景影响的调节因子。",
    range: "0–1（步长 0.1）",
    default: "0.5",
    effect: "L=0 退化为 NDVI；植被覆盖度高时取小值，稀疏植被/裸土区取大值。",
    tip: "矿区稀疏植被推荐 0.5–1。"
  },
  "idx.EVI.l": {
    name: "土壤调节因子 L（EVI）",
    meaning: "EVI 中抑制土壤与气溶胶影响的调节因子。",
    range: "0.2–2.0（步长 0.1）",
    default: "1.0",
    effect: "影响 EVI 对土壤背景的敏感度。",
    tip: "保持默认 1.0 通常即可。"
  },
  "idx.EVI.formula": {
    name: "计算式（EVI）",
    meaning: "EVI 的波段组合形式。",
    range: "evi（三波段标准式）/ evi2（两波段免蓝）",
    default: "evi",
    effect: "EVI2 不需要蓝波段，适合哨兵-2且避免蓝波段气溶胶噪声。",
    tip: "哨兵-2 推荐 evi2；有可靠蓝波段可用标准 evi。"
  },
  "idx.NDWI.formula": {
    name: "计算式（NDWI）",
    meaning: "水体指数的波段组合。MNDWI 用 GREEN-SWIR1；NDWI 用 GREEN-NIR。",
    range: "mndwi / ndwi",
    default: "mndwi",
    effect: "MNDWI 对建成区/裸土水体更稳健，是矿区默认选择。",
    tip: "尾矿库、煤泥水提取推荐 mndwi。"
  },
  "idx.NDWI.water_th": {
    name: "水体判定阈值（NDWI）",
    meaning: "指数大于该值判为水体。",
    range: "-0.5–0.8（步长 0.05）",
    default: "0",
    effect: "阈值越低判为水体越多，可能把湿裸地误判为水。",
    tip: "浑浊煤泥水/尾矿库建议 0.1–0.2 更严格，减少湿裸地误判。"
  },
  "idx.LST.unit": {
    name: "温度单位（LST）",
    meaning: "地表温度输出单位。",
    range: "C（摄氏度）/ K（开尔文）",
    default: "C",
    effect: "仅显示单位不同，不改变物理量；跨期差值需注意单位一致。",
    tip: "判读热异常用摄氏度更直观。"
  },
  "idx.LST.anomaly": {
    name: "输出温度距平（LST）",
    meaning: "输出 LST 减去区域均值的距平图，突出相对热异常。",
    range: "开 / 关",
    default: "关",
    effect: "距平消除区域整体温度水平差异，更易定位局部热异常。",
    tip: "排查矿区隐燃/热异常区时开启。"
  },
  "idx.LST.class_mode": {
    name: "分级断点（LST）",
    meaning: "温度分级图的断点来源。",
    range: "auto（本景分位）/ fixed（全国通用 0/10/20/30℃）",
    default: "auto",
    effect: "auto 自适应本景温度分布；fixed 便于跨景/跨区统一比较。",
    tip: "跨期对比选 fixed；单景判读选 auto。"
  },
  "idx.TVDI.bins": {
    name: "NDVI 分组数（TVDI）",
    meaning: "拟合干湿边时把 NDVI 划分为多少组。",
    range: "8–40（步长 2）",
    default: "20",
    effect: "分组越多拟合越细但每组样本越少，噪声增大。",
    tip: "样本充足时用 20 左右。"
  },
  "idx.TVDI.fit": {
    name: "边线拟合方式（TVDI）",
    meaning: "干边/湿边的拟合方法。",
    range: "robust（稳健剔除离群）/ simple（普通最小二乘）",
    default: "robust",
    effect: "robust 剔除离群后再拟合，更抗异常值。",
    tip: "有云残留/异常像元时选 robust。"
  },
  "idx.TVDI.dry_pct": {
    name: "干边分位（%）TVDI",
    meaning: "每个 NDVI 分组内取该高分位温度点拟合干边。",
    range: "85–99（步长 1）",
    default: "95",
    effect: "分位越高干边越靠上，TVDI 整体偏低。",
    tip: "保持默认 95；样本异常多可适当调低。"
  },
  "idx.TVDI.wet_pct": {
    name: "湿边分位（%）TVDI",
    meaning: "每个 NDVI 分组内取该低分位温度点拟合湿边。",
    range: "1–15（步长 1）",
    default: "5",
    effect: "分位越低湿边越靠下，TVDI 整体偏高。",
    tip: "保持默认 5。"
  },
  "idx.TVDI.edge_mode": {
    name: "干湿边模式（TVDI）",
    meaning: "干边/湿边是每景各自拟合，还是沿用基准景已拟合的边线。",
    range: "per_scene（逐景拟合）/ fixed（锁定基准景边线）",
    default: "per_scene",
    effect: "逐景拟合时边线随该景 NDVI/LST 分布漂移，同一地块跨期 TVDI 差值里混入拟合漂移；fixed 让差值只反映地表变化。",
    tip: "只出一期图用 per_scene；做多年对比必须用 fixed。"
  },
  "idx.TVDI.edge_fixed": {
    name: "固定干湿边（TVDI）",
    meaning: "fixed 模式下直接使用的边线系数与 NDVI 有效范围。",
    range: '{"dry":[截距,斜率],"wet":[截距,斜率],"ndvi":[lo,hi]}',
    default: "（空，逐景拟合）",
    effect: "给定时跳过拟合，TVDI 只随 LST/NDVI 变化，跨期可比。",
    tip: "从基准景 stats.json 的 dry_edge_coeff / wet_edge_coeff / ndvi_range 复制；留空即逐景拟合。"
  },
  "idx.RSEI.weight_method": {
    name: "分量赋权法（RSEI）",
    meaning: "绿度/湿度/干度/热度四个分量如何合成一个指数。",
    range: "pca / entropy / critic / equal",
    default: "pca",
    effect: "pca 取方差最大方向（徐涵秋 2013 原法）；entropy 按像元间离散度定权；critic 兼顾离散度与指标冲突性；equal 各分量等权。",
    tip: "不同赋权法的 RSEI 数值不具可比性，换方法等于换指标，须整批重算。"
  },
  "idx.RSEI.norm_mode": {
    name: "归一化模式（RSEI）",
    meaning: "分量与得分的 0–1 拉伸方式：按每景自己的极值，还是锁定基准景区间。",
    range: "per_scene（逐景拉伸）/ fixed（锁定基准区间）",
    default: "per_scene",
    effect: "逐景拉伸会把每景都拉满 0–1，退化年与健康年均值都趋近 0.5，年际差异被系统性抹平；fixed 下同值同义。",
    tip: "单景出图用 per_scene；多年对比必须 fixed，否则趋势不可信。"
  },
  "idx.RSEI.norm_comp_range": {
    name: "固定分量区间（RSEI）",
    meaning: "fixed 模式下各分量使用的 [lo, hi] 归一化区间。",
    range: "[[lo,hi],…]，顺序为 绿度/湿度/干度/热度（无热红外时 3 组）",
    default: "（空）",
    effect: "决定分量如何映射到 0–1，进而决定得分分布。",
    tip: "从基准景 stats.json 的 component_norm_range 复制，顺序不可打乱。"
  },
  "idx.RSEI.norm_score_range": {
    name: "固定得分区间（RSEI）",
    meaning: "fixed 模式下最终得分映射到 0–1 所用的区间。",
    range: "[lo, hi]",
    default: "（空，得分仍按本景拉伸）",
    effect: "给定后得分超出区间会被截断而不是拉伸，保证跨期同值同义。",
    tip: "从基准景 stats.json 的 score_norm_range 复制；只锁分量不锁得分时跨期仍有偏差。"
  },
  "idx.RSEI.standardize": {
    name: "PCA 标准化（RSEI）",
    meaning: " PCA 分析使用的标准化矩阵。corr=相关系数矩阵；cov=协方差矩阵。",
    range: "corr / cov",
    default: "corr",
    effect: "corr 消除量纲影响（推荐）；cov 保留各分量绝对变异信息。",
    tip: "四个分量量纲差异大时用 corr。"
  },
  "idx.RSEI.water_mask": {
    name: "剔除水体（RSEI）",
    meaning: "计算 PCA 前剔除水体，避免水面拉低生态指数。",
    range: "开 / 关",
    default: "关",
    effect: "含大面积水面的研究区开启后生态分更聚焦陆地。",
    tip: "尾矿库/矿区积水多时开启。"
  },
  "idx.RSEI.water_th": {
    name: "水体剔除阈值（RSEI）",
    meaning: "MNDWI 超过该值的像元视为水体并剔除。",
    range: "-0.2–0.6（步长 0.05）",
    default: "0.1",
    effect: "阈值越低剔除越多。",
    tip: "浑浊尾矿库/煤泥水 MNDWI 常在 0–0.2，可调低到 0.05 减少漏剔。"
  },
  "idx.RSEI.allow_no_heat": {
    name: "无热红外时按 3 分量计算（RSEI）",
    meaning: "影像无热红外波段时，允许用绿度/湿度/干度三分量计算 RSEI。",
    range: "开 / 关",
    default: "开",
    effect: "哨兵-2 无热红外，开启后可用 3 分量；关闭则因缺热度而拒绝计算。",
    tip: "哨兵-2 数据保持开启；Landsat 有完整 4 分量。"
  },

  /* ---------- 生态 22 项规则阈值（eco.RULE_PARAMS） ---------- */
  "eco.r0c0_th": { name: "湿地/水体 · MNDWI > 阈值", meaning: "MNDWI 大于该值（且 NDVI 低于阈值）判为湿地/水体。", range: "-2–100（经验约 0.10）", default: "0.10", effect: "阈值越低判为水体越多；浑浊尾矿库可上调。", tip: "四波段传感器自动用 NDWI 代理。" },
  "eco.r0c1_th": { name: "湿地/水体 · NDVI < 阈值", meaning: "NDVI 低于该值（且 MNDWI 高于阈值）判为湿地/水体。", range: "-2–100（经验约 0.35）", default: "0.35", effect: "排除高植被像元被误判为水体。", tip: "保持默认即可。" },
  "eco.r0a0_th": { name: "湿地/水体 · NDWI(四波段) > 阈值", meaning: "四波段传感器（无 SWIR）用 NDWI 代理 MNDWI 的阈值。", range: "-2–100（经验约 0.15）", default: "0.15", effect: "仅在四波段数据（如 GF/SV1）生效。", tip: "仅高分四波段传感器使用。" },
  "eco.r0a1_th": { name: "湿地/水体 · NDVI(四波段) < 阈值", meaning: "四波段传感器水体判定的 NDVI 上限。", range: "-2–100（经验约 0.35）", default: "0.35", effect: "仅在四波段数据生效。", tip: "仅高分四波段传感器使用。" },
  "eco.r1c0_th": { name: "城镇建设用地 · NDVI < 阈值", meaning: "NDVI 低于该值（且 BSI 高于阈值）判为城镇建设用地。", range: "-2–100（经验约 0.30）", default: "0.30", effect: "低植被是建设用地的必要条件之一。", tip: "裸土与城镇难分，需配合纹理/亮度复核。" },
  "eco.r1c1_th": { name: "城镇建设用地 · BSI > 阈值", meaning: "BSI 裸土指数高于该值（且 NDVI 低于阈值）判为城镇建设用地。", range: "-2–100（经验约 0.05）", default: "0.05", effect: "阈值越低越易把裸土判为城镇。", tip: "裸土与城镇难分，输出为低置信。" },
  "eco.r1a0_th": { name: "城镇建设用地 · NDVI(四波段) < 阈值", meaning: "四波段传感器判定城镇用地的 NDVI 上限。", range: "-2–100（经验约 0.28）", default: "0.28", effect: "仅在四波段数据生效。", tip: "仅高分四波段传感器使用。" },
  "eco.r1a1_th": { name: "城镇建设用地 · BSI4B(四波段) > 阈值", meaning: "四波段传感器用 BSI4B=(RED−BLUE)/(RED+BLUE) 代理裸土/建筑。", range: "-2–100（经验约 0.20）", default: "0.20", effect: "仅在四波段数据生效。", tip: "无 SWIR 时的裸土/建筑代理。" },
  "eco.r2c0_th": { name: "农田 · NDVI > 阈值", meaning: "NDVI 高于该值（且 FVC 高于阈值）判为农田。", range: "-2–100（经验约 0.50）", default: "0.50", effect: "单景易与森林/灌丛混淆，属低置信类。", tip: "有物候时按「高峰低谷」复核。" },
  "eco.r2c1_th": { name: "农田 · FVC > 阈值", meaning: "FVC 高于该值（且 NDVI 高于阈值）判为农田。", range: "-2–100（经验约 0.60）", default: "0.60", effect: "与森林/灌丛高覆盖区重叠。", tip: "结合物候与形状特征区分。" },
  "eco.r3c0_th": { name: "森林 · NDVI > 阈值", meaning: "NDVI 高于该值（且 FVC/EVI 达标）判为森林。", range: "-2–100（经验约 0.65）", default: "0.65", effect: "高 NDVI 是森林的必要条件。", tip: "与高覆盖农田/灌丛重叠时看置信度。" },
  "eco.r3c1_th": { name: "森林 · FVC > 阈值", meaning: "FVC 高于该值判为森林的条件之一。", range: "-2–100（经验约 0.75）", default: "0.75", effect: "阈值越高判森林越严格。", tip: "保持默认即可。" },
  "eco.r3c2_th": { name: "森林 · EVI > 阈值", meaning: "EVI 高于该值判为森林的条件之一。", range: "-2–100（经验约 0.50）", default: "0.50", effect: "EVI 帮助区分高覆盖农田。", tip: "无 EVI 时需结合其他条件。" },
  "eco.r4c0_th": { name: "灌丛 · NDVI > 下限阈值", meaning: "NDVI 高于该下限（且低于上限）判为灌丛。", range: "-2–100（经验约 0.45）", default: "0.45", effect: "灌丛 NDVI 区间的下限。", tip: "与草地边界模糊，输出软分与置信度。" },
  "eco.r4c1_th": { name: "灌丛 · NDVI < 上限阈值", meaning: "NDVI 低于该上限判为灌丛。", range: "-2–100（经验约 0.65）", default: "0.65", effect: "灌丛 NDVI 区间的上限，超过则倾向森林。", tip: "与森林边界需结合 FVC。" },
  "eco.r4c2_th": { name: "灌丛 · FVC > 下限阈值", meaning: "FVC 高于该下限判为灌丛。", range: "-2–100（经验约 0.45）", default: "0.45", effect: "灌丛覆盖度区间下限。", tip: "与草地边界模糊。" },
  "eco.r4c3_th": { name: "灌丛 · FVC < 上限阈值", meaning: "FVC 低于该上限判为灌丛。", range: "-2–100（经验约 0.75）", default: "0.75", effect: "灌丛覆盖度区间上限，超过则倾向森林。", tip: "与森林边界需结合 NDVI。" },
  "eco.r5c0_th": { name: "草地 · NDVI > 下限阈值", meaning: "NDVI 高于该下限判为草地。", range: "-2–100（经验约 0.25）", default: "0.25", effect: "草地 NDVI 区间下限。", tip: "干旱矿区与裸土/排土场易混。" },
  "eco.r5c1_th": { name: "草地 · NDVI < 上限阈值", meaning: "NDVI 低于该上限判为草地。", range: "-2–100（经验约 0.45）", default: "0.45", effect: "草地 NDVI 区间上限，超过则倾向灌丛。", tip: "结合矿业专题层区分裸土。" },
  "eco.r5c2_th": { name: "草地 · FVC > 下限阈值", meaning: "FVC 高于该下限判为草地。", range: "-2–100（经验约 0.20）", default: "0.20", effect: "草地覆盖度区间下限。", tip: "低覆盖草地易与裸土混淆。" },
  "eco.r5c3_th": { name: "草地 · FVC < 上限阈值", meaning: "FVC 低于该上限判为草地。", range: "-2–100（经验约 0.50）", default: "0.50", effect: "草地覆盖度区间上限，超过则倾向灌丛。", tip: "结合 NDVI 综合判断。" },
  "eco.min_conf": { name: "最低置信度", meaning: "分类置信度低于该值的像元标为未分类，提示人工复核。", range: "0–1（步长 0.05）", default: "0.35", effect: "阈值越高未分类像元越多，但保留结果更可靠。", tip: "歧义像元多的矿区可适度提高。" }
};

/* 静态控件 id -> 说明 key（JS 自动注入「?」按钮，不改 HTML） */
const STATIC_DOC_TARGETS = {
  "product-level": "static.product-level",
  "max-cloud": "static.max-cloud",
  "min-coverage": "static.min-coverage",
  "dl-format": "static.dl-format",
  "match-basis": "static.match-basis",
  "match-min-coverage": "static.match-min-coverage",
  "series-norm": "static.series-norm",
  "diff-norm": "static.diff-norm",
  "insar-alpha": "static.insar-alpha",
  "insar-cohmin": "static.insar-cohmin",
  "insar-detrend": "static.insar-detrend",
  "mt-water-formula": "static.mt-water-formula",
  "mt-water-th": "static.mt-water-th",
  "mt-dump-th": "static.mt-dump-th",
  "ec-growth-idx": "static.ec-growth-idx",
  "ec-trans-conn": "static.ec-trans-conn",
  "ec-ml-source": "static.ec-ml-source",
  "ec-ml-rounds": "static.ec-ml-rounds",
  "ec-ml-minconf": "static.ec-ml-minconf",
  "sch-days": "static.sch-days",
  "sch-cloud": "static.sch-cloud",
  "sch-limit": "static.sch-limit",
  "sch-interval": "static.sch-interval"
};
