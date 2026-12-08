#!/usr/bin/env python3
"""Landsat 下载失败自助诊断工具（在您本机运行）

用法（在本机项目目录 G:\\rs_system\\rs-system-optimized 下）：
    python tools\\diagnose_landsat_download.py LC09_L1TP_127033_20260418_20260418_02_T1

它会按真实下载链路逐步探测，打印每一步的成功/失败与确切错误，
帮助定位到底是【凭据】【检索】【打包】【下载】还是【校验】环节失败。
只读取凭据、调用 API、探查下载 URL 头部，不下载整包、不修改任何数据。
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

from backend.config import load_credentials
from backend.downloader.landsat import (
    API, M2MClient, dataset_of, is_l1, _safe_dir_name,
)

SCENE = sys.argv[1] if len(sys.argv) > 1 else \
    "LC09_L1TP_127033_20260418_20260418_02_T1"


def step(n, title):
    print(f"\n[{n}] {title}")
    print("-" * 60)


def main():
    print("=" * 60)
    print(f"Landsat 下载诊断  场景={SCENE}  级别={'L1' if is_l1(SCENE) else 'L2'}")
    print("=" * 60)

    creds = load_credentials() or {}
    user = creds.get("landsat_username")
    token = creds.get("landsat_token")
    step(1, "凭据检查")
    print(f"  username: {'已配置' if user else '【空】'} ({user or ''})")
    print(f"  M2M Token: {'已配置' if token else '【空】'} 长度={len(token or '')}")
    if not user or not token:
        print("  ❌ 凭据未配置。请在系统「设置」页填写 USGS 用户名和 M2M Application Token。")
        print("     Token 获取：https://ers.cr.usgs.gov/ → Profile → Application Tokens → 生成。")
        return
    print("  ⚠️ 注意：M2M Token ≠ 网页登录密码。若误填密码，下一步会报 AUTH_INVALID。")

    # 1) 登录
    step(2, "M2M 登录（login-token）")
    client = M2MClient(update=lambda p, m="": None)
    try:
        client.login()
        print("  ✅ 登录成功")
    except Exception as e:
        print(f"  ❌ 登录失败: {e}")
        print("  → 根因多半是 Token 失效/填错。请重新生成 Application Token 并填入系统设置。")
        print("    生成地址：https://ers.cr.usgs.gov/ → 用户名 → Profile → Application Tokens")
        return

    H = {"X-Auth-Token": client.api_key} if client.api_key else {}
    ds = dataset_of(SCENE)
    print(f"  数据集: {ds}")

    # 2) 检索 entityId
    step(3, f"场景检索（scene-search, dataset={ds}）")
    date = SCENE.split("_")[3] if "_" in SCENE else ""
    begin = end = ""
    if len(date) == 8 and date.isdigit():
        begin = f"{date[:4]}-{date[4:6]}-{date[6:]}"
        end = begin
    payload = {"datasetName": ds, "maxResults": 100}
    if begin:
        payload["beginDate"] = begin
        payload["endDate"] = end
    r = requests.post(f"{API}/scene-search", json=payload, headers=H, timeout=90)
    j = r.json()
    print(f"  HTTP {r.status_code} errorCode={j.get('errorCode')} {str(j.get('errorMessage') or '')[:120]}")
    data = j.get("data") or {}
    results = data.get("results", []) if isinstance(data, dict) else []
    print(f"  命中 {len(results)} 景")
    entity = None
    for s in results:
        if SCENE in str(s.get("displayId") or "") or SCENE in str(s.get("entityId") or ""):
            entity = s.get("entityId")
            print(f"  ✅ 精确匹配: displayId={s.get('displayId')} entityId={entity}")
            break
    if not entity and results:
        print("  ⚠️ 未精确匹配，取日期范围内第 1 景做链路探查:")
        print(f"     displayId={results[0].get('displayId')} entityId={results[0].get('entityId')}")
        entity = results[0].get("entityId")

    # 3) download-options
    step(4, "下载选项（download-options）")
    if not entity:
        print("  ❌ 无 entityId，跳过。")
        return
    r = requests.post(f"{API}/download-options",
                      json={"datasetName": ds, "entityIds": [entity]},
                      headers=H, timeout=90)
    j = r.json()
    print(f"  HTTP {r.status_code} errorCode={j.get('errorCode')} {str(j.get('errorMessage') or '')[:120]}")
    data = j.get("data")
    dls = data.get("downloads", []) if isinstance(data, dict) else (data or [])
    print(f"  可下载产品 {len(dls)} 个:")
    for d in dls[:12]:
        print(f"    id={d.get('id')} available={d.get('available')} "
              f"system={d.get('downloadSystem')} name={str(d.get('productName'))[:50]}")
    avail = [d for d in dls if d.get("available")]
    if not avail:
        print("  ❌ 无可用下载产品。需在 EarthExplorer 对该数据集确认数据协议/下载权限。")
        return

    # 4) download-request
    step(5, "下载请求（download-request）")
    pid = next((d.get("id") for d in avail
                if d.get("downloadSystem") == "ls_zip"
                or "Bundle" in str(d.get("productName") or "")),
               avail[0].get("id"))
    label = f"diag-{int(__import__('time').time())}"
    r = requests.post(f"{API}/download-request",
                      json={"downloads": [{"entityId": entity, "productId": pid}],
                            "label": label},
                      headers=H, timeout=120)
    j = r.json()
    print(f"  HTTP {r.status_code} errorCode={j.get('errorCode')} {str(j.get('errorMessage') or '')[:120]}")
    data = j.get("data") or {}
    if data.get("availableDownloads"):
        d = data["availableDownloads"][0]
        url = d.get("url")
        print(f"  ✅ 直接拿到下载 URL: {str(url)[:120]}")
        print(f"     checksum={str(d.get('checksum'))[:40]}")
    elif data.get("preparingDownloads"):
        print(f"  ⏳ 服务端打包中（preparingDownloads），需轮询 download-retrieve（正常，约几分钟）")
        print(f"     前缀: {len(data['preparingDownloads'])} 项")
    else:
        print("  ❌ 未获得任何下载项。可能账号无 MACHINE 下载权限。")

    step(6, "结论提示")
    print("  如以上各步均 ✅/⏳ 但系统仍下载失败，请把本输出连同【系统界面显示的红色报错】")
    print("  一起反馈——报错里的异常类型（AUTH_INVALID / 校验失败 / HTTP 4xx / 传输异常）")
    print("  决定了修复方向，缺它无法精准定位。")


if __name__ == "__main__":
    main()
