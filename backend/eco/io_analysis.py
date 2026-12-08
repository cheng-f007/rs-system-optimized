"""三期/四期分析结果落盘：分析产物统一写到 <scene>/ECO/analysis/<metric>/

与二期 save_eco_result 分离，避免污染分类产物。所有文件名走白名单。
"""
import json
import os

from ..indices.pipeline import results_dir
from .stats import write_eco_csv

METRIC_FILES = {
    "transition": "transition.csv",
    "urban": "urban.csv",
    "water": "water.csv",
    "degradation_sand": "degradation_sand.csv",
    "degradation_salt": "degradation_salt.csv",
    "degradation_erosion": "degradation_erosion.csv",
    "farmland": "farmland.csv",
    "fragmentation": "fragmentation.csv",
}


def analysis_dir(scene_id: str, metric: str) -> str:
    return os.path.join(results_dir(scene_id), "ECO", "analysis", metric)


def save_analysis(scene_id: str, metric: str, rows: list[list],
                  header: list[str], meta: dict | None = None) -> dict:
    """写 CSV + meta.json，返回 {csv, meta, url_hint}"""
    d = analysis_dir(scene_id, metric)
    os.makedirs(d, exist_ok=True)
    fname = METRIC_FILES.get(metric, f"{metric}.csv")
    csv_path = os.path.join(d, fname)
    write_eco_csv(csv_path, header, rows)
    out = {"csv": csv_path, "csv_name": fname}
    if meta is not None:
        meta_path = os.path.join(d, "meta.json")
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        out["meta"] = meta_path
    return out
