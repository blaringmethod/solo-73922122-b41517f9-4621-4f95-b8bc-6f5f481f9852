#!/usr/bin/env python3
"""冲洗排单端到端试走：真实 gunicorn + HTTP，验证完整工作流。

场景（时刻均为自本批开始的整秒）：
  A: 显影 5 停显 2，窗口 [0, 50)
  B: 显影 3 停显 4，窗口 [0, 50)
  C: 显影 2 停显 6，窗口 [0, 30)

1. 录入与字段校验；
2. 当前秒 0 重排，得到最早结束方案，逐条核对入盘/换盘/离盘与两盘互斥；
3. 模拟 A 入盘推迟（原排单第 0 秒，实际第 3 秒才入），登记后自动重排；
4. 再登记 B（按新排单时刻），C 再次重排；
5. 无解场景：拖到很晚重排，确认 feasible=false、旧排单撤下、登记保留；
6. 刷新（重新 GET）数据一致；
7. 重启（同库新建应用对象）后接着排这一批。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.error
import urllib.request

BASE = os.environ.get("DEV_BASE", "http://127.0.0.1:8000")

ok = True


def check(name, cond, detail=""):
    global ok
    if not cond:
        ok = False
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def no_overlap(intervals):
    intervals = sorted(intervals)
    return all(e1 <= s2 for (_, e1), (s2, _) in zip(intervals, intervals[1:]))


def main():
    print("== 0. 开晒设置（排单挂在同一计时页批次下） ==")
    status, st = call("POST", "/api/strip", {"target_seconds": [10, 20, 30]})
    check("开晒设置成功", status == 200 and st["configured"])

    print("\n== 1. 录入试条与校验 ==")
    status, bad = call("POST", "/api/develop/strips", {
        "label": "X", "dev_seconds": 0, "stop_seconds": 2,
        "earliest": 0, "latest_leave": 10})
    check("显影 0 秒被拒", status == 400)
    status, bad = call("POST", "/api/develop/strips", {
        "label": "X", "dev_seconds": 5, "stop_seconds": 5,
        "earliest": 0, "latest_leave": 9})
    check("自身时限排不开被拒（总时长 10 > 窗口 9）", status == 400)

    specs = [
        ("A", 5, 2, 0, 50),
        ("B", 3, 4, 0, 50),
        ("C", 2, 6, 0, 30),
    ]
    ids = {}
    for label, d, s, e, l in specs:
        status, st = call("POST", "/api/develop/strips", {
            "label": label, "dev_seconds": d, "stop_seconds": s,
            "earliest": e, "latest_leave": l})
        check(f"录入 {label}", status == 200)
        if status == 200:
            ids[label] = next(x["id"] for x in st["developing"]["strips"]
                              if x["label"] == label)
    status, _ = call("POST", "/api/develop/strips", {
        "label": "A", "dev_seconds": 1, "stop_seconds": 1,
        "earliest": 0, "latest_leave": 10})
    check("重复条号被拒", status == 400)

    print("\n== 2. 当前秒 0 重排：最早结束 + 两盘互斥 + 时限 ==")
    status, st = call("POST", "/api/develop/plan", {"current_second": 0})
    dev = st["developing"]
    check("可行", status == 200 and dev["feasible"])
    rows = {x["label"]: x for x in dev["strips"]}
    check("三条都拿到排单时刻",
          all("enter_dev" in x for x in dev["strips"]))
    check("入盘均不早于当前秒 0",
          all(x["enter_dev"] >= 0 for x in dev["strips"]))
    check("时限全部满足",
          all(x["enter_dev"] >= x["earliest"]
              and x["leave_stop"] <= x["latest_leave"]
              for x in dev["strips"]))
    check("时长衔接正确（入->换=显影，换->离=停显）",
          all(x["enter_stop"] - x["enter_dev"] == x["dev_seconds"]
              and x["leave_stop"] - x["enter_stop"] == x["stop_seconds"]
              for x in dev["strips"]))
    check("显影盘互斥",
          no_overlap([(x["enter_dev"], x["enter_stop"]) for x in dev["strips"]]))
    check("停显盘互斥",
          no_overlap([(x["enter_stop"], x["leave_stop"]) for x in dev["strips"]]))
    first_makespan = dev["makespan"]
    print(f"    排单：" + "；".join(
        f"{x['label']} 入{x['enter_dev']}/换{x['enter_stop']}/离{x['leave_stop']}"
        for x in dev["strips"]))
    print(f"    整批最早结束：第 {first_makespan} 秒")

    print("\n== 3. A 入盘推迟：第 3 秒才登记（原排单为第 0 秒） ==")
    status, st = call("POST", f"/api/develop/strips/{ids['A']}/register",
                      {"actual_enter": 3})
    check("登记成功", status == 200, str(status))
    dev = st["developing"]
    rows = {x["label"]: x for x in dev["strips"]}
    a = rows["A"]
    check("A 占用被固定为 入3/换8/离10",
          (a["enter_dev"], a["enter_stop"], a["leave_stop"]) == (3, 8, 10)
          and a["registered"] and a["actual_enter"] == 3)
    check("当前秒推进到登记时刻 3", dev["current_second"] == 3)
    others = [x for x in dev["strips"] if not x["registered"]]
    check("未入盘的 B/C 已重排且不早于第 3 秒",
          all(x["enter_dev"] >= 3 for x in others) and len(others) == 2)
    fixed_dev = [(a["enter_dev"], a["enter_stop"])]
    fixed_stop = [(a["enter_stop"], a["leave_stop"])]
    check("重排后显影盘不与 A 冲突",
          no_overlap(fixed_dev + [(x["enter_dev"], x["enter_stop"]) for x in others]))
    check("重排后停显盘不与 A 冲突",
          no_overlap(fixed_stop + [(x["enter_stop"], x["leave_stop"]) for x in others]))
    check("时限仍全部满足",
          all(x["leave_stop"] <= x["latest_leave"] for x in dev["strips"]))
    print(f"    重排：" + "；".join(
        f"{x['label']} 入{x['enter_dev']}/换{x['enter_stop']}/离{x['leave_stop']}"
        for x in dev["strips"]))

    print("\n== 4. B 按新排单时刻登记，C 再次重排 ==")
    b_plan = rows["B"]
    status, st = call("POST", f"/api/develop/strips/{ids['B']}/register",
                      {"actual_enter": b_plan["enter_dev"]})
    check("B 按排单时刻登记成功", status == 200)
    dev = st["developing"]
    check("已登记 2 条、待排 1 条",
          dev["registered_count"] == 2 and dev["pending_count"] == 1)
    c = next(x for x in dev["strips"] if x["label"] == "C")
    check("C 仍有完整排单时刻且满足窗口",
          "enter_dev" in c and c["leave_stop"] <= 30)
    check("整批结束时刻不劣化到窗口外", dev["makespan"] <= 30)

    print("\n== 5. 无解场景：拖到第 28 秒重排（C 总时长 8，窗口止于 30） ==")
    status, st = call("POST", "/api/develop/plan", {"current_second": 28})
    dev = st["developing"]
    check("报告无解", status == 200 and dev["feasible"] is False)
    check("旧排单撤下（scheduled_count=0）", dev["scheduled_count"] == 0)
    c = next(x for x in dev["strips"] if x["label"] == "C")
    check("未入盘的 C 不再带排单时刻", "enter_dev" not in c)
    check("已登记的 A/B 入盘时刻保留",
          all(x["registered"] and x["actual_enter"] is not None
              for x in dev["strips"] if x["label"] in ("A", "B")))
    # 撤下 C 后重新排：无待排条，恢复 feasible
    status, st = call("DELETE", f"/api/develop/strips/{ids['C']}")
    check("撤下未入盘的 C 成功", status == 200)
    status, st = call("POST", "/api/develop/plan", {"current_second": 28})
    dev = st["developing"]
    check("撤下后无待排条，feasible 恢复", dev["feasible"] and dev["pending_count"] == 0)

    print("\n== 6. 刷新（重新 GET）一致 ==")
    _, s1 = call("GET", "/api/state")
    _, s2 = call("GET", "/api/state")
    d1, d2 = s1["developing"], s2["developing"]
    check("两次拉取的登记/排单数据一致",
          [(x["id"], x["actual_enter"]) for x in d1["strips"]]
          == [(x["id"], x["actual_enter"]) for x in d2["strips"]]
          and d1["current_second"] == d2["current_second"])

    print("\n== 7. 重启（同库新建无内存状态应用对象）后接着排 ==")
    db_path = os.environ["DB_PATH"]
    # 沙箱里依赖装在独立 target 目录（PYTHONPATH），脚本内显式补上
    extra = os.environ.get("EXTRA_PYTHONPATH")
    if extra and extra not in sys.path:
        sys.path.insert(0, extra)
    if "/workspace" not in sys.path:
        sys.path.insert(0, "/workspace")
    from app import create_app
    fresh = create_app(db_path=db_path)
    with fresh.test_client() as fc:
        rv = fc.get("/api/state")
        after = json.loads(rv.data.decode())["developing"]
        check("重启后登记时刻仍在",
              all(x["registered"] for x in after["strips"]))
        # 重新加一条试条并接着排
        rv = fc.post("/api/develop/strips", json={
            "label": "D", "dev_seconds": 2, "stop_seconds": 2,
            "earliest": 0, "latest_leave": 60})
        check("重启后可继续录入", rv.status_code == 200)
        rv = fc.post("/api/develop/plan", json={"current_second": 28})
        dev = rv.get_json()["developing"]
        check("重启后接着排出 D 的方案",
              dev["feasible"] and dev["scheduled_count"] == 1)
        d = next(x for x in dev["strips"] if x["label"] == "D")
        check("D 排在当前秒之后且满足时限",
              d["enter_dev"] >= 28 and d["leave_stop"] <= 60)

    print("\n" + ("全部通过 ✅" if ok else "存在失败 ❌"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
