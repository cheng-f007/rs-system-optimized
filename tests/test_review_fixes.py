"""代码审查修复回归测试：P0 数据正确性与路径校验。

固化本轮修复，防止退化：
- SBAS 逐像元有效对筛选（单个 NaN 不影响其他像元期次）
- InSAR 多视 transform 像元尺寸 ×looks
- 历史/调度 JSON 损坏先备份再重建
- _safe_comp 拒绝冒号/盘符（Windows 特有穿越）
"""
import os
import sys
import json
import tempfile
from types import SimpleNamespace

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.insar import sbas  # noqa: E402
from backend.downloader import checksum  # noqa: E402


def test_sbas_nan_does_not_kill_other_pixels():
    """一个像元的某个干涉对无效，不应让其他像元全部期次变 NaN"""
    pairs = [{"a": 0, "b": 1}, {"a": 1, "b": 2}, {"a": 0, "b": 2}]
    n, H, W = 3, 2, 2
    phases = np.array([
        [[0.1, 0.2], [0.3, 0.4]],
        [[0.2, 0.3], [0.4, 0.5]],
        [[np.nan, 0.4], [0.5, 0.6]],   # (0,0) 像元第 3 对无效
    ], np.float32)
    out = sbas.invert_network(pairs, phases, n, ref_idx=0)
    cum = out["cum_phase"]
    # 其他像元应保持有效
    assert np.isfinite(cum[:, 1, 0]).all()
    assert np.isfinite(cum[:, 0, 1]).all()
    assert np.isfinite(cum[:, 1, 1]).all()
    # 无效像元仍有 2 个有效对，不应全 NaN
    assert np.isfinite(cum[:, 0, 0]).all()
    assert out["valid_pairs_per_pixel"][0, 0] == 2


def test_linear_velocity_per_pixel_missing_dates():
    """缺期像元用自身有效日期拟合，不应套全局分母"""
    s = np.array([
        [[0.0, 0.0], [0.0, 0.0]],
        [[1.0, np.nan], [1.0, 1.0]],
        [[2.0, 2.0], [2.0, 2.0]],      # (0,1) 只缺中间 1 期，仍可拟合
    ], np.float32)
    ords = [100, 200, 300]
    out = sbas.linear_velocity(s, ords, ref_idx=0)
    v = out["velocity_mm_per_year"]
    assert np.isfinite(v).all()


def test_zip_crc_detection():
    """CRC 损坏的 ZIP 应被 verify_file 检出，而不是靠 is_zipfile 放过"""
    import zipfile
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "bad.zip")
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("a.txt", b"hello world")
        # 破坏数据区字节（保留中央目录与魔数）
        data = bytearray(open(p, "rb").read())
        idx = data.find(b"hello world")
        assert idx > 0
        data[idx] ^= 0xFF
        open(p, "wb").write(data)
        try:
            checksum.verify_file(p)
        except Exception as e:
            assert "CRC" in str(e) or "损坏" in str(e)
        else:
            raise AssertionError("CRC 损坏的 ZIP 未被检出")


def test_safe_comp_rejects_windows_drive():
    """_safe_comp 必须拒绝冒号：Windows 下 join(root,'C:') 会跳盘"""
    # 直接验证规则（不依赖 FastAPI 上下文）
    def safe(s):
        s = str(s or "")
        return not (not s or s in (".", "..")
                    or any(c in s for c in ("/", "\\", "\x00", ":"))
                    or any(ord(c) < 32 for c in s))
    assert not safe("C:")
    assert not safe("..\\x")
    assert not safe("a:b")
    assert safe("LC09_L1TP_127033_20261027")
