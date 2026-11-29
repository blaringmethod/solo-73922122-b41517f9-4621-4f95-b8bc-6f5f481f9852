"""冲洗排单接口测试：录入、排单、登记重排、无解撤单、刷新恢复、重置清理。"""
import os
import tempfile
import unittest

from app import create_app


class DevApiTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "strip.db")
        self.app = create_app(db_path=self.db_path)
        self.client = self.app.test_client()
        # 排单挂在计时页同一批数据下，先做开晒设置
        rv = self.client.post(
            "/api/strip", json={"target_seconds": [10, 20]}
        )
        self.assertEqual(rv.status_code, 200, rv.data)

    def tearDown(self):
        self.tmp.cleanup()

    def add_strip(self, label="A", dev=5, stop=3, earliest=0, latest=None):
        latest = latest if latest is not None else earliest + dev + stop + 100
        rv = self.client.post(
            "/api/develop/strips",
            json={
                "label": label,
                "dev_seconds": dev,
                "stop_seconds": stop,
                "earliest": earliest,
                "latest_leave": latest,
            },
        )
        return rv

    def plan_at(self, current_second):
        return self.client.post(
            "/api/develop/plan", json={"current_second": current_second}
        )

    def register(self, strip_id, actual_enter):
        return self.client.post(
            f"/api/develop/strips/{strip_id}/register",
            json={"actual_enter": actual_enter},
        )

    def dev_state(self):
        return self.client.get("/api/state").get_json()["developing"]

    def by_label(self, state):
        return {s["label"]: s for s in state["strips"]}


class DevValidationTest(DevApiTestBase):
    def test_field_validation(self):
        rv = self.add_strip(dev=0)
        self.assertEqual(rv.status_code, 400)
        rv = self.add_strip(stop=-1)
        self.assertEqual(rv.status_code, 400)
        rv = self.add_strip(earliest=-2)
        self.assertEqual(rv.status_code, 400)
        rv = self.add_strip(earliest=10, latest=5)
        self.assertEqual(rv.status_code, 400)
        # 自身时限就排不开：总时长 8，窗口 7
        rv = self.add_strip(dev=5, stop=3, earliest=0, latest=7)
        self.assertEqual(rv.status_code, 400)
        # 非整数 / 布尔伪装
        rv = self.client.post(
            "/api/develop/strips",
            json={"label": "X", "dev_seconds": 1.5, "stop_seconds": 2,
                  "earliest": 0, "latest_leave": 99},
        )
        self.assertEqual(rv.status_code, 400)
        rv = self.client.post(
            "/api/develop/strips",
            json={"label": "X", "dev_seconds": True, "stop_seconds": 2,
                  "earliest": 0, "latest_leave": 99},
        )
        self.assertEqual(rv.status_code, 400)

    def test_duplicate_label_and_max_six(self):
        for i in range(6):
            rv = self.add_strip(label=f"S{i}")
            self.assertEqual(rv.status_code, 200, rv.data)
        rv = self.add_strip(label="S6")
        self.assertEqual(rv.status_code, 400)
        rv = self.add_strip(label="S0")  # 条号重复
        self.assertEqual(rv.status_code, 400)

    def test_plan_requires_nonneg_integer_current_second(self):
        self.add_strip()
        rv = self.client.post("/api/develop/plan", json={"current_second": -1})
        self.assertEqual(rv.status_code, 400)
        rv = self.client.post("/api/develop/plan", json={"current_second": 1.5})
        self.assertEqual(rv.status_code, 400)


class DevPlanningTest(DevApiTestBase):
    def test_plan_lists_three_moments_and_minimizes_end(self):
        # A: 显影5 停显2；B: 显影3 停显4。两盘紧凑，makespan=10
        self.add_strip("A", dev=5, stop=2)
        self.add_strip("B", dev=3, stop=4)
        rv = self.plan_at(0)
        self.assertEqual(rv.status_code, 200)
        st = rv.get_json()["developing"]
        self.assertTrue(st["feasible"])
        self.assertEqual(st["makespan"], 10)
        self.assertEqual(st["scheduled_count"], 2)
        for item in st["strips"]:
            # 排单列出入盘、换盘、离盘三个时刻，且时长衔接正确
            self.assertEqual(
                item["enter_stop"] - item["enter_dev"], item["dev_seconds"]
            )
            self.assertEqual(
                item["leave_stop"] - item["enter_stop"], item["stop_seconds"]
            )
            self.assertGreaterEqual(item["enter_dev"], 0)

    def test_current_second_delays_unregistered_strips(self):
        self.add_strip("A", dev=4, stop=2)
        self.plan_at(0)
        st0 = self.dev_state()
        self.assertEqual(self.by_label(st0)["A"]["enter_dev"], 0)
        # 当前秒推进到 6 后重排：未入盘试条只能排在当前或之后
        rv = self.plan_at(6)
        st6 = rv.get_json()["developing"]
        self.assertEqual(self.by_label(st6)["A"]["enter_dev"], 6)
        self.assertEqual(st6["current_second"], 6)

    def test_infeasible_withdraws_schedule_but_keeps_registrations(self):
        # 一条时限宽松；一条窗口很紧
        self.add_strip("A", dev=4, stop=4, earliest=0, latest=50)
        self.add_strip("B", dev=3, stop=3, earliest=0, latest=6)
        self.plan_at(0)
        self.assertTrue(self.dev_state()["feasible"])

        # 拖到第 5 秒：B 总时长 6，已不可能在 6 前离盘
        rv = self.plan_at(5)
        st = rv.get_json()["developing"]
        self.assertFalse(st["feasible"])
        # 旧排单撤下：未入盘试条不再带排单时刻
        self.assertEqual(st["scheduled_count"], 0)
        for item in st["strips"]:
            self.assertNotIn("enter_dev", item)
        # 试条本身仍保留
        self.assertEqual(len(st["strips"]), 2)

    def test_infeasible_becomes_feasible_again_after_strip_removed(self):
        self.add_strip("A", dev=4, stop=4, earliest=0, latest=50)
        self.add_strip("B", dev=3, stop=3, earliest=0, latest=6)
        self.plan_at(5)
        self.assertFalse(self.dev_state()["feasible"])
        b_id = next(s["id"] for s in self.dev_state()["strips"] if s["label"] == "B")
        rv = self.client.delete(f"/api/develop/strips/{b_id}")
        self.assertEqual(rv.status_code, 200)
        # 集合变了旧排单作废；重新排 A 即可行
        rv = self.plan_at(5)
        st = rv.get_json()["developing"]
        self.assertTrue(st["feasible"])
        self.assertEqual(st["scheduled_count"], 1)

    def test_cannot_delete_registered_strip(self):
        self.add_strip("A", dev=2, stop=2)
        self.plan_at(0)
        a_id = self.dev_state()["strips"][0]["id"]
        self.register(a_id, 0)
        rv = self.client.delete(f"/api/develop/strips/{a_id}")
        self.assertEqual(rv.status_code, 409)


class DevRegisterTest(DevApiTestBase):
    def test_register_fixes_slots_and_replans_remaining(self):
        # A: 显影5 停显2；B: 显影3 停显4
        self.add_strip("A", dev=5, stop=2)
        self.add_strip("B", dev=3, stop=4)
        self.plan_at(0)
        a_id = next(s["id"] for s in self.dev_state()["strips"] if s["label"] == "A")

        # 原排单 A 在第 0 秒入盘；人工推迟到第 2 秒才入
        rv = self.register(a_id, 2)
        self.assertEqual(rv.status_code, 200, rv.data)
        st = rv.get_json()["developing"]

        a = self.by_label(st)["A"]
        b = self.by_label(st)["B"]
        # A 的两盘占用被实际入盘时刻固定
        self.assertTrue(a["registered"])
        self.assertEqual(a["actual_enter"], 2)
        self.assertEqual((a["enter_dev"], a["enter_stop"], a["leave_stop"]),
                         (2, 7, 9))
        # B 围绕 A 的固定占用重排，且自身时刻合法
        self.assertFalse(b["registered"])
        self.assertIn("enter_dev", b)
        self.assertGreaterEqual(b["enter_dev"], 2)  # 不早于当前秒
        # 两盘各自不与 A 冲突
        self.assertTrue(
            b["enter_dev"] >= 7 or b["enter_stop"] <= 2,
            "B 的显影段不得与 A 的显影[2,7)重叠",
        )
        self.assertTrue(
            b["enter_stop"] >= 9 or b["leave_stop"] <= 7,
            "B 的停显段不得与 A 的停显[7,9)重叠",
        )
        self.assertEqual(st["current_second"], 2)

    def test_delayed_entry_can_make_batch_infeasible(self):
        # B 的窗口只够第 0 秒入盘（总时长 6，最晚离盘 6）
        self.add_strip("A", dev=4, stop=2, earliest=0, latest=50)
        self.add_strip("B", dev=3, stop=3, earliest=0, latest=6)
        self.plan_at(0)
        a_id = next(s["id"] for s in self.dev_state()["strips"] if s["label"] == "A")
        # 占用显影盘到第 4 秒，B 再也赶不上窗口
        rv = self.register(a_id, 1)  # A 显影[1,5)
        st = rv.get_json()["developing"]
        self.assertFalse(st["feasible"])
        # 已登记的 A 时刻保留，B 的旧排单撤下
        a = self.by_label(st)["A"]
        b = self.by_label(st)["B"]
        self.assertTrue(a["registered"])
        self.assertEqual(a["enter_dev"], 1)
        self.assertNotIn("enter_dev", b)

    def test_register_rejects_invalid_actual_enter(self):
        self.add_strip("A", dev=2, stop=2, earliest=3, latest=20)
        self.plan_at(0)
        a_id = self.dev_state()["strips"][0]["id"]
        # 早于最早可入显影
        rv = self.register(a_id, 2)
        self.assertEqual(rv.status_code, 400)
        # 晚于最晚离盘：3 + 4 = 7 ... 用更紧的窗口
        rv = self.register(a_id, 18)  # 18+4=22 > 20
        self.assertEqual(rv.status_code, 400)
        # 合法登记
        rv = self.register(a_id, 3)
        self.assertEqual(rv.status_code, 200)
        # 重复登记被拒
        rv = self.register(a_id, 4)
        self.assertEqual(rv.status_code, 409)

    def test_register_rejects_tray_collision(self):
        self.add_strip("A", dev=5, stop=2, latest=50)
        self.add_strip("B", dev=5, stop=2, latest=50)
        self.plan_at(0)
        ids = {s["label"]: s["id"] for s in self.dev_state()["strips"]}
        self.register(ids["A"], 0)  # A 显影[0,5) 停显[5,7)
        # B 第 3 秒入盘 -> 显影[3,8) 与 A 冲突
        rv = self.register(ids["B"], 3)
        self.assertEqual(rv.status_code, 409)
        # 不冲突的时刻可以登记
        rv = self.register(ids["B"], 5)
        self.assertEqual(rv.status_code, 200)

    def test_all_registered_leaves_empty_schedule(self):
        self.add_strip("A", dev=2, stop=2)
        self.plan_at(0)
        a_id = self.dev_state()["strips"][0]["id"]
        rv = self.register(a_id, 0)
        st = rv.get_json()["developing"]
        self.assertTrue(st["feasible"])
        self.assertEqual(st["pending_count"], 0)
        self.assertEqual(st["scheduled_count"], 0)
        self.assertEqual(st["registered_count"], 1)
        self.assertEqual(st["makespan"], 4)


class DevPersistenceTest(DevApiTestBase):
    def test_state_survives_app_rebuild(self):
        self.add_strip("A", dev=5, stop=2)
        self.add_strip("B", dev=3, stop=4)
        self.plan_at(0)
        a_id = next(s["id"] for s in self.dev_state()["strips"] if s["label"] == "A")
        self.register(a_id, 2)
        before = self.dev_state()

        # 同库新建应用对象，模拟进程重启（无任何内存状态）
        app2 = create_app(db_path=self.db_path)
        with app2.test_client() as c2:
            after = c2.get("/api/state").get_json()["developing"]

        self.assertEqual(after["current_second"], before["current_second"])
        self.assertEqual(after["feasible"], before["feasible"])
        self.assertEqual(
            [(s["id"], s["actual_enter"]) for s in after["strips"]],
            [(s["id"], s["actual_enter"]) for s in before["strips"]],
        )
        # 排单时刻也从库里恢复
        b_before = next(s for s in before["strips"] if s["label"] == "B")
        b_after = next(s for s in after["strips"] if s["label"] == "B")
        self.assertEqual(
            (b_after["enter_dev"], b_after["enter_stop"], b_after["leave_stop"]),
            (b_before["enter_dev"], b_before["enter_stop"], b_before["leave_stop"]),
        )

        # 重启后可以接着排这一批：当前秒再推进
        rv = c2.post("/api/develop/plan", json={"current_second": 8})
        st = rv.get_json()["developing"]
        self.assertEqual(st["current_second"], 8)
        self.assertTrue(st["feasible"])

    def test_reset_clears_developing_batch(self):
        self.add_strip("A", dev=2, stop=2)
        self.plan_at(0)
        a_id = self.dev_state()["strips"][0]["id"]
        self.register(a_id, 0)
        rv = self.client.post(
            "/api/strip", json={"target_seconds": [5, 5, 5]}
        )
        self.assertEqual(rv.status_code, 200)
        st = rv.get_json()["developing"]
        self.assertEqual(st["strips"], [])
        self.assertIsNone(st["makespan"])


if __name__ == "__main__":
    unittest.main()
