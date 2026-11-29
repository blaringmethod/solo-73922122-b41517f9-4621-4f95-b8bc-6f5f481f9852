"""冲洗排单纯逻辑测试：两盘互斥、时限、最早结束目标与确定性平局。"""
import unittest

from app.developing import Block, Strip, plan


def S(sid, dev, stop, earliest=0, latest=None, label=None):
    if latest is None:
        latest = earliest + dev + stop + 100
    return Strip(
        id=sid,
        label=label or f"T{sid}",
        dev_seconds=dev,
        stop_seconds=stop,
        earliest=earliest,
        latest_leave=latest,
    )


def as_map(items):
    return {item.id: item for item in items}


class PlanBasicTest(unittest.TestCase):
    def test_single_strip_runs_at_earliest_when_trays_free(self):
        items = plan([S(1, 5, 3, earliest=2, latest=20)], current_second=0)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual((item.enter_dev, item.enter_stop, item.leave_stop),
                         (2, 7, 10))

    def test_current_second_is_a_lower_bound(self):
        items = plan([S(1, 5, 3, earliest=0, latest=20)], current_second=4)
        self.assertEqual(items[0].enter_dev, 4)
        self.assertEqual(items[0].leave_stop, 12)

    def test_returns_empty_when_no_pending_strips(self):
        self.assertEqual(plan([], current_second=0), [])

    def test_deadline_violated_means_infeasible(self):
        # 总时长 8，但窗口只有 7
        self.assertIsNone(plan([S(1, 5, 3, earliest=0, latest=7)],
                               current_second=0))

    def test_standalone_infeasible_flag(self):
        self.assertFalse(S(1, 5, 3, earliest=0, latest=7).standalone_feasible())
        self.assertTrue(S(1, 5, 3, earliest=0, latest=8).standalone_feasible())


class TwoTraysTest(unittest.TestCase):
    def test_two_strips_pipeline_no_overlap_on_each_tray(self):
        # A: 显影 5 停显 2；B: 显影 3 停显 4
        items = plan([S(1, 5, 2), S(2, 3, 4)], current_second=0)
        m = as_map(items)
        # 两个顺序的 makespan 都是 10（两盘全程不空），平局取 B 先上：
        # B 显影[0,3) 停显[3,7)；A 显影[3,8) 停显[8,10)
        self.assertEqual(
            (m[2].enter_dev, m[2].enter_stop, m[2].leave_stop), (0, 3, 7)
        )
        self.assertEqual(
            (m[1].enter_dev, m[1].enter_stop, m[1].leave_stop), (3, 8, 10)
        )
        # 两盘各自无重叠
        dev = sorted((i.enter_dev, i.enter_stop) for i in items)
        stop = sorted((i.enter_stop, i.leave_stop) for i in items)
        for intervals in (dev, stop):
            for (_, e1), (s2, _) in zip(intervals, intervals[1:]):
                self.assertLessEqual(e1, s2)
        # 两盘全程被占满，makespan 不可能更小
        self.assertEqual(max(i.leave_stop for i in items), 10)

    def test_stop_tray_contention_forces_delay(self):
        # 两条都是显影 1、停显 10：B 无法在 A 离开停显前进入停显
        items = plan([S(1, 1, 10), S(2, 1, 10)], current_second=0)
        m = as_map(items)
        # A: 显影[0,1) 停显[1,11)；B 最早显影[1,2)，但停显要 [2,12) 冲突，
        # 整体后移到显影[10,11)、停显[11,21)
        self.assertEqual(
            (m[1].enter_dev, m[1].enter_stop, m[1].leave_stop), (0, 1, 11)
        )
        self.assertEqual(
            (m[2].enter_dev, m[2].enter_stop, m[2].leave_stop), (10, 11, 21)
        )

    def test_earliest_windows_respected(self):
        items = plan([S(1, 2, 2, earliest=5, latest=30)], current_second=0)
        self.assertEqual(items[0].enter_dev, 5)

    def test_deadline_gap_between_strips(self):
        # A 宽松；B 窗口很紧，只有在当前秒立刻入盘才赶得上
        b = S(2, 3, 3, earliest=0, latest=6)
        items = plan([S(1, 4, 4, latest=50), b], current_second=0)
        m = as_map(items)
        self.assertEqual(m[2].enter_dev, 0)  # B 必须先上
        self.assertEqual(m[2].leave_stop, 6)

    def test_infeasible_when_current_second_past_windows(self):
        items = plan([S(1, 2, 2, earliest=0, latest=5)], current_second=4)
        # 4+4=8 > 5
        self.assertIsNone(items)


class OptimalityTest(unittest.TestCase):
    def test_minimum_makespan_across_permutations(self):
        # 经典两机流水车间：不同顺序 makespan 不同
        strips = [
            S(1, 6, 2),
            S(2, 1, 8),
            S(3, 3, 4),
        ]
        items = plan(strips, current_second=0)
        makespan = max(i.leave_stop for i in items)

        # 暴力参照：枚举所有排列 + 独立的逐秒最早放置实现
        def overlaps(a0, a1, b0, b1):
            return a0 < b1 and b0 < a1

        def greedy(order):
            dev_b, stop_b = [], []
            end = 0
            for sid in order:
                s = next(x for x in strips if x.id == sid)
                t = max(0, s.earliest)
                while True:
                    de = t + s.dev_seconds
                    se = de + s.stop_seconds
                    if se > s.latest_leave:
                        return None
                    if any(overlaps(t, de, b0, b1) for b0, b1 in dev_b):
                        t += 1
                        continue
                    if any(overlaps(de, se, b0, b1) for b0, b1 in stop_b):
                        t += 1
                        continue
                    dev_b.append((t, de))
                    stop_b.append((de, se))
                    end = max(end, se)
                    break
            return end

        import itertools
        expected = min(
            v for v in (greedy(o) for o in itertools.permutations([1, 2, 3]))
            if v is not None
        )
        self.assertEqual(makespan, expected)

    def test_deterministic_tie_break_by_input_order_tuple(self):
        # 两条完全同构：任一排列的 makespan 都相同。平局按入参顺序的
        # 时刻元组字典序裁决，因此先传入的条稳定占早槽，结果可重复。
        strips = [S(1, 2, 2), S(2, 2, 2)]
        first = plan(strips, current_second=0)
        m1 = as_map(first)
        self.assertEqual(m1[1].enter_dev, 0)   # 先传入的 1 号占早槽
        self.assertEqual(m1[2].enter_dev, 2)

        # 同输入再跑，结果完全一致
        second = plan([S(1, 2, 2), S(2, 2, 2)], current_second=0)
        self.assertEqual(
            [(i.id, i.enter_dev, i.enter_stop, i.leave_stop) for i in first],
            [(i.id, i.enter_dev, i.enter_stop, i.leave_stop) for i in second],
        )

        # 交换入参顺序：先传入的 2 号占早槽（裁决随入参顺序，仍是确定的）
        swapped = plan([S(2, 2, 2), S(1, 2, 2)], current_second=0)
        ms = {i.id: i for i in swapped}
        self.assertEqual(ms[2].enter_dev, 0)
        self.assertEqual(ms[1].enter_dev, 2)
        # 两种输入的整批结束时刻相同
        self.assertEqual(
            max(i.leave_stop for i in first),
            max(i.leave_stop for i in swapped),
        )


class FixedBlocksTest(unittest.TestCase):
    def test_pending_strips_work_around_registered_blocks(self):
        fixed = {
            9: (Block(0, 4), Block(4, 7)),   # 已登记：显影[0,4) 停显[4,7)
        }
        items = plan([S(1, 3, 3, latest=50)], current_second=0, fixed=fixed)
        item = items[0]
        # 显影盘 4 才空 -> 显影[4,7)，但停显盘 [4,7) 被占 ->
        # 停显需 [7,10)，即显影[4,7) 恰好衔接，可行
        self.assertEqual((item.enter_dev, item.enter_stop, item.leave_stop),
                         (4, 7, 10))

    def test_fixed_block_makes_deadline_infeasible(self):
        fixed = {9: (Block(0, 8), Block(8, 10))}
        # 窗口 [0, 11)，总时长 4，但显影盘 8 才空，最早离停显 12 > 11
        self.assertIsNone(
            plan([S(1, 2, 2, earliest=0, latest=11)],
                 current_second=0, fixed=fixed)
        )

    def test_more_than_six_strips_rejected(self):
        with self.assertRaises(ValueError):
            plan([S(i, 1, 1) for i in range(7)], current_second=0)


if __name__ == "__main__":
    unittest.main()
