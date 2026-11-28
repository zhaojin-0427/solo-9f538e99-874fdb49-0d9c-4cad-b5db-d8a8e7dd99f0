"""求解器几何正确性测试：与暴力枚举（直接校验全部误差组合）交叉验证。"""
from __future__ import annotations

import itertools
import random

import pytest

from app.solver import (
    Calibration,
    Sheet,
    SolverError,
    solve,
)


def brute_force_feasible(sheets, cal, width, height, d):
    """暴力枚举（与求解器同一语义）：

    选定候选 (tx,ty) 即锁定该偏移档，实际误差只在
    ex ∈ [tx+lo_x, tx+hi_x]、ey ∈ [ty+lo_y, ty+hi_y] 闭区间内变化，
    两轴独立，逐点逐误差校验边界与点距。
    """
    # 选定候选 (tx,ty) 即锁定该偏移档；连续残差 ex∈[lo_x,hi_x]、
    # ey∈[lo_y,hi_y] 与候选值无关，实际点 = 名义点 + (tx,ty) + (ex,ey)
    exs = list(range(cal.error_lo_x, cal.error_hi_x + 1))
    eys = list(range(cal.error_lo_y, cal.error_hi_y + 1))
    flipped = []
    for s in sheets:
        bf = [(width - x, y) for x, y in s.back]
        flipped.append((s.front, bf))

    feasible_tx_ty = []
    for tx, ty in itertools.product(cal.offsets_x, cal.offsets_y):
        ok = True
        for front, bf in flipped:
            for px, py in bf:
                for ex, ey in itertools.product(exs, eys):
                    x, y = px + tx + ex, py + ty + ey
                    if not (0 <= x <= width and 0 <= y <= height):
                        ok = False
                        break
                    for qx, qy in front:
                        dx, dy = qx - x, qy - y
                        if dx * dx + dy * dy < d * d:
                            ok = False
                            break
                    if not ok:
                        break
                if not ok:
                    break
            if not ok:
                break
        if ok:
            feasible_tx_ty.append((tx, ty))
    return feasible_tx_ty


def make_cal(ox, oy, lx=0, hx=0, ly=0, hy=0):
    return Calibration(ox, oy, lx, hx, ly, hy)


def test_simple_feasible():
    # 纸张 100x100，正面点在 (10,10)，背面原稿点 (10,90) -> 翻转后 (90,90)
    s = Sheet(front=[(10, 10)], back=[(10, 90)])
    cal = make_cal([-5, 0, 5], [-5, 0, 5])
    res = solve([s], cal, 100, 100, 5)
    assert res.feasible
    # 结果必须真的可行
    bf = brute_force_feasible([s], cal, 100, 100, 5)
    assert (res.tx, res.ty) in bf
    # 名义点 = 翻转点 + 平移
    assert res.back_nominal[0][0] == (
        res.back_flipped[0][0][0] + res.tx,
        res.back_flipped[0][0][1] + res.ty,
    )


def test_infeasible_distance_and_diagnosis():
    # 正反面点翻转后几乎重合，任何平移都保持过近（点距 10 无法满足）
    s = Sheet(front=[(50, 50)], back=[(50, 51)])  # 翻转 -> (50,51)
    cal = make_cal([0], [0])
    res = solve([s], cal, 100, 100, 10)
    assert not res.feasible
    assert res.best_violation_count is not None and res.best_violation_count >= 1
    assert res.sample_violations
    v = res.sample_violations[0]
    assert v.required == 10
    assert brute_force_feasible([s], cal, 100, 100, 10) == []


def test_boundary_inclusive():
    # 背面点翻转后位于右上角，平移 0 且零误差时恰好在边界上，必须允许
    s = Sheet(front=[], back=[(0, 100)])  # 翻转 -> (100,100)
    cal = make_cal([0, -1], [0])
    res = solve([s], cal, 100, 100, 1)
    assert res.feasible
    bf = brute_force_feasible([s], cal, 100, 100, 1)
    assert (res.tx, res.ty) in bf
    assert (0, 0) in bf  # 含边界：零偏移零误差时不得误判越界


def test_continuous_error_range_shrinks_solution():
    # 连续误差 ±2：边界约束会排除掉把背面点推到边上的候选
    s = Sheet(front=[], back=[(0, 100)])  # 翻转 -> (100,100)
    cal = Calibration([0, -5], [0], -2, 2, 0, 0)
    res = solve([s], cal, 100, 100, 1)
    assert res.feasible
    assert res.tx == -5  # tx=0 时 +2 误差会越界 x=102
    bf = brute_force_feasible([s], cal, 100, 100, 1)
    assert (res.tx, res.ty) in bf


def test_batch_shared_translation():
    # 两张纸：各自可行域不同，必须取共同平移
    s1 = Sheet(front=[(10, 10)], back=[(90, 90)])   # 翻转 (10,90)
    s2 = Sheet(front=[(90, 10)], back=[(10, 90)])   # 翻转 (90,90)
    cal = make_cal(list(range(-10, 11)), list(range(-10, 11)))
    res = solve([s1, s2], cal, 100, 100, 8)
    assert res.feasible
    bf = brute_force_feasible([s1, s2], cal, 100, 100, 8)
    assert (res.tx, res.ty) in bf


def test_random_cross_check():
    rng = random.Random(20261127)
    for trial in range(60):
        width, height = rng.randint(40, 120), rng.randint(40, 120)
        n_sheets = rng.randint(1, 3)
        sheets = []
        for _ in range(n_sheets):
            nf = rng.randint(0, 8)
            nb = rng.randint(1, 8)
            front = rng.sample(
                [(x, y) for x in range(0, width, 4) for y in range(0, height, 4)],
                min(nf, (width // 4) * (height // 4)),
            )
            back = rng.sample(
                [(x, y) for x in range(0, width, 4) for y in range(0, height, 4)],
                min(nb, (width // 4) * (height // 4)),
            )
            sheets.append(Sheet(front=front, back=back))
        ox = sorted(rng.sample(range(-15, 16), rng.randint(1, 9)))
        oy = sorted(rng.sample(range(-15, 16), rng.randint(1, 9)))
        cal = Calibration(
            ox, oy,
            rng.randint(-2, 0), rng.randint(0, 2),
            rng.randint(-2, 0), rng.randint(0, 2),
        )
        d = rng.randint(1, 12)
        res = solve(sheets, cal, width, height, d)
        bf = brute_force_feasible(sheets, cal, width, height, d)
        if bf:
            assert res.feasible, f"trial {trial}: 漏报可行解"
            assert (res.tx, res.ty) in bf, f"trial {trial}: 返回了不可行平移"
        else:
            assert not res.feasible, f"trial {trial}: 误报可行"


def test_validation_limits():
    s = Sheet(front=[(0, 0)] * 1201, back=[])
    cal = make_cal([0], [0])
    with pytest.raises(SolverError):
        solve([s], cal, 100, 100, 1)
    with pytest.raises(SolverError):
        solve([], cal, 100, 100, 1)
    with pytest.raises(SolverError):
        solve([Sheet([], [])], make_cal(list(range(42)), [0]), 100, 100, 1)
    with pytest.raises(SolverError):
        solve([Sheet([], [(1, 1)])], make_cal([0], [0]), 0, 100, 1)


def test_zero_distance_only_bounds_matter():
    s = Sheet(front=[(50, 50)], back=[(50, 50)])
    cal = make_cal([0], [0])
    res = solve([s], cal, 100, 100, 0)
    assert res.feasible


def test_flip_geometry():
    # 背面 (bx, by) -> (W-bx, by)
    s = Sheet(front=[], back=[(20, 30), (80, 70)])
    res = solve([s], make_cal([0], [0]), 100, 90, 1)
    assert res.back_flipped[0] == [(80, 30), (20, 70)]


def test_asymmetric_residual():
    # 非对称残差 [1,3]：边界与点距都按闭区间端点取最坏，与暴力一致
    s = Sheet(front=[(30, 30)], back=[(70, 70)])  # 翻转 (30,70)
    cal = Calibration([0, 5], [0, 5], 1, 3, -3, 1)
    res = solve([s], cal, 100, 100, 6)
    bf = brute_force_feasible([s], cal, 100, 100, 6)
    if bf:
        assert res.feasible and (res.tx, res.ty) in bf
    else:
        assert not res.feasible


def test_max_41_offsets_accepted():
    cal = make_cal(list(range(-20, 21)), list(range(-20, 21)))
    assert len(cal.offsets_x) == 41
    s = Sheet(front=[(50, 10)], back=[(50, 90)])
    res = solve([s], cal, 100, 100, 5)
    assert res.candidate_count == 41 * 41
    assert res.feasible


def test_back_side_must_have_dots():
    # 背面无点时无平移对象，由上层校验拦截；求解器对空背面给边界可行但无名义点
    s = Sheet(front=[(10, 10)], back=[])
    res = solve([s], make_cal([0], [0]), 100, 100, 1)
    assert res.back_nominal == [[]]


def test_integer_units_no_float():
    # 全整数输入，返回平移与名义点均为 int
    s = Sheet(front=[(12, 34)], back=[(88, 66)])
    res = solve([s], make_cal([-3, 0, 3], [-3, 0, 3], -1, 1, -1, 1),
                100, 100, 7)
    if res.feasible:
        assert isinstance(res.tx, int) and isinstance(res.ty, int)
        assert all(isinstance(c, int) for pt in res.back_nominal[0] for c in pt)
