"""6S 大气校正自检：光谱响应 / 解析式互检 / 正演-反演闭环

用法（仓库根目录）：
    python tools/verify_6s.py            # 全部检查
    python tools/verify_6s.py --quick    # 只查光谱响应与解析式（不跑正演）

三项检查分别回答三个问题：
    1) 光谱响应是否落在正确的波段上（中心波长 vs 官方标称值）
    2) 解析系数 xa/xb/xc 是否真的等价于 6S 内部解（对 6S 自己输出的
       Lambertian case 做反算，偏差应在 1% 以内）
    3) 由地表反射率正演 TOA 再反演回来，能否原样还原（应≈0）
"""
import argparse
import sys

import numpy as np

import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.indices import sixs  # noqa: E402

# 官方标称中心波长（µm）：Landsat 8/9 OLI 见 L8 Data Users Handbook 表 3-1，
# Sentinel-2A MSI 见 S2 User Handbook 表 4-1（与 ESA 光谱响应文件一致）
CWL_REF = {
    "landsat": {"blue": 0.4826, "green": 0.5613, "red": 0.6546, "nir": 0.8646,
                "swir1": 1.6091, "swir2": 2.2013},
    "sentinel": {"blue": 0.4924, "green": 0.5598, "red": 0.6646, "nir": 0.8328,
                 "swir1": 1.6137, "swir2": 2.2024},
}

GEOM = {"sza": 30.0, "saz": 120.0, "vza": 0.0, "vaz": 0.0, "month": 7, "day": 200}
ATMO = {"wv": 2.0, "o3": 0.30}
AERO = {"model": "rural"}
ELEV = 0.05
AODS = (0.05, 0.25, 0.60)


def check_srf() -> bool:
    """中心波长校验：按 SRF 加权重算，与官方标称值比对"""
    print("\n[1/3] 光谱响应中心波长")
    ok = True
    for source, ref in CWL_REF.items():
        tab = sixs._srf_table().get(source) or {}
        if not tab:
            print(f"  {source}: 缺少 SRF 数据")
            ok = False
            continue
        for key, want in ref.items():
            s = tab.get(key)
            if not s:
                print(f"  {source}/{key}: 缺 SRF")
                ok = False
                continue
            lam = sixs.GRID_LO + np.arange(len(s["values"])) * sixs.GRID_STEP + s["start"] * sixs.GRID_STEP
            w = np.asarray(s["values"], float)
            got = float((lam * w).sum() / w.sum())
            dev = abs(got - want) / want * 100
            flag = "ok" if dev < 0.5 else "偏差偏大"
            print(f"  {source:8s} {key:6s} 计算 {got:.4f} µm / 标称 {want:.4f} µm"
                  f"  ({dev:+.2f}%)  {flag}")
            ok = ok and dev < 0.5
    return ok


def check_analytic() -> bool:
    """解析式互检：卡片令 6S 以表观反射率 0.10 做大气校正（rapp=-0.1），
    6S 会输出它自己用 xa/xb/xc 反演的结果（Lambertian case）。
    我们用同一套系数与公式复算，应当完全一致。"""
    print("\n[2/3] 解析系数互检（复算 6S 自己的反演结果）")
    worst = 0.0
    for source in CWL_REF:
        for key in CWL_REF[source]:
            if not sixs.srf(source, key):
                continue
            lut = sixs.Lut(source, key, GEOM, ATMO, AERO, ELEV).build()
            for rec in lut.rows:
                got_in, want = rec.get("input_refl"), rec.get("lambertian")
                if got_in is None or want is None or not np.isfinite(want):
                    continue
                mine = float(sixs.invert(np.float32(got_in), rec))
                # 6S 只打印 5 位有效数字的系数，反演值很小的波段（SWIR）
                # 相对误差会被放大，故用「相对 <1% 或绝对 <0.002」判据
                err = abs(mine - want)
                if err > max(0.01 * abs(want), 0.002):
                    worst = max(worst, err / max(abs(want), 1e-6) * 100)
    print(f"  最大相对偏差 {worst:.3f}%  "
          f"{'（通过，<1%）' if worst < 1.0 else '（偏大，检查 parse()）'}")
    return worst < 1.0


def check_closure() -> bool:
    """正演-反演闭环：ρ_surf → TOA → ρ_surf'"""
    print("\n[3/3] 正演-反演闭环（AOD 固定时应完全还原）")
    ok = True
    surf_in = np.array([0.01, 0.05, 0.10, 0.25, 0.40], np.float32)
    for source in CWL_REF:
        for key in CWL_REF[source]:
            if not sixs.srf(source, key):
                continue
            lut = sixs.Lut(source, key, GEOM, ATMO, AERO, ELEV).build()
            errs = []
            for aod in AODS:
                rec = lut.at(aod)
                toa = sixs.toa_of(surf_in, rec["coef"])
                back = sixs.invert(toa, rec)
                errs.append(float(np.max(np.abs(back - surf_in))))
            worst = max(errs)
            flag = "ok" if worst < 1e-3 else "异常"
            print(f"  {source:8s} {key:6s} 最大还原误差 {worst:.2e}  {flag}")
            ok = ok and worst < 1e-3
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="跳过正演闭环")
    args = ap.parse_args()
    if not sixs.available():
        print("未找到 sixs 可执行文件，请检查 tools/sixs/bin/")
        return 1
    print("6S 引擎：", sixs.describe())
    res = [check_srf(), check_analytic()]
    if not args.quick:
        res.append(check_closure())
    print("\n结果：", "全部通过" if all(res) else "存在未通过项")
    return 0 if all(res) else 1


if __name__ == "__main__":
    sys.exit(main())
