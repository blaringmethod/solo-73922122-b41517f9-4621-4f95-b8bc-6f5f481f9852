#!/usr/bin/env python3
"""端到端手工试走脚本：真实起 gunicorn 服务，按真实时钟验证：

1. 开晒设置 2~8 格目标秒数；
2. 两个「标签页」交错提交开灯 / 关灯 / 遮板操作，按服务器受理时刻分段；
3. 只有灯亮且露出的格累计曝光，多曝时长被标出；
4. 同一次操作重发（同 token）只记一次，即使中间已有新操作；
5. 盖板建议给出最先到点的整组格与倒计时；
6. 刷新（重新 GET）与服务重启后从 SQLite 接着算。

只依赖标准库。用法：
    python scripts/walkthrough.py
"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
PORT = int(os.environ.get("WALK_PORT", "8011"))
BASE = f"http://127.0.0.1:{PORT}"

ok = True
step_no = 0


def check(name, cond, detail=""):
    global ok
    step_no_local = ""
    mark = "PASS" if cond else "FAIL"
    if not cond:
        ok = False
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


def event(op, cell=None, token=None):
    """模拟一个标签页提交操作；token 固定即可幂等重发。"""
    body = {"op": op, "client_token": token or str(uuid.uuid4())}
    if cell is not None:
        body["cell_index"] = cell
    return call("POST", "/api/events", body)


def wait_up(timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            call("GET", "/api/state")
            return True
        except OSError:
            time.sleep(0.3)
    return False


def start_server(db_path):
    env = dict(os.environ, DB_PATH=db_path)
    proc = subprocess.Popen(
        [
            str(ROOT / ".venv" / "bin" / "gunicorn"),
            "--bind", f"127.0.0.1:{PORT}",
            "--workers", "1",
            "--threads", "8",
            "app:create_app()",
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if not wait_up():
        out = proc.stdout.read() if proc.stdout else ""
        raise RuntimeError("server did not start:\n" + out)
    return proc


def stop_server(proc):
    try:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
        return True
    except PermissionError:
        # 受限沙箱禁止给子进程发信号；进程随脚本退出由系统回收
        return False
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except PermissionError:
            return False
        return True


def main():
    tmp = tempfile.TemporaryDirectory()
    db_path = os.path.join(tmp.name, "strip.db")
    print(f"== 数据库: {db_path}")

    proc = start_server(db_path)
    try:
        call("GET", "/api/state")  # 预热，避免首个请求的启动开销影响计时断言

        print("\n== 1. 页面与开晒设置 ==")
        with urllib.request.urlopen(BASE + "/", timeout=5) as r:
            html = r.read().decode()
        check("首页返回 HTML", r.status == 200 and "试条" in html)

        status, bad = call("POST", "/api/strip", {"target_seconds": [1]})
        check("1 格被拒绝（要求 2~8 格）", status == 400)
        status, bad = call("POST", "/api/strip", {"target_seconds": [1] * 9})
        check("9 格被拒绝", status == 400)

        targets = [60.0, 60.0, 120.0, 120.0]
        status, state = call("POST", "/api/strip", {"target_seconds": targets})
        check("4 格设置成功", status == 200 and state["cell_count"] == 4)
        check("初始灯灭、全部盖住",
              state["light_on"] is False
              and all(c["uncovered"] is False for c in state["cells"]))

        print("\n== 2. 两标签页交错提交，按受理时刻分段 ==")
        # 标签页 A：开灯、露出 0、1 号
        event("light_on"); time.sleep(0.2)
        event("uncover", cell=0); time.sleep(0.2)
        event("uncover", cell=1)
        time.sleep(1.0)
        # 标签页 B 插入：露出 2、3 号
        event("uncover", cell=2); time.sleep(0.2)
        event("uncover", cell=3)
        time.sleep(1.0)
        # A：盖住 0、1 号（它们各曝约 2 秒）
        event("cover", cell=0)
        event("cover", cell=1)
        time.sleep(1.0)
        # B：关灯；2、3 号各曝约 2 秒
        event("light_off")

        s = call("GET", "/api/state")[1]
        exp = {c["index"]: c["exposed_seconds"] for c in s["cells"]}
        check("灯灭", s["light_on"] is False)
        # 0/1 号先露出（多一个请求往返），且都在 2/3 露出前已开始累计
        check("0/1 号曝光多于 2/3 号（先露出）",
              exp[0] > exp[2] and exp[1] > exp[3],
              f"0={exp[0]:.2f} 1={exp[1]:.2f} 2={exp[2]:.2f} 3={exp[3]:.2f}")
        check("同批格时长接近（0≈1、2≈3）",
              abs(exp[0] - exp[1]) < 0.35 and abs(exp[2] - exp[3]) < 0.35)
        check("各格曝光都在 1.5~3 秒的真实区间内",
              all(1.4 < v < 3.2 for v in exp.values()))
        # 流水按 (server_ts, id) 排序
        ts = [(e["server_ts"], e["id"]) for e in s["events"]]
        check("流水按受理时刻排序", ts == sorted(ts))

        print("\n== 3. 黑暗段不累计；开灯后只有露出格累计 ==")
        time.sleep(1.0)
        event("light_on")          # 0/1 仍盖着，2/3 仍露出
        time.sleep(1.0)
        event("light_off")
        s = call("GET", "/api/state")[1]
        exp2 = {c["index"]: c["exposed_seconds"] for c in s["cells"]}
        check("盖着的 0/1 号不动", abs(exp2[0] - exp[0]) < 0.05)
        check("露出的 2/3 号 +1 秒",
              abs((exp2[2] - exp[2]) - 1.0) < 0.3,
              f"delta2={exp2[2] - exp[2]:.2f}")

        print("\n== 4. 幂等：同 token 重发只记一次（中间已有新操作） ==")
        _, first = event("light_on", token="fixed-token-1")
        first_id = first["event"]["id"]
        event("uncover", cell=0)          # 之后的新操作
        event("uncover", cell=2)
        _, dup = event("light_on", token="fixed-token-1")  # 重发
        check("重发被识别为 duplicate", dup["duplicate"] is True)
        check("重发返回原事件 id", dup["event"]["id"] == first_id)
        s = call("GET", "/api/state")[1]
        check("流水里 light_on 没有新增",
              len([e for e in s["events"] if e["op"] == "light_on"]) == 3)

        print("\n== 5. 盖板建议：最先到点的整组格 + 倒计时 ==")
        # 灯亮；0 与 2 露出。0 号目标 60（已曝约 2.2），2 号目标 120（已曝约 3）
        # => 0 号先到点
        s = call("GET", "/api/state")[1]
        check("灯亮中", s["light_on"] is True)
        check("建议先盖 0 号", s["next_cover"]["cells"] == [0],
              f"cells={s['next_cover']['cells']}")
        c0 = next(c for c in s["cells"] if c["index"] == 0)
        check("倒计时约等于 0 号剩余秒数",
              abs(s["next_cover"]["in_seconds"] - c0["remaining_seconds"]) < 0.2,
              f"in={s['next_cover']['in_seconds']:.1f} "
              f"remaining={c0['remaining_seconds']:.1f}")

        print("\n== 6. 到点未盖：照常累计并标出多曝 ==")
        # 新建一张短目标试条，1 秒到点后故意不盖
        call("POST", "/api/strip", {"target_seconds": [1.0, 100.0]})
        event("light_on")
        event("uncover", cell=0)
        time.sleep(2.2)
        s = call("GET", "/api/state")[1]
        c0 = s["cells"][0]
        check("到点未盖仍在累计", c0["exposed_seconds"] > 2.0,
              f"exposed={c0['exposed_seconds']:.2f}")
        check("多曝时长被标出", c0["over_seconds"] > 1.0 and c0["reached"],
              f"over={c0['over_seconds']:.2f}")
        check("已达标格不再出现在盖板建议",
              s["next_cover"] is None
              or 0 not in s["next_cover"]["cells"])
        event("light_off")

        print("\n== 7. 刷新（重新拉取）状态一致 ==")
        s1 = call("GET", "/api/state")[1]
        time.sleep(0.3)
        s2 = call("GET", "/api/state")[1]
        check("两次拉取的事件数/灯态一致",
              len(s1["events"]) == len(s2["events"])
              and s1["light_on"] == s2["light_on"] is False)

        print("\n== 8. 重启：无内存状态，从 SQLite 接着算 ==")
        before = call("GET", "/api/state")[1]
        # 直接看库文件确认数据落盘
        con = sqlite3.connect(db_path)
        n_events = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        n_cells = con.execute("SELECT COUNT(*) FROM cells").fetchone()[0]
        con.close()
        check("SQLite 中事件与格设置已落盘",
              n_events == len(before["events"]) and n_cells == 2,
              f"events={n_events}, cells={n_cells}")

        stopped = stop_server(proc)
        proc = None
        if stopped:
            # 正常环境：真的杀掉再起一个进程
            proc = start_server(db_path)
            after = call("GET", "/api/state")[1]
            restart_note = "真实进程重启"
        else:
            # 沙箱禁止信号：用同一库文件新建全新应用对象（不带任何内存状态），
            # 走的是与进程重启完全相同的建连 + 重放路径
            from app import create_app
            fresh = create_app(db_path=db_path)
            with fresh.test_client() as c:
                rv = c.get("/api/state")
                after = json.loads(rv.data.decode())
            restart_note = "同库新建应用对象（沙箱禁信号，等价重启）"
        print(f"  （重启方式：{restart_note}）")
        check("重启后试条设置还在", after["configured"] and after["cell_count"] == 2)
        check("重启后事件一条不少",
              len(after["events"]) == len(before["events"]))
        pairs = list(zip(before["cells"], after["cells"]))
        check("重启后逐格已曝时长吻合",
              all(abs(b["exposed_seconds"] - a["exposed_seconds"]) < 0.1
                  for b, a in pairs))

        # 重启后继续操作：0 号仍露出，开灯应继续累计
        base_exp = after["cells"][0]["exposed_seconds"]
        if stopped:
            event("light_on")
            time.sleep(1.0)
            s = call("GET", "/api/state")[1]
        else:
            from app import create_app
            fresh2 = create_app(db_path=db_path)
            with fresh2.test_client() as c:
                rv = c.post("/api/events", json={
                    "op": "light_on", "client_token": str(uuid.uuid4())})
                self_ = json.loads(rv.data.decode())
                time.sleep(1.0)
                s = json.loads(c.get("/api/state").data.decode())
        check("重启后开灯接着累计",
              s["light_on"] is True
              and s["cells"][0]["exposed_seconds"] > base_exp + 0.8,
              f"{base_exp:.2f} -> {s['cells'][0]['exposed_seconds']:.2f}")

    finally:
        if proc is not None:
            stop_server(proc)
        tmp.cleanup()

    print("\n" + ("全部通过 ✅" if ok else "存在失败 ❌"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
