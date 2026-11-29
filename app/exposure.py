"""分段曝光的纯计算逻辑（不依赖 Flask / SQLite，方便单测）。

状态约定（开晒前的初始态）：
- 灯灭；
- 所有格都被遮板盖住。

事件按 (server_ts, id) 排序后扫一遍：相邻两个事件之间灯和遮板的状态恒定，
只有「灯亮 且 该格露出」的时间段才计入该格的累计曝光。
"""
from __future__ import annotations

from dataclasses import dataclass

LIGHT_ON = "light_on"
LIGHT_OFF = "light_off"
COVER = "cover"
UNCOVER = "uncover"

LIGHT_OPS = frozenset((LIGHT_ON, LIGHT_OFF))
MASK_OPS = frozenset((COVER, UNCOVER))
ALL_OPS = LIGHT_OPS | MASK_OPS

# 浮点比较容差（秒）
EPS = 1e-9


@dataclass
class Event:
    id: int
    op: str
    server_ts: float
    cell_index: int | None = None
    client_token: str = ""


@dataclass
class CellState:
    index: int
    target_seconds: float
    exposed_seconds: float
    uncovered: bool

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.target_seconds - self.exposed_seconds)

    @property
    def over_seconds(self) -> float:
        """到点未盖导致的多曝时长。"""
        return max(0.0, self.exposed_seconds - self.target_seconds)

    @property
    def reached(self) -> bool:
        return self.exposed_seconds + EPS >= self.target_seconds


def compute_states(events, targets, now):
    """根据事件流计算每个格在 ``now`` 时刻的状态。

    :param events: Iterable[Event]，顺序任意，内部会排序
    :param targets: {cell_index: target_seconds}
    :param now: 当前 epoch 秒（服务器时钟）
    :return: (light_on, [CellState, ...])（CellState 按格号排序）
    """
    ordered = sorted(events, key=lambda e: (e.server_ts, e.id))

    light_on = False
    uncovered: set[int] = set()
    exposed = {idx: 0.0 for idx in targets}
    prev_ts = None

    for ev in ordered:
        # 防御：理论上不会有晚于 now 的事件
        ts = min(ev.server_ts, now)

        # 上一事件到本事件之间状态不变，结算这一段
        if prev_ts is not None and light_on and ts > prev_ts:
            for idx in uncovered:
                exposed[idx] += ts - prev_ts

        if ev.op == LIGHT_ON:
            light_on = True
        elif ev.op == LIGHT_OFF:
            light_on = False
        elif ev.op == UNCOVER:
            if ev.cell_index in exposed:
                uncovered.add(ev.cell_index)
        elif ev.op == COVER:
            uncovered.discard(ev.cell_index)

        prev_ts = ts

    # 最后一个事件到 now 的开口区间（灯仍亮着时继续累计）
    if light_on and prev_ts is not None and now > prev_ts:
        for idx in uncovered:
            exposed[idx] += now - prev_ts

    cells = [
        CellState(
            index=idx,
            target_seconds=targets[idx],
            exposed_seconds=exposed[idx],
            uncovered=idx in uncovered,
        )
        for idx in sorted(targets)
    ]
    return light_on, cells


def next_cover(light_on, cells, now):
    """在「仍在曝光且未达标」的格里找最先到点的整组。

    假设灯和遮板维持当前状态不变：候选格每秒累计 1 秒，
    剩余时间最短者先到点；剩余时间相同的格属于同一组，应一起盖。

    :return: {"cells": [格号...], "in_seconds": 还要等多久,
              "due_at": 到点的 epoch 秒}；没有候选格时返回 None
    """
    if not light_on:
        return None

    candidates = [c for c in cells if c.uncovered and not c.reached]
    if not candidates:
        return None

    wait = min(c.remaining_seconds for c in candidates)
    group = [
        c.index
        for c in candidates
        if abs(c.remaining_seconds - wait) <= EPS
    ]
    return {
        "cells": sorted(group),
        "in_seconds": max(0.0, wait),
        "due_at": now + wait,
    }
