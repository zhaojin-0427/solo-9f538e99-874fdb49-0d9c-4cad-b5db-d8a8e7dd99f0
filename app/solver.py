"""
压印排版整数求解器（纯整数判据，单位：0.1 毫米）。

坐标约定
--------
正面坐标系原点在纸张左上角，x 轴向右、y 轴向下，所有坐标均为整数。
背面点稿按“左右翻转”映射到正面坐标::

    fx = W - bx
    fy = by

其中 W 为纸张宽度。随后对整批所有张、所有背面点施加同一个整数平移
(tx, ty)。

校准（calibration）语义
-----------------------
每条机台校准对 x / y 两轴分别给出：

* ``offsets``：最多 41 个整数偏移候选（走纸机构可选用的调整档）；
* ``error_lo`` / ``error_hi``：围绕**任意一档**的连续（残差）误差范围，
  整数端点（单位 0.1 mm），区间闭，两轴残差相互独立。

求解从 offsets_x × offsets_y（最多 41×41=1681 个格点）中挑选一个整数平移
(tx, ty)。**选定某档即锁定该档**，随后实际走纸误差为
``ex ∈ [error_lo_x, error_hi_x]``、``ey ∈ [error_lo_y, error_hi_y]``，
与所选档的数值无关。鲁棒约束对这两个闭区间内的任意 (ex, ey) 都须成立。

约束
----
对每张纸的每个背面名义点 p = (fx, fy)（已翻转），实际落点为
p + (tx, ty) + (ex, ey)：

1. 纸张范围（含边界）：0 ≤ x ≤ W，0 ≤ y ≤ H，对任意残差 ex、ey；
2. 最小点距：与同张正面每个点 q 的直线距离（最坏残差下）不小于 d。

点距的精确鲁棒判据
------------------
固定候选 (tx, ty) 与点对 (q, p)，相对偏差 (X, Y) = (q-p) - (tx,ty) - (ex,ey)
在一个轴对齐整数矩形内：

    X ∈ [dx-tx-hi_x, dx-tx-lo_x]，Y ∈ [dy-ty-hi_y, dy-ty-lo_y]

要求矩形内**每个**点都满足 X²+Y² ≥ d²（等号允许）。原点到轴对齐矩形的
最近距离平方为 ``max(0,-X_hi,X_lo)² + max(0,-Y_hi,Y_lo)²``（纯整数），
据此一次判定，避免“两轴最坏值不在同一误差点”的常见错误。

算法复杂度保证（题目要求：不能为每个平移重扫全部点对）
------------------------------------------------------
一次性构建平移格点上的“禁用矩阵”（nx × ny，至多 1681 格）：

* 点稿只扫描一遍：每个背面点通过正面点空间网格桶剪枝取邻近点，
  向量化算出该点相关点对会禁掉哪些 (tx, ty) 格点；
* 选解阶段只对 1681 个格点做布尔查找，任何候选平移都不再重扫点对。

无解时返回诊断：在边界可行格点中取违反点对数最少的候选，
并给出前若干条违反明细（张号、点号、正面点号、最坏最小距离）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Sequence

import numpy as np

MAX_SHEETS = 8
MAX_DOTS_PER_SIDE = 1200
MAX_OFFSETS_PER_AXIS = 41


class SolverError(ValueError):
    """输入数据不满足求解前置条件。"""


@dataclass
class Sheet:
    front: list[tuple[int, int]]
    back: list[tuple[int, int]]  # 背面自身坐标，求解时翻转


@dataclass
class Calibration:
    offsets_x: list[int]
    offsets_y: list[int]
    error_lo_x: int
    error_hi_x: int
    error_lo_y: int
    error_hi_y: int


@dataclass
class Violation:
    sheet_index: int          # 从 0 开始
    back_index: int           # 背面点序号（翻转前点稿中的序号）
    front_index: int          # 正面点序号
    min_distance: int         # 该点对最坏误差下的最小距离（整数，0.1mm）
    required: int             # 下限 d


@dataclass
class SolveResult:
    feasible: bool
    tx: int | None = None
    ty: int | None = None
    # 每面背面点左右翻转后的正面坐标名义点（未加平移），按张给出
    back_flipped: list[list[tuple[int, int]]] = field(default_factory=list)
    # 加平移后的名义点（误差取 0 的名义位置）
    back_nominal: list[list[tuple[int, int]]] = field(default_factory=list)
    front: list[list[tuple[int, int]]] = field(default_factory=list)
    candidate_count: int = 0
    inbound_candidate_count: int = 0
    reason: str | None = None
    best_candidate: tuple[int, int] | None = None
    best_violation_count: int | None = None
    sample_violations: list[Violation] = field(default_factory=list)


def _as_int_array(points: Sequence[tuple[int, int]], name: str) -> np.ndarray:
    if not isinstance(points, (list, tuple)):
        raise SolverError(f"{name} 必须是点列表")
    if len(points) > MAX_DOTS_PER_SIDE:
        raise SolverError(f"{name} 点数 {len(points)} 超过每面 {MAX_DOTS_PER_SIDE} 点上限")
    norm: list[tuple[int, int]] = []
    for pt in points:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise SolverError(f"{name} 含非法点 {pt!r}，必须是 [x, y]")
        x, y = pt
        if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, int) or not isinstance(y, int):
            raise SolverError(f"{name} 含非整数坐标 {pt!r}")
        norm.append((x, y))
    if len(set(norm)) != len(norm):
        raise SolverError(f"{name} 存在重复点")
    if not norm:
        return np.empty((0, 2), dtype=np.int64)
    arr = np.asarray(norm, dtype=np.int64)
    if np.any(arr < 0):
        raise SolverError(f"{name} 存在负坐标")
    return arr


def validate_calibration(cal: Calibration) -> tuple[np.ndarray, np.ndarray]:
    ox = np.asarray(sorted(set(cal.offsets_x)), dtype=np.int64)
    oy = np.asarray(sorted(set(cal.offsets_y)), dtype=np.int64)
    if ox.size == 0 or oy.size == 0:
        raise SolverError("校准的各轴偏移不能为空")
    if ox.size > MAX_OFFSETS_PER_AXIS or oy.size > MAX_OFFSETS_PER_AXIS:
        raise SolverError(
            f"每轴偏移至多 {MAX_OFFSETS_PER_AXIS} 个：x={ox.size}, y={oy.size}"
        )
    if cal.error_lo_x > cal.error_hi_x or cal.error_lo_y > cal.error_hi_y:
        raise SolverError("校准连续误差范围下界不得大于上界")
    return ox, oy


def solve(
    sheets: Sequence[Sheet],
    cal: Calibration,
    width: int,
    height: int,
    min_distance: int,
) -> SolveResult:
    """求解整批双面点稿的统一整数平移。全部数值为整数（0.1 mm 单位）。"""
    if not 1 <= len(sheets) <= MAX_SHEETS:
        raise SolverError(f"张数必须在 1..{MAX_SHEETS} 之间")
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        raise SolverError("纸张宽高必须为正整数（0.1mm 单位）")
    if isinstance(min_distance, bool) or not isinstance(min_distance, int) or min_distance < 0:
        raise SolverError("最小点距必须为非负整数（0.1mm 单位）")

    ox, oy = validate_calibration(cal)
    nx, ny = ox.size, oy.size
    lo_x, hi_x = int(cal.error_lo_x), int(cal.error_hi_x)
    lo_y, hi_y = int(cal.error_lo_y), int(cal.error_hi_y)

    front_arrs: list[np.ndarray] = []
    back_flip_arrs: list[np.ndarray] = []
    back_flip_lists: list[list[tuple[int, int]]] = []
    front_lists: list[list[tuple[int, int]]] = []

    for si, sheet in enumerate(sheets):
        f = _as_int_array(sheet.front, f"第{si + 1}张正面")
        b = _as_int_array(sheet.back, f"第{si + 1}张背面")
        if f.size and (f[:, 0].max() > width or f[:, 1].max() > height):
            raise SolverError(f"第{si + 1}张正面存在纸张范围外的点")
        if b.size and (b[:, 0].max() > width or b[:, 1].max() > height):
            raise SolverError(f"第{si + 1}张背面原稿存在纸张范围外的点")
        bf = b.copy()
        if bf.size:
            bf[:, 0] = width - bf[:, 0]  # 左右翻转到正面坐标
        front_arrs.append(f)
        back_flip_arrs.append(bf)
        front_lists.append([(int(x), int(y)) for x, y in f.tolist()])
        back_flip_lists.append([(int(x), int(y)) for x, y in bf.tolist()])

    all_back = [tuple(p) for arr in back_flip_arrs for p in arr.tolist()]
    min_bx = min((p[0] for p in all_back), default=0)
    max_bx = max((p[0] for p in all_back), default=0)
    min_by = min((p[1] for p in all_back), default=0)
    max_by = max((p[1] for p in all_back), default=0)

    result = SolveResult(
        feasible=False,
        back_flipped=back_flip_lists,
        front=front_lists,
        candidate_count=nx * ny,
    )

    # 每候选档下“实际偏移 = 候选平移 ox[i] + 连续残差 ex∈[lo_x,hi_x]”的端点
    # （边界判定用总偏移；点距判定在下方逐轴分别减 tx 与残差）
    actual_x_lo = ox + lo_x
    actual_x_hi = ox + hi_x
    actual_y_lo = oy + lo_y
    actual_y_hi = oy + hi_y

    # ---- 纸张边界（含边界、该档连续残差任意取值）的逐候选可行性 ----
    # 实际点 x = px + ox[i] + ex，ex ∈ [lo_x, hi_x] 闭区间恒在 [0, W]：
    #   左端最坏 min_px + ox[i] + lo_x ≥ 0
    #   右端最坏 max_px + ox[i] + hi_x ≤ W
    x_ok_lo = (min_bx + actual_x_lo) >= 0
    x_ok_hi = (max_bx + actual_x_hi) <= width
    x_inbound = x_ok_lo & x_ok_hi                       # (nx,)
    y_ok_lo = (min_by + actual_y_lo) >= 0
    y_ok_hi = (max_by + actual_y_hi) <= height
    y_inbound = y_ok_lo & y_ok_hi                       # (ny,)
    inbound = np.logical_and(x_inbound[:, None], y_inbound[None, :])
    result.inbound_candidate_count = int(inbound.sum())
    if result.inbound_candidate_count == 0:
        result.reason = (
            "纸张边界约束无解：不存在任何校准偏移档，使该档连续误差范围内"
            "背面点始终保持在纸张内（含边界）。"
            f"x 向可行候选={[int(v) for v, ok in zip(ox, x_inbound) if ok]}，"
            f"y 向可行候选={[int(v) for v, ok in zip(oy, y_inbound) if ok]}"
        )
        result.best_violation_count = -1
        return result

    # ---- 一次性构建平移格点禁用矩阵与违反计数矩阵 ----
    # 模型：候选平移 (tx,ty)=(ox[i], oy[j]) 选定后即锁定该档；连续残差
    # ex ∈ [lo_x, hi_x]、ey ∈ [lo_y, hi_y] 与候选值无关、两轴相互独立。
    # 点距用矩形到原点的最近距离平方精确判定（见下方公式）。
    forbidden = np.zeros((nx, ny), dtype=bool)
    violation_count = np.zeros((nx, ny), dtype=np.int64)
    d2 = min_distance * min_distance

    # 网格桶剪枝半径：实际偏差 = 名义差 - (候选平移 + 残差)。点对可能冲突
    # 要求名义差与“平移+残差”和集的距离能进入 d 以内，故各轴取
    # reach = d + max|S|，S 为该轴全部候选与残差的和集。
    def _reach(offsets: np.ndarray, lo: int, hi: int) -> int:
        vals = np.asarray(
            sorted({int(t) + e for t in offsets.tolist()
                    for e in range(lo, hi + 1)}),
            dtype=np.int64,
        )
        return min_distance + int(
            np.maximum(np.abs(vals.min()), np.abs(vals.max()))
        )

    reach_x = _reach(ox, lo_x, hi_x)
    reach_y = _reach(oy, lo_y, hi_y)
    cell_x = reach_x + 1
    cell_y = reach_y + 1

    for f, bf in zip(front_arrs, back_flip_arrs):
        if f.size == 0 or bf.size == 0 or min_distance == 0:
            continue
        # 正面点二维网格桶（桶号 (x//cell_x, y//cell_y)），保留点号
        grid: dict[tuple[int, int], list[int]] = {}
        for idx in range(f.shape[0]):
            key = (int(f[idx, 0]) // cell_x, int(f[idx, 1]) // cell_y)
            grid.setdefault(key, []).append(idx)

        # 收集该张所有（背面点, 双轴邻近正面点）候选对，一次性向量化
        pair_back: list[int] = []
        pair_front: list[int] = []
        for bi in range(bf.shape[0]):
            px, py = int(bf[bi, 0]), int(bf[bi, 1])
            kx_lo, kx_hi = (px - reach_x) // cell_x, (px + reach_x) // cell_x
            ky_lo, ky_hi = (py - reach_y) // cell_y, (py + reach_y) // cell_y
            nearby: list[int] = []
            for kx in range(kx_lo, kx_hi + 1):
                for ky in range(ky_lo, ky_hi + 1):
                    bucket = grid.get((kx, ky))
                    if bucket:
                        nearby.extend(bucket)
            if nearby:
                pair_back.append(np.full(len(nearby), bi, dtype=np.int64))
                pair_front.append(np.asarray(nearby, dtype=np.int64))
        if not pair_back:
            continue
        pb = np.concatenate(pair_back)          # (P,)
        pf = np.concatenate(pair_front)         # (P,)
        dx = f[pf, 0] - bf[pb, 0]                # (P,)
        dy = f[pf, 1] - bf[pb, 1]

        # 精确鲁棒判据（矩形到原点最近距离平方，纯整数）：
        #   X = dx - tx - ex, ex ∈ [lo_x, hi_x]
        #   Y = dy - ty - ey, ey ∈ [lo_y, hi_y]
        # numpy 2.x 的 np.maximum 仅两输入（第三参是 out），三取最大需嵌套
        x_lo = dx[:, None] - ox[None, :] - hi_x
        x_hi = dx[:, None] - ox[None, :] - lo_x
        near_x2 = np.maximum(np.maximum(0, -x_hi), x_lo) ** 2     # (P, nx)
        y_lo = dy[:, None] - oy[None, :] - hi_y
        y_hi = dy[:, None] - oy[None, :] - lo_y
        near_y2 = np.maximum(np.maximum(0, -y_hi), y_lo) ** 2     # (P, ny)

        # 外盒快速放行：某轴最近贡献已 ≥ d²，该点对在该候选轴上必然安全
        x_tight = near_x2 < d2                  # (P, nx)
        y_tight = near_y2 < d2                  # (P, ny)

        # 分块（按候选 tx）累积，避免一次性开出 P×nx×ny 大数组
        for xi in range(nx):
            cols = np.flatnonzero(x_tight[:, xi])
            if cols.size == 0:
                continue
            sub_y_tight = y_tight[cols, :]                  # (K, ny)
            cand_y = np.flatnonzero(sub_y_tight.any(axis=0))
            if cand_y.size == 0:
                continue
            nx2 = near_x2[cols, xi]                         # (K,)
            ny2 = near_y2[np.ix_(cols, cand_y)]             # (K, T)
            too_close = (nx2[:, None] + ny2) < d2           # (K, T)
            pair_hits = too_close.sum(axis=0)               # (T,)
            hit_mask = pair_hits > 0
            hit_idx = cand_y[hit_mask]
            forbidden[xi, hit_idx] = True
            violation_count[xi, hit_idx] += pair_hits[hit_mask]

    # ---- 在边界可行格点中挑选未禁用者 ----
    free = inbound & ~forbidden
    if np.any(free):
        i, j = np.argwhere(free)[0]
        tx, ty = int(ox[i]), int(oy[j])
        result.feasible = True
        result.tx, result.ty = tx, ty
        result.back_nominal = [
            [(x + tx, y + ty) for x, y in arr] for arr in back_flip_lists
        ]
        return result

    # ---- 无解诊断：边界可行格点中违反点对数最少者 ----
    masked = np.where(inbound, violation_count, np.iinfo(np.int64).max)
    bi, bj = np.unravel_index(np.argmin(masked), masked.shape)
    result.best_candidate = (int(ox[bi]), int(oy[bj]))
    result.best_violation_count = int(violation_count[bi, bj])
    tx, ty = result.best_candidate

    # 该候选的连续残差区间（与候选平移独立）
    sample: list[Violation] = []
    for si, (f, bf) in enumerate(zip(front_arrs, back_flip_arrs)):
        for bpi in range(bf.shape[0]):
            px = int(bf[bpi, 0]) + tx
            py = int(bf[bpi, 1]) + ty
            for fpi in range(f.shape[0]):
                qx, qy = int(f[fpi, 0]), int(f[fpi, 1])
                # 相对偏差矩形 X=(qx-px)-ex, ex∈[lo_x,hi_x]；Y 同理
                xl = qx - px - hi_x
                xh = qx - px - lo_x
                yl = qy - py - hi_y
                yh = qy - py - lo_y
                nx2v = max(0, -xh, xl) ** 2
                ny2v = max(0, -yh, yl) ** 2
                dist2 = nx2v + ny2v            # 原点到矩形的最近距离平方
                if dist2 < d2:
                    sample.append(
                        Violation(
                            sheet_index=si,
                            back_index=bpi,
                            front_index=fpi,
                            min_distance=math.isqrt(dist2),
                            required=min_distance,
                        )
                    )
                    if len(sample) >= 10:
                        break
            if len(sample) >= 10:
                break
        if len(sample) >= 10:
            break
    result.sample_violations = sample
    result.reason = (
        f"全部 {nx * ny} 个校准平移组合中，纸张边界可行的 "
        f"{result.inbound_candidate_count} 个均无法同时满足最小点距；"
        f"最接近可行的候选平移=({result.best_candidate[0]}, "
        f"{result.best_candidate[1]})，仍有 {result.best_violation_count} "
        "个（张, 背面点, 正面点）点对在最坏走纸误差下距离不足"
    )
    return result
