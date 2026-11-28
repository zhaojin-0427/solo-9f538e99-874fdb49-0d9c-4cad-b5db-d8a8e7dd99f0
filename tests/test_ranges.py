"""区间运算单测：验证“只在区间块上运算、不枚举册号”的核心算法。"""
from __future__ import annotations

import pytest

from app import ranges
from app.ranges import RangeError


def test_merge_touching_and_overlap():
    assert ranges.merge([(1, 3), (4, 5), (10, 12), (11, 20)]) == [(1, 5), (10, 20)]
    assert ranges.merge([]) == []


def test_normalize_rejects_bad_inputs():
    with pytest.raises(RangeError):
        ranges.normalize(True, 3)
    with pytest.raises(RangeError):
        ranges.normalize(0, 3)
    with pytest.raises(RangeError):
        ranges.normalize(5, 2)


def test_subtract():
    assert ranges.subtract((1, 10), [(3, 5), (8, 8)]) == [(1, 2), (6, 7), (9, 10)]
    assert ranges.subtract((1, 10), [(1, 10)]) == []
    assert ranges.subtract((1, 10), []) == [(1, 10)]
    # 挖区间完全在外
    assert ranges.subtract((1, 10), [(20, 30)]) == [(1, 10)]


def test_gaps():
    assert ranges.gaps([(3, 4), (8, 10)], 12) == [(1, 2), (5, 7), (11, 12)]
    assert ranges.gaps([], 3) == [(1, 3)]


def test_first_run_earliest_and_skip_undersized_gaps():
    # 空档：[1,2](2)、[5,7](3)、[11,20](10)；要 5 册，最早够装的是 11..15
    assert ranges.first_run([(3, 4), (8, 10)], 5, 20) == (11, 15)
    # 开头即够装
    assert ranges.first_run([(8, 10)], 5, 20) == (1, 5)
    # 总量够但被切成装不满的零散段 -> None（不得逐段凑数）
    assert ranges.first_run([(2, 2), (4, 4), (6, 6)], 2, 6) is None
    # 超界
    assert ranges.first_run([], 5, 4) is None
    assert ranges.first_run([], 1, 1) == (1, 1)


def test_first_run_validates_size():
    with pytest.raises(RangeError):
        ranges.first_run([], 0, 10)
    with pytest.raises(RangeError):
        ranges.first_run([], True, 10)  # type: ignore[arg-type]


def test_overlap_and_overlap_any():
    assert ranges.overlap((1, 5), (5, 9)) == (5, 5)
    assert ranges.overlap((1, 4), (5, 9)) is None
    assert ranges.overlap_any((1, 10), [(3, 4), (8, 12)]) == (3, 10)
    assert ranges.overlap_any((1, 2), [(5, 9)]) is None


def test_defective_book_intervals_basic():
    # 4 册，每册 3 张：册1=纸1-3, 册2=纸4-6, 册3=纸7-9, 册4=纸10-12
    runs = [(1, 4, 1, 12)]
    assert ranges.defective_book_intervals(runs, [(1, 1)]) == [(1, 1)]
    assert ranges.defective_book_intervals(runs, [(3, 7)]) == [(1, 3)]
    assert ranges.defective_book_intervals(runs, [(12, 12)]) == [(4, 4)]
    # 不相交
    assert ranges.defective_book_intervals(runs, [(13, 20)]) == []
    # 多段报废合并
    assert ranges.defective_book_intervals(runs, [(1, 1), (10, 10)]) == [(1, 1), (4, 4)]


def test_defective_book_intervals_multi_runs():
    # 登记1：册1..2，每册2张 -> 纸1..4；登记2：册3..4 -> 纸5..8
    runs = [(1, 2, 1, 4), (3, 4, 5, 8)]
    # 纸4(册2) 与纸5(册3) -> 废册 [2,3]
    assert ranges.defective_book_intervals(runs, [(4, 5)]) == [(2, 3)]
    assert ranges.sheet_range_for_books(runs, 2, 3) == (3, 6)
    assert ranges.sheet_range_for_books(runs, 1, 4) == (1, 8)


def test_sheet_range_for_books_unknown():
    with pytest.raises(RangeError):
        ranges.sheet_range_for_books([(1, 2, 1, 4)], 9, 10)
