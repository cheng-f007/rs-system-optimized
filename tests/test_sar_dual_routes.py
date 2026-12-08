"""SAR 双路线（DInSAR / SBAS）开发回归测试

覆盖：
1. SBAS 数学内核：设计矩阵、闭环残差、WLS 反演恢复已知累积形变、线性速率；
2. 小基线网络构建（时间/空间基线阈值、连通性保证、场景数校验）；
3. 符号约定与 DInSAR 一致（共享内核 pair_phase 被两条路线复用）；
4. 后端 API 端点 / 任务工厂 / 任务 kind 注册；
5. 前端路线切换 UI 契约。
"""
import datetime as dt

import numpy as np
import pytest

from backend.insar import sbas, pipeline


# ---------------- 数学内核 ----------------
def _dates(n, step=30):
    base = dt.date(2025, 1, 1)
    return [(base + dt.timedelta(days=i * step)).isoformat() for i in range(n)]


def test_design_matrix_signs():
    """B 矩阵：t_A 列 -1、t_B 列 +1"""
    pairs = [{"a": 0, "b": 1}, {"a": 1, "b": 2}, {"a": 0, "b": 2}]
    B = sbas.design_matrix(pairs, 3)
    assert B.shape == (3, 3)
    assert B[0].tolist() == [-1, 1, 0]
    assert B[1].tolist() == [0, -1, 1]
    assert B[2].tolist() == [-1, 0, 1]


def test_invert_recovers_known_cumulative_phase():
    """反演精确恢复已知累积相位（单像元）"""
    n = 5
    pairs = [{"a": i, "b": i + 1} for i in range(n - 1)]
    pairs.append({"a": 0, "b": n - 1})
    d_true = np.array([0.0, 0.5, 1.2, 2.0, 3.0])
    B = sbas.design_matrix(pairs, n)
    phi = B @ d_true
    phases = phi.reshape(len(pairs), 1, 1).astype(np.float32)
    weights = np.ones((len(pairs), 1, 1), np.float32)
    inv = sbas.invert_network(pairs, phases, n, weights, ref_idx=0)
    d_est = inv["cum_phase"][:, 0, 0]
    assert np.max(np.abs(d_est - d_true)) < 1e-4
    assert inv["residual_rms"][0, 0] < 1e-4
    assert inv["reference_date_index"] == 0


def test_invert_reference_constraint():
    """参考约束：d(ref) = 0，且整体平移正确"""
    n = 4
    pairs = [{"a": i, "b": i + 1} for i in range(n - 1)]
    d_true = np.array([2.0, 2.5, 3.2, 4.0])  # 含常数偏移
    B = sbas.design_matrix(pairs, n)
    phases = (B @ d_true).reshape(len(pairs), 1, 1).astype(np.float32)
    inv = sbas.invert_network(pairs, phases, n, np.ones_like(phases), ref_idx=0)
    d_est = inv["cum_phase"][:, 0, 0]
    assert abs(d_est[0]) < 1e-4           # 参考期为 0
    assert np.allclose(d_est, d_true - d_true[0], atol=1e-4)


def test_linear_velocity_recovers_rate():
    """线性速率估计恢复已知速率"""
    n = 6
    ords = [sbas._date_to_ord(d) for d in _dates(n)]
    rate = -48.0
    disp = (rate * (np.arange(n) * 30 / 365.25)).reshape(n, 1, 1).astype(np.float32)
    vel = sbas.linear_velocity(disp, ords, ref_idx=0)
    got = float(vel["velocity_mm_per_year"][0, 0])
    assert abs(got - rate) < 1.0
    assert float(vel["temporal_coherence"][0, 0]) > 0.99


def test_closure_residuals_zero_for_consistent():
    """无解缠误差时闭环残差应为 0"""
    n = 4
    pairs = [{"a": 0, "b": 1}, {"a": 1, "b": 2}, {"a": 2, "b": 3}, {"a": 0, "b": 3}]
    d = np.array([0.0, 1.0, 2.0, 3.0])
    B = sbas.design_matrix(pairs, n)
    phi = (B @ d).astype(np.float32)
    phases = [np.full((2, 2), p) for p in phi]
    rms = sbas.closure_residuals(pairs, phases, n)
    assert float(np.max(rms)) < 1e-3


def test_closure_residuals_detect_bad_edge():
    """某边解缠误差大时闭环残差应显著上升（含三角形闭环的网络）"""
    n = 4
    # 含三角形 (0,1,2) 与 (1,2,3)
    pairs = [{"a": 0, "b": 1}, {"a": 1, "b": 2}, {"a": 0, "b": 2},
             {"a": 2, "b": 3}, {"a": 1, "b": 3}]
    d = np.array([0.0, 1.0, 2.0, 3.0])
    B = sbas.design_matrix(pairs, n)
    phi = (B @ d).astype(np.float32)
    clean = [np.full((2, 2), p) for p in phi]
    rms_clean = sbas.closure_residuals(pairs, clean, n)
    dirty = [np.full((2, 2), p) for p in phi]
    dirty[1] = np.full((2, 2), phi[1] + 1.0)  # 边(1,2)注入 1 rad 误差
    rms_dirty = sbas.closure_residuals(pairs, dirty, n)
    assert float(np.max(rms_clean)) < 1e-3
    assert rms_dirty[1] > rms_clean[1] + 0.5  # 注入误差的边残差显著上升


# ---------------- 网络构建 ----------------
def test_build_network_requires_three_scenes():
    scenes = [{"date": d} for d in _dates(2)]
    with pytest.raises(RuntimeError, match="至少需要 3 景"):
        sbas.build_network(scenes, t_base_max=365)


def test_build_network_respects_temporal_baseline():
    """时间基线阈值生效"""
    scenes = [{"date": d} for d in _dates(6, step=60)]
    pairs = sbas.build_network(scenes, t_base_max=90, bperp_max=None)
    assert all(p["days"] <= 90 for p in pairs)
    assert len(pairs) >= 3  # 连通所需最少数


def test_build_network_connectivity():
    """网络连通：任意两景可经干涉对连通"""
    scenes = [{"date": d} for d in _dates(6, step=30)]
    pairs = sbas.build_network(scenes, t_base_max=40, bperp_max=None)
    parent = list(range(len(scenes)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for p in pairs:
        ra, rb = find(p["a"]), find(p["b"])
        if ra != rb:
            parent[ra] = rb
    assert len({find(i) for i in range(len(scenes))}) == 1


# ---------------- 路线复用与符号约定 ----------------
def test_pair_phase_shared_kernel_exists():
    """DInSAR 与 SBAS 共用的 pair_phase 内核存在且被 run_pair 调用"""
    assert callable(pipeline.pair_phase)
    assert callable(pipeline.run_pair)
    assert callable(sbas.run_sbas)
    src = open(pipeline.__file__, encoding="utf-8").read()
    assert "pair_phase(master_id, slave_id, opts, update)" in src, "run_pair 应复用 pair_phase"


def test_sign_convention_consistent():
    """符号约定一致：d = λ/(4π)·φ，λ 为 L 波段波长"""
    sbas_src = open(sbas.__file__, encoding="utf-8").read()
    pipe_src = open(pipeline.__file__, encoding="utf-8").read()
    assert "lam / (4 * np.pi)" in sbas_src
    assert "lam / (4 * np.pi)" in pipe_src


# ---------------- API / 任务层 ----------------
def test_sbas_api_routes_registered():
    from backend.app import app
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/api/insar/routes" in paths
    assert "/api/insar/sbas/run" in paths
    assert "/api/insar/sbas/report/{run_id}" in paths
    assert "/api/insar/sbas/image/{run_id}/{name}" in paths


def test_sbas_task_factory_registered():
    """insar_sbas 任务 kind 有工厂，支持重启后重试"""
    from backend.app import app  # noqa: F401  触发注册
    from backend import tasks
    assert "insar_sbas" in tasks._task_factories


# ---------------- 前端 UI 契约 ----------------
def test_frontend_sbas_ui_contract():
    js = open("frontend/app.js", encoding="utf-8").read()
    html = open("frontend/index.html", encoding="utf-8").read()
    assert 'name="insar-route"' in html
    assert 'id="sbas-panel"' in html and 'id="dinsar-panel"' in html
    assert 'id="btn-sbas-run"' in html
    assert "function sbasRun" in js
    assert "function renderSbasReport" in js
    assert "/api/insar/sbas/run" in js
    assert 't.kind === "insar_sbas"' in js


def test_dinsar_ui_preserved():
    """DInSAR 原有交互保持不变"""
    js = open("frontend/app.js", encoding="utf-8").read()
    html = open("frontend/index.html", encoding="utf-8").read()
    assert 'id="btn-insar-run"' in html
    assert 'id="insar-master"' in html and 'id="insar-slave"' in html
    assert "async function insarRun" in js
