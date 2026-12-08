"""加权保序回归（isotonic regression）拟合库容曲线。

输入按水位升序排列的测点，要求：
  1. 拟合库容随水位不降（非降）；
  2. 核定点（approved=True）的拟合值必须严格等于实测值；
  3. 在满足 1、2 的前提下，最小化加权平方误差之和
        sum_i weight_i * (fit_i - measured_i)^2。

实现思路
--------
核定点把整条水位序列切成若干自由区间（首段/中间段/尾段）。
若相邻核定点实测值下降，则锚点本身矛盾，无解，抛出 :class:`AnchorConflict`。
每个自由区间在上下界约束下做加权 PAVA（Pool Adjacent Violators Algorithm）：

* 中间自由区间被左右两个锚点夹住，块均值须落在 [L, R] 内；
* 首段只有上界，尾段只有下界；完全没有锚点时无界。

带盒约束 [L, R] 的加权 PAVA 是标准结果：先按普通加权 PAVA 合并块，
再把越界的前缀块钳到 L、越界的后缀块钳到 R，等价于在
``L <= theta_1 <= ... <= theta_k <= R`` 上的加权最小二乘投影。

块均值的比较一律用整数交叉相乘（``a/b < c/d  <=> a*d < c*b``），
避免浮点舍入导致的合并判断不一致；最终落库值才转为 float。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

INF = float("inf")


class AnchorConflict(ValueError):
    """核定点之间相互矛盾（实测库容随核定水位下降），整批数据不可用。"""


@dataclass(slots=True)
class LevelPoint:
    level: int          # 水位，整数厘米
    measured: int       # 实测库容，非负整数立方米
    weight: int         # 正整数权重
    approved: bool      # 是否核定点（锚点）


@dataclass(slots=True)
class FitPoint:
    level: int
    measured: int
    weight: int
    approved: bool
    fitted: float


@dataclass(slots=True)
class _Block:
    """PAVA 中的一个合并块。统计量全部用整数保存，均值按需精确比较。"""

    indices: list[int]
    sum_wy: int          # sum(weight * measured)
    sum_w: int           # sum(weight)
    clamped: float | None = None   # 被钳制后取常量值；None 表示取块均值

    @property
    def mean_num(self) -> int:
        return self.sum_wy

    @property
    def mean_den(self) -> int:
        return self.sum_w

    def value(self) -> float:
        if self.clamped is not None:
            return self.clamped
        return self.sum_wy / self.sum_w


def _mean_lt(num_a: int, den_a: int, num_b: int, den_b: int) -> bool:
    """精确判断 num_a/den_a < num_b/den_b（分母均为正整数）。"""
    return num_a * den_b < num_b * den_a


def _clamp_pava(values: list[tuple[int, int, int]],
                lower: float, upper: float) -> list[float]:
    """带盒约束 ``lower <= theta_1 <= ... <= theta_k <= upper`` 的加权 PAVA。

    入参 ``values`` 为自由区间内的 ``(measured, weight, 原序列下标)``，
    已按水位升序。返回与入参同序的拟合值。

    步骤：先跑普通加权 PAVA（仅在严格下降时合并，均值用整数交叉相乘精确
    比较），再把越下界的前缀块整体钳到 ``lower``、越上界的后缀块钳到
    ``upper``。这是到单调锥与盒约束交集投影的标准做法。
    """
    blocks: deque[_Block] = deque()
    for measured, weight, origin in values:
        blk = _Block(indices=[origin], sum_wy=weight * measured, sum_w=weight)
        blocks.append(blk)
        while len(blocks) >= 2:
            a, b = blocks[-2], blocks[-1]
            if _mean_lt(b.mean_num, b.mean_den, a.mean_num, a.mean_den):
                a.indices.extend(b.indices)
                a.sum_wy += b.sum_wy
                a.sum_w += b.sum_w
                blocks.pop()
            else:
                break

    if lower != -INF:
        prefix: list[int] = []
        swy = sw = 0
        while blocks and blocks[0].sum_wy < lower * blocks[0].sum_w:
            b = blocks.popleft()
            prefix.extend(b.indices)
            swy += b.sum_wy
            sw += b.sum_w
        if prefix:
            blocks.appendleft(_Block(indices=prefix, sum_wy=swy, sum_w=sw,
                                     clamped=float(lower)))
    if upper != INF:
        suffix: list[int] = []
        swy = sw = 0
        while blocks and blocks[-1].sum_wy > upper * blocks[-1].sum_w:
            b = blocks.pop()
            suffix = b.indices + suffix
            swy += b.sum_wy
            sw += b.sum_w
        if suffix:
            blocks.append(_Block(indices=suffix, sum_wy=swy, sum_w=sw,
                                 clamped=float(upper)))

    result: dict[int, float] = {}
    for blk in blocks:
        val = blk.value()
        for i in blk.indices:
            result[i] = val
    return [result[origin] for _, _, origin in values]


def fit_curve(points: list[LevelPoint]) -> list[FitPoint]:
    """拟合一整条库容曲线。

    :raises AnchorConflict: 核定点实测值随水位下降，约束无解。
    """
    n = len(points)
    if n < 2:
        raise ValueError("至少需要两个测点")
    # 调用方负责保证水位互异且已升序，这里做防御性检查。
    for k in range(1, n):
        if points[k].level <= points[k - 1].level:
            raise ValueError("水位必须互异且按升序排列")

    anchor_idx = [k for k, p in enumerate(points) if p.approved]

    # 锚点矛盾检查：核定实测值必须随水位非降。
    for a, b in zip(anchor_idx, anchor_idx[1:]):
        if points[b].measured < points[a].measured:
            raise AnchorConflict(
                f"核定点水位 {points[a].level}cm 库容 {points[a].measured} "
                f"高于水位 {points[b].level}cm 库容 {points[b].measured}，"
                "核定值随水位下降，曲线约束无解"
            )

    fitted = [0.0] * n
    for k in anchor_idx:
        fitted[k] = float(points[k].measured)

    if not anchor_idx:
        regions = [((0, n - 1), -INF, INF)]
    else:
        regions = []
        first = anchor_idx[0]
        if first > 0:
            # 首段：只有上界（第一个锚点值），库容本身非负。
            regions.append(((0, first - 1), 0.0, float(points[first].measured)))
        for a, b in zip(anchor_idx, anchor_idx[1:]):
            if b - a > 1:
                regions.append((
                    (a + 1, b - 1),
                    float(points[a].measured),
                    float(points[b].measured),
                ))
        last = anchor_idx[-1]
        if last < n - 1:
            # 尾段：只有下界（最后一个锚点值）。
            regions.append(((last + 1, n - 1),
                            float(points[last].measured), INF))

    # 每个自由区间独立做带界 PAVA，块不可能越过核定锚点合并。
    for (lo, hi), lower, upper in regions:
        vals = _clamp_pava(
            [(points[i].measured, points[i].weight, i)
             for i in range(lo, hi + 1)],
            lower,
            upper,
        )
        for i, v in enumerate(vals):
            fitted[lo + i] = v

    return [
        FitPoint(
            level=p.level,
            measured=p.measured,
            weight=p.weight,
            approved=p.approved,
            fitted=fitted[k],
        )
        for k, p in enumerate(points)
    ]


def changed_segments(old: list[FitPoint], new: list[FitPoint]) -> list[dict]:
    """列出至少一端拟合值发生变化的相邻水位段。

    两版测点集合相同（水位固定），按未舍入的 float 值逐点比较；
    仅当段左端或右端拟合值变化时才输出该段。
    """
    assert len(old) == len(new)
    changed = [old[k].fitted != new[k].fitted for k in range(len(old))]
    out: list[dict] = []
    for k in range(len(old) - 1):
        if changed[k] or changed[k + 1]:
            out.append({
                "level_from": old[k].level,
                "level_to": old[k + 1].level,
                "fitted_from_before": old[k].fitted,
                "fitted_to_before": old[k + 1].fitted,
                "fitted_from_after": new[k].fitted,
                "fitted_to_after": new[k + 1].fitted,
            })
    return out
