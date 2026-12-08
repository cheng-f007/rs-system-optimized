"""把传感器相对光谱响应（RSR）重采样到 6S 的 2.5 nm 网格，生成 backend/indices/data/srf.json

数据来源：
  · Landsat 8/9 OLI —— 6S 源码 LDCM.f 内嵌的官方 RSR（1501 点 / 2.5 nm，与 6S 内置一致）
  · Sentinel-2A MSI —— ESA COPE-GSEG-EOPG-TN-15-0007 的 1 nm SRF（经 GRASS i.atcorr 分发）
"""
import csv
import json
import os

LO, HI, STEP = 0.25, 2.5, 0.0025
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.normpath(os.path.join(HERE, "..", "..", "backend", "indices", "data", "srf.json"))


def on_grid(values, wl=None):
    """把任意采样的响应插值到 6S 网格，返回 (起始索引, 值序列)"""
    n = int(round((HI - LO) / STEP)) + 1
    grid = [LO + i * STEP for i in range(n)]
    if wl is None:                      # 已在 2.5 nm 网格上（起点 0.25 µm）
        vals = list(values) + [0.0] * (n - len(values))
    else:                               # 1 nm 采样，线性插值
        j, vals = 0, []
        for g in grid:
            gu = g * 1000.0
            while j + 1 < len(wl) and wl[j + 1] < gu:
                j += 1
            if gu <= wl[0]:
                v = values[0]
            elif gu >= wl[-1]:
                v = values[-1]
            else:
                x0, x1, y0, y1 = wl[j], wl[j + 1], values[j], values[j + 1]
                v = y0 + (y1 - y0) * (gu - x0) / (x1 - x0) if x1 != x0 else y0
            vals.append(v)
    idx = [i for i, v in enumerate(vals) if v > 1e-4]
    if not idx:
        raise ValueError("空响应曲线")
    a, b = max(idx[0] - 1, 0), min(idx[-1] + 1, n - 1)
    return a, [round(v, 6) for v in vals[a:b + 1]]


def cwl(a, seg):
    s = sum(seg)
    return LO + (a + sum(i * v for i, v in enumerate(seg)) / s) * STEP


def read_sixs_rsr():
    path = os.path.join(HERE, "oli_rsr.json")
    return {int(k): v for k, v in json.load(open(path)).items()}


def read_s2_csv(path):
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    wl = [float(r["SR_WL"]) for r in rows]
    cols = {k: [float(r[k] or 0) for r in rows] for k in rows[0] if k != "SR_WL"}
    return wl, cols


def main():
    out = {}

    oli = read_sixs_rsr()
    omap = {"blue": 2, "green": 3, "red": 4, "nir": 5, "swir1": 6, "swir2": 7}
    out["landsat"] = {}
    for key, bn in omap.items():
        a, seg = on_grid(oli[bn])
        out["landsat"][key] = {"start": a, "values": seg,
                               "cwl": round(cwl(a, seg), 4), "sensor": "OLI"}
        print(f"landsat {key:6s} start={LO + a * STEP:.4f} n={len(seg):3d} cwl={cwl(a, seg):.4f}")

    wl, cols = read_s2_csv(os.path.join(HERE, "ref", "sentinel_2A_msi.csv"))
    smap = {"blue": "S2A_SR_AV_B2", "green": "S2A_SR_AV_B3", "red": "S2A_SR_AV_B4",
            "nir": "S2A_SR_AV_B8", "swir1": "S2A_SR_AV_B11", "swir2": "S2A_SR_AV_B12"}
    out["sentinel"] = {}
    for key, col in smap.items():
        a, seg = on_grid(cols[col], wl)
        out["sentinel"][key] = {"start": a, "values": seg,
                                "cwl": round(cwl(a, seg), 4), "sensor": "MSI"}
        print(f"sentinel {key:6s} start={LO + a * STEP:.4f} n={len(seg):3d} cwl={cwl(a, seg):.4f}")

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"_meta": {"lo": LO, "hi": HI, "step": STEP,
                             "source": "OLI: 6S LDCM.f; MSI: ESA S2-SRF COPE-GSEG-EOPG-TN-15-0007"},
                   **out}, f)
    print("written", OUT, os.path.getsize(OUT), "bytes")


if __name__ == "__main__":
    main()
