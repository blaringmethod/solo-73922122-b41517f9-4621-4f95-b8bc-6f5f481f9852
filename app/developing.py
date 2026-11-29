"""冲洗排单的纯计算逻辑（不依赖 Flask / SQLite，方便单测）。

问题模型
--------
每盘（显影盘 / 停显盘）一次只能泡一条试条；一条试条先在显影盘泡
``dev_seconds`` 秒，结束后必须立刻移入停显盘泡 ``stop_seconds`` 秒。
每条试条带两个时限（时刻均从本批开始计整秒）：

- ``earliest``：最早可入显影的时刻；
- ``latest_leave``：最晚须离开停显盘的时刻。

对一条试条，若入显影时刻为 ``t``，则占用：
- 显影盘 [t, t + dev_seconds)
- 停显盘 [t + dev_seconds, t + dev_seconds + stop_seconds)
- 离开停显时刻 t + dev_seconds + stop_seconds <= latest_leave。

排单目标：在不早于「当前秒」、满足各自时限且两盘互不冲突的前提下，
让整批最早结束（makespan 最小）。

算法
----
最多 6 条未入盘试条，直接枚举全部入显影顺序（排列），对每个顺序做
贪心构造：每条试条取「可行的最早入显影时刻」（同时满足时限下界、
两盘占用不与已定时段重叠）。两盘流水车间里，固定顺序下贪心最早放置
不会更差；再从所有顺序的可行方案里选 makespan 最小者，
makespan 相同则按试条编号顺序的 (入盘, 换盘, 离盘) 字典序取一个
确定结果，保证可重复断言。
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import permutations

MAX_STRIPS = 6


@dataclass(frozen=True)
class Strip:
    id: int
    label: str
    dev_seconds: int
    stop_seconds: int
    earliest: int
    latest_leave: int

    @property
    def total_seconds(self) -> int:
        return self.dev_seconds + self.stop_seconds

    def standalone_feasible(self) -> bool:
        """即使两盘完全空闲，自身时限是否就已经排不开。"""
        return self.total_seconds <= self.latest_leave - self.earliest


@dataclass(frozen=True)
class Block:
    """一个盘上已固定的占用区间 [start, end)。"""
    start: int
    end: int


@dataclass(frozen=True)
class PlanItem:
    id: int
    enter_dev: int          # 入盘（入显影）时刻
    enter_stop: int         # 换盘（显影 -> 停显）时刻
    leave_stop: int         # 离盘（离开停显）时刻


def _overlaps(start: int, end: int, blocks: list[Block]) -> Block | None:
    """返回与 [start, end) 重叠的已定区间；半开区间首尾相接不算冲突。"""
    for b in blocks:
        if start < b.end and b.start < end:
            return b
    return None


def _earliest_placement(
    strip: Strip,
    current_second: int,
    dev_blocks: list[Block],
    stop_blocks: list[Block],
) -> int | None:
    """试条在已有固定占用下的最早可行入显影时刻；无解返回 None。

    时刻都是非负整数，从下界开始逐秒尝试：

    - 显影盘冲突时可安全跳到该区间结束点（中间的时刻都与之冲突）；
    - 停显盘冲突时只能前进 1 秒——回推到「停显结束 - 显影时长」会
      跨过可行槽位（显影段较短时，夹在两个停显区间之间的时刻可行）。

    最多 6 条试条、参数为整秒，逐秒推进的开销可以忽略。
    """
    t = max(current_second, strip.earliest)
    while True:
        dev_end = t + strip.dev_seconds
        stop_end = dev_end + strip.stop_seconds

        if stop_end > strip.latest_leave:
            return None

        dev_hit = _overlaps(t, dev_end, dev_blocks)
        if dev_hit is not None:
            t = max(t + 1, dev_hit.end)
            continue

        if _overlaps(dev_end, stop_end, stop_blocks) is not None:
            t += 1
            continue

        return t


def plan(
    strips: list[Strip],
    current_second: int,
    fixed: dict[int, tuple[Block, Block]] | None = None,
) -> list[PlanItem] | None:
    """给未入盘试条排最早结束的整批方案。

    :param strips: 待排试条（编号互不相同），最多 :data:`MAX_STRIPS` 条
    :param current_second: 当前秒数（本批相对秒，非负整数），
        未入盘试条只能排在当前或之后
    :param fixed: 已登记试条固定下来的占用，
        ``{strip_id: (显影盘 Block, 停显盘 Block)}``
    :return: 按 ``strips`` 入参顺序排列的 PlanItem 列表；排不开返回 None
    """
    if len(strips) > MAX_STRIPS:
        raise ValueError(f"一批最多排 {MAX_STRIPS} 条，收到 {len(strips)} 条")
    if not strips:
        return []

    fixed = fixed or {}
    base_dev = [b for pair in fixed.values() for b in (pair[0],)]
    base_stop = [b for pair in fixed.values() for b in (pair[1],)]

    ids = [s.id for s in strips]
    if len(set(ids)) != len(ids):
        raise ValueError("试条编号重复")
    by_id = {s.id: s for s in strips}

    best: list[PlanItem] | None = None

    def is_better(candidate: list[PlanItem]) -> bool:
        if best is None:
            return True
        cand_makespan = max(item.leave_stop for item in candidate)
        best_makespan = max(item.leave_stop for item in best)
        if cand_makespan != best_makespan:
            return cand_makespan < best_makespan
        # 确定性平局：按 strips 入参顺序的完整时刻元组字典序
        cand_key = [
            (item.enter_dev, item.enter_stop, item.leave_stop)
            for item in candidate
        ]
        best_key = [
            (item.enter_dev, item.enter_stop, item.leave_stop)
            for item in best
        ]
        return cand_key < best_key

    for order in permutations(ids):
        dev_blocks = list(base_dev)
        stop_blocks = list(base_stop)
        items: dict[int, PlanItem] = {}
        feasible = True

        for sid in order:
            strip = by_id[sid]
            t = _earliest_placement(
                strip, current_second, dev_blocks, stop_blocks
            )
            if t is None:
                feasible = False
                break
            dev_block = Block(t, t + strip.dev_seconds)
            stop_block = Block(dev_block.end, dev_block.end + strip.stop_seconds)
            dev_blocks.append(dev_block)
            stop_blocks.append(stop_block)
            items[sid] = PlanItem(
                id=sid,
                enter_dev=t,
                enter_stop=dev_block.end,
                leave_stop=stop_block.end,
            )

        if feasible:
            candidate = [items[s.id] for s in strips]
            if is_better(candidate):
                best = candidate

    return best
