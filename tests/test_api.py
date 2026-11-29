"""Flask 接口测试：幂等、多标签页并发、重启恢复、真实时间分段。"""
import json
import os
import tempfile
import threading
import time
import unittest
import uuid

from app import create_app


class ApiTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "strip.db")
        self.app = create_app(db_path=self.db_path)
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    # -- 工具 --
    def configure(self, targets):
        rv = self.client.post(
            "/api/strip", json={"target_seconds": targets}
        )
        self.assertEqual(rv.status_code, 200, rv.data)
        return rv.get_json()

    def event(self, op, cell_index=None, token=None):
        body = {"op": op, "client_token": token or str(uuid.uuid4())}
        if cell_index is not None:
            body["cell_index"] = cell_index
        rv = self.client.post("/api/events", json=body)
        return rv, body["client_token"]

    def state(self):
        return self.client.get("/api/state").get_json()


class StripSetupTest(ApiTestBase):
    def test_cell_count_bounds(self):
        rv = self.client.post("/api/strip", json={"target_seconds": [1, 2]})
        self.assertEqual(rv.status_code, 200)
        rv = self.client.post(
            "/api/strip", json={"target_seconds": [1] * 9}
        )
        self.assertEqual(rv.status_code, 400)
        rv = self.client.post(
            "/api/strip", json={"target_seconds": [-1, 2]}
        )
        self.assertEqual(rv.status_code, 400)
        rv = self.client.post(
            "/api/strip", json={"target_seconds": [1, "x"]}
        )
        self.assertEqual(rv.status_code, 400)

    def test_events_before_setup_are_rejected(self):
        rv, _ = self.event("light_on")
        self.assertEqual(rv.status_code, 409)

    def test_invalid_op_and_mask_without_cell(self):
        self.configure([5, 5])
        rv = self.client.post(
            "/api/events", json={"op": "explode", "client_token": "t"}
        )
        self.assertEqual(rv.status_code, 400)
        rv = self.client.post(
            "/api/events", json={"op": "uncover", "client_token": "t"}
        )
        self.assertEqual(rv.status_code, 400)
        rv = self.client.post(
            "/api/events",
            json={"op": "light_on", "client_token": "t", "cell_index": 0},
        )
        self.assertEqual(rv.status_code, 400)


class SegmentationTest(ApiTestBase):
    def test_real_time_segmented_exposure(self):
        # 三格目标 100 秒（测试里只用实际几秒）
        self.configure([100.0, 100.0, 100.0])

        self.event("light_on")
        self.event("uncover", cell_index=0)
        time.sleep(1.0)
        self.event("uncover", cell_index=1)
        time.sleep(1.0)
        self.event("light_off")  # 0号≈2s, 1号≈1s, 2号=0
        time.sleep(0.5)  # 关灯期间不累计

        s = self.state()
        exp = {c["index"]: c["exposed_seconds"] for c in s["cells"]}
        self.assertFalse(s["light_on"])
        self.assertAlmostEqual(exp[0], 2.0, delta=0.25)
        self.assertAlmostEqual(exp[1], 1.0, delta=0.25)
        self.assertAlmostEqual(exp[2], 0.0, delta=0.05)

        # 重新开灯前先把 0/1 号盖住，只露出 2 号；盖着的格不动
        self.event("cover", cell_index=0)
        self.event("cover", cell_index=1)
        self.event("light_on")
        self.event("uncover", cell_index=2)
        time.sleep(1.0)
        self.event("cover", cell_index=2)
        self.event("light_off")
        s = self.state()
        exp = {c["index"]: c["exposed_seconds"] for c in s["cells"]}
        self.assertAlmostEqual(exp[0], 2.0, delta=0.25)
        self.assertAlmostEqual(exp[1], 1.0, delta=0.25)
        self.assertAlmostEqual(exp[2], 1.0, delta=0.25)

    def test_overexposure_keeps_counting_and_is_flagged(self):
        self.configure([1.0, 100.0])  # 0 号 1 秒就到点
        self.event("light_on")
        self.event("uncover", cell_index=0)
        time.sleep(2.0)  # 故意不盖
        s = self.state()
        c0 = s["cells"][0]
        self.assertTrue(c0["reached"])
        self.assertGreater(c0["exposed_seconds"], 1.8)
        self.assertAlmostEqual(
            c0["over_seconds"], c0["exposed_seconds"] - 1.0, places=6
        )
        # 已达标且仍在多曝的格不再出现在盖板建议里
        self.assertIsNone(s["next_cover"])
        self.event("light_off")

    def test_next_cover_groups_cells_due_together(self):
        self.configure([100.0, 100.0, 100.0])
        self.event("light_on")
        self.event("uncover", cell_index=0)
        time.sleep(1.0)
        self.event("uncover", cell_index=1)  # 1号晚 1 秒开始
        s = self.state()
        advice = s["next_cover"]
        # 0号先到点，建议里只有 0 号
        self.assertEqual(advice["cells"], [0])
        self.assertGreater(advice["in_seconds"], 90.0)


class IdempotencyTest(ApiTestBase):
    def test_duplicate_token_recorded_once_even_after_newer_ops(self):
        self.configure([10.0, 10.0])
        rv1, token = self.event("light_on")
        self.assertFalse(rv1.get_json()["duplicate"])

        # 之后又发生了新操作
        self.event("uncover", cell_index=0)
        self.event("uncover", cell_index=1)

        # 原操作重发：只记一次，返回的是原记录（同一个事件 id）
        rv2, _ = self.event("light_on", token=token)
        body2 = rv2.get_json()
        self.assertTrue(body2["duplicate"])
        self.assertEqual(body2["event"]["id"], rv1.get_json()["event"]["id"])

        s = self.state()
        light_ops = [e for e in s["events"] if e["op"] == "light_on"]
        self.assertEqual(len(light_ops), 1)
        tokens = [e["client_token"] for e in s["events"]]
        self.assertEqual(len(tokens), len(set(tokens)))

    def test_concurrent_posts_from_two_tabs_all_land_once(self):
        self.configure([10.0] * 4)

        def worker(op, cell, errors):
            try:
                for _ in range(10):
                    self.event(op, cell_index=cell)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        errors = []
        threads = [
            threading.Thread(target=worker, args=("uncover", 0, errors)),
            threading.Thread(target=worker, args=("cover", 1, errors)),
            threading.Thread(target=worker, args=("light_on", None, errors)),
            threading.Thread(target=worker, args=("light_off", None, errors)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

        s = self.state()
        self.assertEqual(len(s["events"]), 40)
        tokens = [e["client_token"] for e in s["events"]]
        self.assertEqual(len(tokens), 40)  # 全部唯一，无重复入账


class RestartTest(ApiTestBase):
    def test_state_survives_app_restart_and_refresh(self):
        self.configure([50.0, 50.0])
        self.event("light_on")
        self.event("uncover", cell_index=0)
        time.sleep(1.0)
        self.event("light_off")
        before = self.state()

        # 模拟服务重启：同一数据库文件，全新的应用对象（无任何内存状态）
        app2 = create_app(db_path=self.db_path)
        client2 = app2.test_client()
        after = client2.get("/api/state").get_json()

        self.assertTrue(after["configured"])
        self.assertEqual(after["cell_count"], 2)
        self.assertEqual(len(after["events"]), len(before["events"]))
        self.assertFalse(after["light_on"])
        for b, a in zip(before["cells"], after["cells"]):
            self.assertEqual(b["index"], a["index"])
            self.assertEqual(b["target_seconds"], a["target_seconds"])
            self.assertAlmostEqual(
                b["exposed_seconds"], a["exposed_seconds"], delta=0.05
            )

        # 重启后灯仍灭：新开灯前开口区间不累计
        time.sleep(0.5)
        again = client2.get("/api/state").get_json()
        self.assertAlmostEqual(
            again["cells"][0]["exposed_seconds"],
            after["cells"][0]["exposed_seconds"],
            delta=0.05,
        )

        # 重启后继续操作，分段接着算
        rv = client2.post(
            "/api/events",
            json={"op": "light_on", "client_token": str(uuid.uuid4())},
        )
        self.assertEqual(rv.status_code, 200)
        time.sleep(0.5)
        s = client2.get("/api/state").get_json()
        self.assertTrue(s["light_on"])
        # 0 号仍处于露出状态，重启后开灯继续累计
        self.assertGreater(
            s["cells"][0]["exposed_seconds"], after["cells"][0]["exposed_seconds"]
        )

    def test_reset_clears_everything(self):
        self.configure([5.0, 5.0])
        self.event("light_on")
        rv = self.client.post(
            "/api/strip", json={"target_seconds": [3.0, 3.0, 3.0]}
        )
        self.assertEqual(rv.status_code, 200)
        s = self.state()
        self.assertEqual(s["cell_count"], 3)
        self.assertEqual(s["events"], [])
        self.assertFalse(s["light_on"])


if __name__ == "__main__":
    unittest.main()
