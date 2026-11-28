"""闭区间整数区间运算（册号 / 纸张流水号通用）。

本模块是“不逐册建账、不扫号”约束的落点：所有数量再大（上限可达十万册级
登记、多批累计）也只在**区间块**上做合并、相减与空档定位，运算量只与
区间块的个数有关，与册数 / 张数无关。

区间统一表示为 ``(lo, hi)``，均为含端点的闭区间且 ``1 <= lo <= hi``。
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence

# 一册（或一张）都用正整数流水号，从 1 开始
MIN_SERIAL = 1


class RangeError(ValueError):
    """区间输入不合法。"""


def normalize(lo: int, hi: int, name: str = "区间") -> tuple[int, int]:
    """校验并返回闭区间 (lo, hi)。拒绝 bool/非整数/非正数/倒置。"""
    if isinstance(lo, bool) or isinstance(hi, bool) or not isinstance(lo, int) \
            or not isinstance(hi, int):
        raise RangeError(f"{name}端点必须是整数")
    if lo < MIN_SERIAL or hi < MIN_SERIAL:
        raise RangeError(f"{name}流水号必须从 {MIN_SERIAL} 开始")
    if lo > hi:
        raise RangeError(f"{name}下界 {lo} 不得大于上界 {hi}")
    return lo, hi


def merge(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """把若干闭区间合并为互不相交、按 lo 升序的区间列表。"""
    ordered = sorted(intervals)
    out: list[tuple[int, int]] = []
    for lo, hi in ordered:
        if not out or lo > out[-1][1] + 1:
            out.append((lo, hi))
        elif hi > out[-1][1]:
            out[-1] = (out[-1][0], hi)
    return out


def intersects(a: tuple[int, int], b: tuple[int, int]) -> bool:
    """两个闭区间是否相交（含端点相接）。"""
    return not (a[1] < b[0] or b[1] < a[0])


def overlap(a: tuple[int, int], b: tuple[int, int]) -> tuple[int, int] | None:
    """返回两区间交集，无交集返回 None。"""
    lo, hi = max(a[0], b[0]), min(a[1], b[1])
    return (lo, hi) if lo <= hi else None


def overlap_any(interval: tuple[int, int],
                intervals: Sequence[tuple[int, int]]) -> tuple[int, int] | None:
    """返回 ``interval`` 与任一区间的首个交集（合并各交集为一段），无则 None。"""
    hits = [ov for iv in intervals
            if (ov := overlap(interval, iv)) is not None]
    if not hits:
        return None
    return min(h[0] for h in hits), max(h[1] for h in hits)


def subtract(interval: tuple[int, int],
             cuts: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """从 ``interval`` 中挖掉 ``cuts``（已合并或未合并均可），返回剩余区间。"""
    lo, hi = normalize(*interval, name="被减区间")
    remain: list[tuple[int, int]] = []
    cursor = lo
    for c_lo, c_hi in merge(cuts):
        if c_hi < cursor:
            continue
        if c_lo > hi:
            break
        if c_lo > cursor:
            remain.append((cursor, min(c_lo - 1, hi)))
        cursor = max(cursor, c_hi + 1)
        if cursor > hi:
            break
    if cursor <= hi:
        remain.append((cursor, hi))
    return remain


def gaps(unavailable: Sequence[tuple[int, int]], bound: int) -> list[tuple[int, int]]:
    """返回 1..bound 内不在任何不可用区间中的全部可用空档（合并后升序）。"""
    if bound < MIN_SERIAL:
        return []
    return subtract((MIN_SERIAL, bound), unavailable)


def first_run(unavailable: Sequence[tuple[int, int]], size: int,
              bound: int) -> tuple[int, int] | None:
    """在 1..bound 中找**最早**的一段长度恰为 ``size`` 的连续可用号。

    只在合并后的不可用块之间走一遍，用空档长度做算术判断，从不枚举册号、
    也不会逐段检视装不满 ``size`` 的零散号段（空档长度不足即整体跳过）。
    找不到返回 None。
    """
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise RangeError("箱型册数必须是正整数")
    if bound < MIN_SERIAL:
        return None
    cursor = MIN_SERIAL
    for lo, hi in merge(unavailable):
        if lo > bound:
            break
        gap_hi = min(lo - 1, bound)
        if gap_hi - cursor + 1 >= size:
            return cursor, cursor + size - 1
        cursor = max(cursor, hi + 1)
        if cursor > bound:
            return None
    if bound - cursor + 1 >= size:
        return cursor, cursor + size - 1
    return None


# 印量登记行：(册号lo, 册号hi, 纸张lo, 纸张hi)
PrintRunRow = tuple[int, int, int, int]


def defective_book_intervals(
    runs: Sequence[PrintRunRow],
    scrap_sheet_intervals: Sequence[tuple[int, int]],
) -> list[tuple[int, int]]:
    """由纸张报废区间求**废册的册号区间**（合并后升序）。

    每个印量登记内册号与纸张号都是连续对齐的：该登记第 k 册
    （册号 book_lo+k）占用纸张 ``sheet_lo + k*sheet_count`` 起的
    ``sheet_count`` 张。这里直接用区间端点换算，不逐册扫描。
    """
    scraps = merge(scrap_sheet_intervals)
    if not scraps:
        return []
    hit_book_intervals: list[tuple[int, int]] = []
    for book_lo, book_hi, sheet_lo, sheet_hi in runs:
        sheet_count = (sheet_hi - sheet_lo + 1) // (book_hi - book_lo + 1)
        for sc_lo, sc_hi in scraps:
            ov = overlap((sheet_lo, sheet_hi), (sc_lo, sc_hi))
            if ov is None:
                continue
            # 受影响张在本登记内的偏移（含端点）-> 对应册偏移
            first_book = book_lo + (ov[0] - sheet_lo) // sheet_count
            last_book = book_lo + (ov[1] - sheet_lo) // sheet_count
            hit_book_intervals.append((first_book, min(last_book, book_hi)))
    return merge(hit_book_intervals)


def sheet_range_for_books(runs: Sequence[PrintRunRow],
                          book_lo: int, book_hi: int) -> tuple[int, int]:
    """把一段连续册号（可能跨印量登记）换算为纸张流水号闭区间。"""
    target = (book_lo, book_hi)
    found_lo = found_hi = None
    for b_lo, b_hi, s_lo, s_hi in runs:
        ov = overlap((b_lo, b_hi), target)
        if ov is None:
            continue
        sheet_count = (s_hi - s_lo + 1) // (b_hi - b_lo + 1)
        part_lo = s_lo + (ov[0] - b_lo) * sheet_count
        part_hi = s_lo + (ov[1] - b_lo) * sheet_count + sheet_count - 1
        found_lo = part_lo if found_lo is None else min(found_lo, part_lo)
        found_hi = part_hi if found_hi is None else max(found_hi, part_hi)
    if found_lo is None:
        raise RangeError(f"册号 {book_lo}-{book_hi} 不属于任何印量登记")
    return found_lo, found_hi
