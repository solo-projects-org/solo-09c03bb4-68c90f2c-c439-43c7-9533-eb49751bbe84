"""拟合算法单元测试。

覆盖：
* 手算 PAVA 用例（无锚点 / 全锚点 / 混合锚点 / 钳制）；
* 核定矛盾抛 AnchorConflict；
* KKT 条件独立校验（块均值条件 + 单调性 + 锚点相等）；
* 小规模随机用例与全分区枚举暴力最优解对照；
* 变更段回执按未舍入值比较。
"""

from __future__ import annotations

import itertools
import random

import pytest

from app.fitting import (
    AnchorConflict,
    FitPoint,
    LevelPoint,
    changed_segments,
    fit_curve,
)


def pts(spec):
    """spec: [(level, measured, weight, approved), ...]，水位升序。"""
    return [LevelPoint(*s) for s in spec]


def test_plain_pava_hand_calc():
    # 数据 [1,3,2,5] 权重均 1：1|{3,2}=2.5|5，单调不下降
    out = fit_curve(pts([
        (10, 1, 1, False),
        (20, 3, 1, False),
        (30, 2, 1, False),
        (40, 5, 1, False),
    ]))
    vals = [f.fitted for f in out]
    assert vals == [1.0, 2.5, 2.5, 5.0]


def test_weighted_pava_hand_calc():
    # [y=0,w=1], [y=10,w=3], [y=2,w=1]：后两块合并均值 (30+2)/4 = 8
    out = fit_curve(pts([
        (1, 0, 1, False),
        (2, 10, 3, False),
        (3, 2, 1, False),
    ]))
    vals = [f.fitted for f in out]
    assert vals == pytest.approx([0.0, 8.0, 8.0])


def test_all_approved_uses_measured_and_requires_nondecreasing():
    out = fit_curve(pts([
        (10, 5, 1, True),
        (20, 5, 9, True),   # 相等允许（非降）
        (30, 9, 2, True),
    ]))
    assert [f.fitted for f in out] == [5.0, 5.0, 9.0]

    with pytest.raises(AnchorConflict):
        fit_curve(pts([
            (10, 9, 1, True),
            (20, 5, 1, True),
        ]))


def test_anchor_with_free_region():
    # 锚点 level1=10(=100)、level4=40(=100)，中间自由点只能恒为 100
    out = fit_curve(pts([
        (10, 100, 1, True),
        (20, 120, 1, False),
        (30, 80, 1, False),
        (40, 100, 1, True),
    ]))
    assert [f.fitted for f in out] == [100.0, 100.0, 100.0, 100.0]


def test_prefix_suffix_clamp():
    # 锚点 (20, 10)：前缀实测 100 被上界钳到 10；后缀实测 0 被下界钳到 10
    out = fit_curve(pts([
        (10, 100, 1, False),
        (20, 10, 1, True),
        (30, 0, 1, False),
        (40, 0, 1, False),
    ]))
    vals = [f.fitted for f in out]
    assert vals == [10.0, 10.0, 10.0, 10.0]


def test_prefix_partial_clamp():
    # 锚点 (30, 5)；前缀 [y=4, y=100] w=1：PAVA 得 4 | 100，
    # 100 超过上界 5 被钳到 5，4 保持不变（单调性 4<=5 成立）
    out = fit_curve(pts([
        (10, 4, 1, False),
        (20, 100, 1, False),
        (30, 5, 1, True),
    ]))
    assert [f.fitted for f in out] == [4.0, 5.0, 5.0]


def test_prefix_full_clamp_when_violation():
    # 前缀 [y=100, y=4] 先违反单调性，PAVA 合并为均值 52 > 上界 5，整体钳到 5
    out = fit_curve(pts([
        (10, 100, 1, False),
        (20, 4, 1, False),
        (30, 5, 1, True),
    ]))
    assert [f.fitted for f in out] == [5.0, 5.0, 5.0]


def test_monotone_nondecreasing_always():
    rng = random.Random(42)
    for _ in range(200):
        n = rng.randint(2, 12)
        levels = list(range(0, n * 10, 10))
        spec = []
        for lv in levels:
            spec.append((
                lv,
                rng.randint(0, 50),
                rng.randint(1, 5),
                rng.random() < 0.3,
            ))
        try:
            out = fit_curve(pts(spec))
        except AnchorConflict:
            continue
        vals = [f.fitted for f in out]
        assert all(vals[i] <= vals[i + 1] for i in range(n - 1))
        for p, f in zip(spec, out):
            if p[3]:
                assert f.fitted == float(p[1])
            assert f.fitted >= 0.0
        _assert_kkt(spec, out)


def _assert_kkt(spec, out):
    """独立 KKT 校验。

    核定锚点把序列切成自由区间，每个区间独立求解带盒约束的保序回归。
    先校验锚点拟合值等于实测值，再在每个自由区间内按等值拟合值分块，
    检查块均值条件与上下界钳制的梯度符号。
    """
    n = len(spec)
    vals = [f.fitted for f in out]
    anchors = [i for i, s in enumerate(spec) if s[3]]

    for a in anchors:
        assert vals[a] == float(spec[a][1])

    # 自由区间：(lo, hi, lower, upper)
    regions = []
    if not anchors:
        regions.append((0, n - 1, 0.0, float("inf")))
    else:
        if anchors[0] > 0:
            regions.append((0, anchors[0] - 1, 0.0, float(spec[anchors[0]][1])))
        for a, b in zip(anchors, anchors[1:]):
            if b - a > 1:
                regions.append((a + 1, b - 1,
                                float(spec[a][1]), float(spec[b][1])))
        if anchors[-1] < n - 1:
            regions.append((anchors[-1] + 1, n - 1,
                            float(spec[anchors[-1]][1]), float("inf")))

    for lo, hi, lower, upper in regions:
        start = lo
        for i in range(lo + 1, hi + 2):
            if i == hi + 1 or vals[i] != vals[start]:
                blk_lo, blk_hi, start = start, i - 1, i
                sw = sum(spec[k][2] for k in range(blk_lo, blk_hi + 1))
                swy = sum(spec[k][2] * spec[k][1]
                          for k in range(blk_lo, blk_hi + 1))
                mean = swy / sw
                val = vals[blk_lo]
                at_lower = abs(val - lower) < 1e-9
                at_upper = abs(val - upper) < 1e-9
                if at_lower and at_upper:
                    assert lower == pytest.approx(upper)
                elif at_lower:
                    # 钳在下界：解被“抬上来”，块均值 <= 取值
                    assert mean <= val + 1e-9
                elif at_upper:
                    # 钳在上界：解被“压下去”，块均值 >= 取值
                    assert mean >= val - 1e-9
                else:
                    assert mean == pytest.approx(val, rel=1e-12, abs=1e-9)


def _brute_force_optimal(spec):
    """枚举所有集合分区（n<=6），每块取钳制后的加权均值，返回最小 SSE。"""
    n = len(spec)
    anchors = [i for i, s in enumerate(spec) if s[3]]

    def partitions(indices):
        # 连续分区：在 len-1 个间隙上决定切/不切，共 2**(n-1) 种
        base = list(indices)
        for cuts in range(2 ** max(0, len(base) - 1)):
            part = [[base[0]]]
            for k in range(1, len(base)):
                if cuts & (1 << (k - 1)):
                    part.append([base[k]])
                else:
                    part[-1].append(base[k])
            yield part

    best = float("inf")
    for part in partitions(list(range(n))):
        vals = [0.0] * n
        feasible = True
        for block in part:
            block_anchors = [i for i in block if i in anchors]
            la = max((a for a in anchors if a < block[0]), default=None)
            ra = min((a for a in anchors if a > block[-1]), default=None)
            lower = float(spec[la][1]) if la is not None else 0.0
            upper = float(spec[ra][1]) if ra is not None else float("inf")
            if block_anchors:
                # 含锚点的块必须所有锚点同值，且自由点也被钉在该值
                avals = {float(spec[i][1]) for i in block_anchors}
                if len(avals) != 1:
                    feasible = False
                    break
                v = avals.pop()
                if not (lower - 1e-12 <= v <= upper + 1e-12):
                    feasible = False
                    break
            else:
                sw = sum(spec[i][2] for i in block)
                v = sum(spec[i][2] * spec[i][1] for i in block) / sw
                v = max(lower, min(upper, v))
            for i in block:
                vals[i] = v
        if not feasible:
            continue
        if any(vals[i] > vals[i + 1] + 1e-12 for i in range(n - 1)):
            continue
        sse = sum(spec[i][2] * (vals[i] - spec[i][1]) ** 2 for i in range(n))
        best = min(best, sse)
    return best


def test_matches_brute_force_random():
    rng = random.Random(7)
    for _ in range(150):
        n = rng.randint(2, 6)
        spec = []
        for k in range(n):
            spec.append((
                k * 10,
                rng.randint(0, 20),
                rng.randint(1, 4),
                rng.random() < 0.35,
            ))
        try:
            out = fit_curve(pts(spec))
        except AnchorConflict:
            # 暴力器对矛盾锚点同样找不到可行解
            assert _brute_force_optimal(spec) == float("inf")
            continue
        sse = sum(s[2] * (f.fitted - s[1]) ** 2 for s, f in zip(spec, out))
        assert sse == pytest.approx(_brute_force_optimal(spec), rel=1e-10, abs=1e-9)


def test_changed_segments_unrounded():
    def fp(level, fitted):
        return FitPoint(level, 0, 1, False, fitted)

    old = [fp(0, 1.0), fp(10, 2.0), fp(20, 2.0), fp(30, 5.0)]
    new = [fp(0, 1.0), fp(10, 3.0), fp(20, 2.0), fp(30, 5.0)]
    segs = changed_segments(old, new)
    assert [s["level_to"] for s in segs] == [10, 20]  # 段[0,10]与[10,20]
    # 完全相同 -> 空回执
    assert changed_segments(old, old) == []


def test_large_input_performance():
    # 万级测点应快速完成（纯 Python PAVA 近似线性）
    rng = random.Random(1)
    n = 10_000
    spec = []
    base = 0
    for k in range(n):
        base += rng.randint(0, 3)
        spec.append((k, base + rng.randint(-2, 2), rng.randint(1, 9),
                     k % 500 == 0 and k > 0))
    import time
    t0 = time.perf_counter()
    out = fit_curve(pts(spec))
    elapsed = time.perf_counter() - t0
    assert len(out) == n
    assert elapsed < 3.0
