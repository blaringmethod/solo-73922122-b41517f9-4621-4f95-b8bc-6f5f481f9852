"""分段曝光纯逻辑测试：用固定时间戳的合成事件做精确断言。"""
import unittest

from app.exposure import (
    COVER,
    LIGHT_OFF,
    LIGHT_ON,
    UNCOVER,
    Event,
    compute_states,
    next_cover,
)


def ev(eid, op, ts, cell=None):
    return Event(id=eid, op=op, server_ts=ts, cell_index=cell)


class ComputeStatesTest(unittest.TestCase):
    def test_no_events_means_zero_and_covered_light_off(self):
        light, cells = compute_states([], {0: 10.0, 1: 5.0}, now=100.0)
        self.assertFalse(light)
        self.assertEqual([c.exposed_seconds for c in cells], [0.0, 0.0])
        self.assertFalse(any(c.uncovered for c in cells))

    def test_only_lit_and_uncovered_segments_count(self):
        # 时间轴（秒）：
        # 10 开灯；11 露出0号；13 关灯 -> 0号曝 2 秒
        # 15 开灯（0号仍露出）；17 盖住0号、露出1号；20 关灯
        #   0号再曝 2 秒（15-17），1号曝 3 秒（17-20）
        events = [
            ev(1, LIGHT_ON, 10),
            ev(2, UNCOVER, 11, 0),
            ev(3, LIGHT_OFF, 13),
            ev(4, LIGHT_ON, 15),
            ev(5, COVER, 17, 0),
            ev(6, UNCOVER, 17, 1),
            ev(7, LIGHT_OFF, 20),
        ]
        light, cells = compute_states(
            events, {0: 10.0, 1: 10.0}, now=25.0
        )
        self.assertFalse(light)
        by_idx = {c.index: c for c in cells}
        self.assertAlmostEqual(by_idx[0].exposed_seconds, 4.0)
        self.assertAlmostEqual(by_idx[1].exposed_seconds, 3.0)
        # 关灯后的开口区间不累计
        self.assertFalse(by_idx[0].uncovered)
        self.assertTrue(by_idx[1].uncovered)

    def test_dark_gap_between_lit_periods_not_counted(self):
        events = [
            ev(1, LIGHT_ON, 0),
            ev(2, UNCOVER, 0, 0),
            ev(3, LIGHT_OFF, 10),
            ev(4, LIGHT_ON, 30),
            ev(5, LIGHT_OFF, 35),
        ]
        _, cells = compute_states(events, {0: 100.0}, now=100.0)
        # 10 + 5，中间 20 秒黑暗不计
        self.assertAlmostEqual(cells[0].exposed_seconds, 15.0)

    def test_open_tail_keeps_accumulating_while_lit(self):
        # 到点未盖：最后一个事件之后灯仍亮，now 之前继续累计
        events = [
            ev(1, LIGHT_ON, 0),
            ev(2, UNCOVER, 0, 0),
        ]
        light, cells = compute_states(events, {0: 5.0}, now=12.0)
        self.assertTrue(light)
        self.assertAlmostEqual(cells[0].exposed_seconds, 12.0)
        self.assertAlmostEqual(cells[0].over_seconds, 7.0)
        self.assertTrue(cells[0].reached)

    def test_covered_cell_does_not_accumulate_in_tail(self):
        events = [
            ev(1, LIGHT_ON, 0),
            ev(2, UNCOVER, 0, 0),
            ev(3, COVER, 4, 0),
        ]
        _, cells = compute_states(events, {0: 10.0}, now=99.0)
        self.assertAlmostEqual(cells[0].exposed_seconds, 4.0)
        self.assertFalse(cells[0].uncovered)

    def test_unsorted_input_is_sorted_by_ts_then_id(self):
        events = [
            ev(7, LIGHT_OFF, 20),
            ev(2, UNCOVER, 5, 0),
            ev(1, LIGHT_ON, 0),
        ]
        _, cells = compute_states(events, {0: 50.0}, now=20.0)
        self.assertAlmostEqual(cells[0].exposed_seconds, 15.0)

    def test_remaining_and_reached_flags(self):
        events = [ev(1, LIGHT_ON, 0), ev(2, UNCOVER, 0, 0)]
        _, cells = compute_states(events, {0: 10.0}, now=10.0)
        c = cells[0]
        self.assertAlmostEqual(c.remaining_seconds, 0.0)
        self.assertTrue(c.reached)
        self.assertAlmostEqual(c.over_seconds, 0.0)


class NextCoverTest(unittest.TestCase):
    def test_group_of_cells_sharing_earliest_due_time(self):
        events = [
            ev(1, LIGHT_ON, 0),
            ev(2, UNCOVER, 0, 0),  # 已曝 3，目标 10，剩 7
            ev(3, UNCOVER, 0, 1),  # 已曝 3，目标 10，剩 7
            ev(4, UNCOVER, 0, 2),  # 已曝 3，目标 20，剩 17
        ]
        light, cells = compute_states(
            events, {0: 10.0, 1: 10.0, 2: 20.0}, now=3.0
        )
        advice = next_cover(light, cells, now=3.0)
        self.assertEqual(advice["cells"], [0, 1])
        self.assertAlmostEqual(advice["in_seconds"], 7.0)
        self.assertAlmostEqual(advice["due_at"], 10.0)

    def test_no_advice_when_light_off(self):
        _, cells = compute_states([], {0: 1.0}, now=0.0)
        self.assertIsNone(next_cover(False, cells, now=0.0))

    def test_no_advice_when_all_reached_or_covered(self):
        # 0 号已达标（继续多曝中），1 号盖着：没有候选格
        events = [
            ev(1, LIGHT_ON, 0),
            ev(2, UNCOVER, 0, 0),
            ev(3, UNCOVER, 1, 1),
            ev(4, COVER, 2, 1),
        ]
        light, cells = compute_states(
            events, {0: 5.0, 1: 5.0}, now=9.0
        )
        self.assertIsNone(next_cover(light, cells, now=9.0))

    def test_overexposed_cell_reported_but_not_in_advice(self):
        events = [ev(1, LIGHT_ON, 0), ev(2, UNCOVER, 0, 0)]
        light, cells = compute_states(events, {0: 4.0}, now=10.0)
        self.assertAlmostEqual(cells[0].over_seconds, 6.0)
        self.assertIsNone(next_cover(light, cells, now=10.0))


if __name__ == "__main__":
    unittest.main()
