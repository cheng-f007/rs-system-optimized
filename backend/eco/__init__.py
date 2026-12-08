"""全矿区宏观生态监测模块（二期分类 + 三期格局演变 + 四期退化/耕地）"""
from .rules import (ECO_CLASSES, ECO_COLORS, ECO_RULES, default_rules, clean_rules,
                    rules_payload)
from .classify import classify_scene, compile_rules, apply_rules, features
from .stats import area_stats, growth_series, landscape_baseline, pixel_km2
from .io import save_eco_result

# 跨期底座
from .codes import (load_codes, load_codes_stack, load_meta, has_codes,
                    check_consistency, EcoAlignmentError)

# 三期
from .transition import landscape_metrics, transition_matrix, boundary_change, landscape_evolution
from .urban import urban_transition, urban_form, green_coverage, analyze_urban
from .water import water_pattern, water_dynamics

# 四期
from .degradation import degradation_payload, assess_degradation, DEG_LABELS, DEG_COLORS, BOUNDARY
from .farmland import (fragmentation_metrics, farmland_dynamics,
                       fragmentation_series, FI_WEIGHTS)

# 五期：机器学习分类
from . import accuracy as ml_accuracy
from . import samples as ml_samples
from . import features_ml as ml_features
from .ml import (LGB_AVAILABLE, status as ml_status, train as ml_train,
                 predict as ml_predict, list_models as ml_list_models,
                 set_active as ml_set_active, active_model as ml_active_model,
                 compare as ml_compare, DEFAULT_PARAMS as ML_DEFAULT_PARAMS)

# 分析落盘
from .io_analysis import save_analysis, analysis_dir, METRIC_FILES

__all__ = [
    "ECO_CLASSES", "ECO_COLORS", "ECO_RULES", "default_rules", "clean_rules",
    "rules_payload", "classify_scene", "compile_rules", "apply_rules", "features",
    "area_stats", "growth_series", "landscape_baseline", "pixel_km2", "save_eco_result",
    "load_codes", "load_codes_stack", "load_meta", "has_codes", "check_consistency",
    "EcoAlignmentError",
    "landscape_metrics", "transition_matrix", "boundary_change", "landscape_evolution",
    "urban_transition", "urban_form", "green_coverage", "analyze_urban",
    "water_pattern", "water_dynamics",
    "degradation_payload", "assess_degradation", "DEG_LABELS", "DEG_COLORS", "BOUNDARY",
    "fragmentation_metrics", "farmland_dynamics", "fragmentation_series", "FI_WEIGHTS",
    "save_analysis", "analysis_dir", "METRIC_FILES",
    "ml_accuracy", "ml_samples", "ml_features", "LGB_AVAILABLE",
    "ml_status", "ml_train", "ml_predict", "ml_list_models", "ml_set_active",
    "ml_active_model", "ml_compare", "ML_DEFAULT_PARAMS",
]
