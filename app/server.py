"""Flask 应用：开晒设置、操作上报（幂等）、状态查询。

操作以「服务器受理时刻」为准：写入事务内取 time.time()，
同一 client_token 的重发直接返回原记录，绝不记第二次。
"""
from __future__ import annotations

import math
import os
import time
import uuid

from flask import Flask, jsonify, render_template, request

from . import db as dbmod
from .developing import MAX_STRIPS, Block, Strip, plan
from .exposure import (
    ALL_OPS,
    COVER,
    LIGHT_OFF,
    LIGHT_OPS,
    LIGHT_ON,
    MASK_OPS,
    UNCOVER,
    Event,
    compute_states,
    next_cover,
)

MIN_CELLS = 2
MAX_CELLS = 8
MAX_LABEL_LEN = 40


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DB_PATH"] = db_path or os.environ.get(
        "DB_PATH", "/data/strip.db"
    )
    dbmod.init_app(app)

    # ---------- 页面 ----------
    @app.get("/")
    def index():
        return render_template("index.html")

    # ---------- 试条设置 / 重置 ----------
    @app.post("/api/strip")
    def configure_strip():
        payload = request.get_json(silent=True) or {}
        targets = payload.get("target_seconds")
        if not isinstance(targets, list) or not (
            MIN_CELLS <= len(targets) <= MAX_CELLS
        ):
            return _err(f"格数必须在 {MIN_CELLS}~{MAX_CELLS} 之间"), 400

        clean: list[float] = []
        for i, value in enumerate(targets):
            try:
                seconds = float(value)
            except (TypeError, ValueError):
                return _err(f"第 {i + 1} 格的秒数不是数字"), 400
            if not math.isfinite(seconds) or seconds <= 0:
                return _err(f"第 {i + 1} 格的秒数必须是正数"), 400
            clean.append(seconds)

        conn = dbmod.get_db()
        with dbmod.write_lock:
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM cells")
            conn.execute("DELETE FROM strip")
            conn.execute("DELETE FROM dev_schedule")
            conn.execute("DELETE FROM dev_strips")
            conn.execute("DELETE FROM dev_meta")
            conn.execute(
                "INSERT INTO strip (id, cell_count, created_at) VALUES (1, ?, ?)",
                (len(clean), time.time()),
            )
            conn.executemany(
                "INSERT INTO cells (cell_index, target_seconds) VALUES (?, ?)",
                list(enumerate(clean)),
            )
            conn.commit()
        return jsonify(_state_payload(conn))

    # ---------- 操作上报（幂等） ----------
    @app.post("/api/events")
    def post_event():
        payload = request.get_json(silent=True) or {}
        op = payload.get("op")
        token = payload.get("client_token")
        cell_index = payload.get("cell_index")

        if op not in ALL_OPS:
            return _err(f"未知操作类型: {op!r}"), 400
        if not isinstance(token, str) or not token:
            return _err("缺少 client_token"), 400
        if op in MASK_OPS:
            if not isinstance(cell_index, int) or isinstance(cell_index, bool):
                return _err("遮板操作必须带整数 cell_index"), 400
        elif cell_index is not None:
            return _err("灯操作不允许带 cell_index"), 400

        conn = dbmod.get_db()
        with dbmod.write_lock:
            existing = conn.execute(
                "SELECT id, op, cell_index, client_token, server_ts "
                "FROM events WHERE client_token = ?",
                (token,),
            ).fetchone()
            if existing is not None:
                # 同一次操作重发只记一次：即使后来已有新操作，
                # 也只回原记录，不插入、不改时间。
                return jsonify(
                    {
                        "duplicate": True,
                        "event": _event_dict(existing),
                        "state": _state_payload(conn),
                    }
                )

            strip = conn.execute("SELECT id FROM strip WHERE id = 1").fetchone()
            if strip is None:
                return _err("还没有开晒设置，请先填写各格目标秒数"), 409

            if op in MASK_OPS:
                cell_row = conn.execute(
                    "SELECT cell_index FROM cells WHERE cell_index = ?",
                    (cell_index,),
                ).fetchone()
                if cell_row is None:
                    return _err(f"cell_index={cell_index} 不存在"), 400

            # 受理时刻在写锁内取得，保证与入库顺序一致
            server_ts = time.time()
            cur = conn.execute(
                "INSERT INTO events (op, cell_index, client_token, server_ts) "
                "VALUES (?, ?, ?, ?)",
                (op, cell_index if op in MASK_OPS else None, token, server_ts),
            )
            conn.commit()
            event_id = cur.lastrowid

        row = conn.execute(
            "SELECT id, op, cell_index, client_token, server_ts "
            "FROM events WHERE id = ?",
            (event_id,),
        ).fetchone()
        return jsonify(
            {
                "duplicate": False,
                "event": _event_dict(row),
                "state": _state_payload(conn),
            }
        )

    # ---------- 冲洗排单：试条 ----------
    @app.post("/api/develop/strips")
    def add_dev_strip():
        payload = request.get_json(silent=True) or {}
        parsed, err = _parse_dev_fields(payload)
        if err is not None:
            return _err(err), 400
        label = parsed["label"].strip()
        if not label or len(label) > MAX_LABEL_LEN:
            return _err(f"条号必须是 1~{MAX_LABEL_LEN} 个字符"), 400
        if not parsed["strip"].standalone_feasible():
            return _err(
                "该条自身时限就排不开：两盘总时长超过"
                "「最晚离停显 - 最早入显影」"
            ), 400

        conn = dbmod.get_db()
        with dbmod.write_lock:
            count = conn.execute("SELECT COUNT(*) AS n FROM dev_strips").fetchone()["n"]
            if count >= MAX_STRIPS:
                return _err(f"一批最多排 {MAX_STRIPS} 条"), 400
            dup = conn.execute(
                "SELECT 1 FROM dev_strips WHERE label = ?", (label,)
            ).fetchone()
            if dup is not None:
                return _err(f"条号 {label!r} 已存在"), 400
            cur = conn.execute(
                "INSERT INTO dev_strips (label, dev_seconds, stop_seconds, "
                "earliest, latest_leave) VALUES (?, ?, ?, ?, ?)",
                (
                    label,
                    parsed["dev_seconds"],
                    parsed["stop_seconds"],
                    parsed["earliest"],
                    parsed["latest_leave"],
                ),
            )
            # 试条集合变了，旧排单作废
            conn.execute("DELETE FROM dev_schedule")
            conn.execute(
                "INSERT INTO dev_meta (id, current_second, feasible) "
                "VALUES (1, 0, 1) "
                "ON CONFLICT(id) DO UPDATE SET feasible = 1"
            )
            conn.commit()
            strip_id = cur.lastrowid
        return jsonify(_state_payload(conn))

    @app.delete("/api/develop/strips/<int:strip_id>")
    def delete_dev_strip(strip_id: int):
        conn = dbmod.get_db()
        with dbmod.write_lock:
            row = conn.execute(
                "SELECT id, actual_enter FROM dev_strips WHERE id = ?",
                (strip_id,),
            ).fetchone()
            if row is None:
                return _err("该试条不存在"), 404
            if row["actual_enter"] is not None:
                return _err("已登记入盘的试条不能撤下"), 409
            conn.execute("DELETE FROM dev_strips WHERE id = ?", (strip_id,))
            # 试条集合变了，旧排单作废
            conn.execute("DELETE FROM dev_schedule")
            conn.commit()
        return jsonify(_state_payload(conn))

    # ---------- 冲洗排单：按当前秒重排 ----------
    @app.post("/api/develop/plan")
    def make_dev_plan():
        payload = request.get_json(silent=True) or {}
        current_second = payload.get("current_second")
        if not _is_nonneg_int(current_second):
            return _err("当前秒数必须是非负整数"), 400

        conn = dbmod.get_db()
        with dbmod.write_lock:
            _replan(conn, current_second)
            conn.commit()
        # 排不开是正常业务结果，HTTP 仍 200，feasible 字段区分
        return jsonify(_state_payload(conn))

    # ---------- 冲洗排单：登记实际入盘 ----------
    @app.post("/api/develop/strips/<int:strip_id>/register")
    def register_dev_strip(strip_id: int):
        payload = request.get_json(silent=True) or {}
        actual_enter = payload.get("actual_enter")
        if not _is_nonneg_int(actual_enter):
            return _err("实际入盘秒数必须是非负整数"), 400

        conn = dbmod.get_db()
        with dbmod.write_lock:
            row = conn.execute(
                "SELECT * FROM dev_strips WHERE id = ?", (strip_id,)
            ).fetchone()
            if row is None:
                return _err("该试条不存在"), 404
            if row["actual_enter"] is not None:
                return _err("该试条已登记过入盘时刻"), 409
            if actual_enter < row["earliest"]:
                return _err("实际入盘早于该条最早可入显影时刻"), 400

            leave = actual_enter + row["dev_seconds"] + row["stop_seconds"]
            if leave > row["latest_leave"]:
                return _err("按此刻入盘会晚于最晚须离开停显的时刻"), 400

            new_dev = Block(actual_enter, actual_enter + row["dev_seconds"])
            new_stop = Block(new_dev.end, new_dev.end + row["stop_seconds"])
            for other in conn.execute(
                "SELECT id, actual_enter, dev_seconds, stop_seconds "
                "FROM dev_strips WHERE id != ? AND actual_enter IS NOT NULL",
                (strip_id,),
            ).fetchall():
                other_dev, other_stop = _fixed_blocks(other)
                if _blocks_overlap(new_dev, other_dev):
                    return _err(f"显影盘与已登记的 {other['id']} 号试条占用冲突"), 409
                if _blocks_overlap(new_stop, other_stop):
                    return _err(f"停显盘与已登记的 {other['id']} 号试条占用冲突"), 409

            conn.execute(
                "UPDATE dev_strips SET actual_enter = ? WHERE id = ?",
                (actual_enter, strip_id),
            )
            conn.execute(
                "DELETE FROM dev_schedule WHERE strip_id = ?", (strip_id,)
            )
            # 以实际入盘秒作为新的当前秒，给尚未入盘的试条重排
            _replan(conn, actual_enter)
            conn.commit()
        return jsonify(_state_payload(conn))

    # ---------- 状态查询（每次都从事件流现算） ----------
    @app.get("/api/state")
    def get_state():
        return jsonify(_state_payload(dbmod.get_db()))

    @app.errorhandler(404)
    def not_found(_e):
        return jsonify({"error": "not found"}), 404

    return app


# ---------------- 内部工具 ----------------
def _err(message: str) -> tuple:
    return jsonify({"error": message})


def _is_nonneg_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_pos_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _parse_dev_fields(payload: dict) -> tuple[dict, str | None]:
    """校验排单试条字段；成功返回 ({字段: 值, "strip": Strip}, None)。"""
    label = payload.get("label")
    if not isinstance(label, str):
        return {}, "条号必须是字符串"
    int_fields = (
        "dev_seconds",
        "stop_seconds",
        "earliest",
        "latest_leave",
    )
    clean: dict = {"label": label}
    for name in int_fields:
        value = payload.get(name)
        if name in ("dev_seconds", "stop_seconds"):
            ok = _is_pos_int(value)
            hint = "必须是正整数秒"
        else:
            ok = _is_nonneg_int(value)
            hint = "必须是非负整数秒"
        if not ok:
            return {}, f"{name} {hint}"
        clean[name] = value
    if clean["latest_leave"] < clean["earliest"]:
        return {}, "最晚须离开停显的时刻不能早于最早可入显影时刻"
    clean["strip"] = Strip(
        id=-1,
        label=label.strip(),
        dev_seconds=clean["dev_seconds"],
        stop_seconds=clean["stop_seconds"],
        earliest=clean["earliest"],
        latest_leave=clean["latest_leave"],
    )
    return clean, None


def _blocks_overlap(a: Block, b: Block) -> bool:
    return a.start < b.end and b.start < a.end


def _fixed_blocks(row) -> tuple[Block, Block]:
    dev = Block(row["actual_enter"], row["actual_enter"] + row["dev_seconds"])
    stop = Block(dev.end, dev.end + row["stop_seconds"])
    return dev, stop


def _load_dev_state(conn) -> dict:
    rows = conn.execute(
        "SELECT id, label, dev_seconds, stop_seconds, earliest, latest_leave, "
        "actual_enter FROM dev_strips ORDER BY id"
    ).fetchall()
    sched_rows = conn.execute(
        "SELECT strip_id, enter_dev, enter_stop, leave_stop "
        "FROM dev_schedule ORDER BY strip_id"
    ).fetchall()
    schedule = {r["strip_id"]: r for r in sched_rows}
    meta = conn.execute(
        "SELECT current_second, feasible FROM dev_meta WHERE id = 1"
    ).fetchone()

    strips = []
    fixed: dict[int, tuple[Block, Block]] = {}
    pending: list[Strip] = []
    for r in rows:
        item = {
            "id": r["id"],
            "label": r["label"],
            "dev_seconds": r["dev_seconds"],
            "stop_seconds": r["stop_seconds"],
            "earliest": r["earliest"],
            "latest_leave": r["latest_leave"],
            "actual_enter": r["actual_enter"],
            "registered": r["actual_enter"] is not None,
        }
        if r["actual_enter"] is not None:
            dev, stop = _fixed_blocks(r)
            fixed[r["id"]] = (dev, stop)
            item.update(
                {
                    "enter_dev": dev.start,
                    "enter_stop": dev.end,
                    "leave_stop": stop.end,
                }
            )
        elif r["id"] in schedule:
            s = schedule[r["id"]]
            item.update(
                {
                    "enter_dev": s["enter_dev"],
                    "enter_stop": s["enter_stop"],
                    "leave_stop": s["leave_stop"],
                }
            )
            pending.append(
                Strip(
                    id=r["id"],
                    label=r["label"],
                    dev_seconds=r["dev_seconds"],
                    stop_seconds=r["stop_seconds"],
                    earliest=r["earliest"],
                    latest_leave=r["latest_leave"],
                )
            )
        else:
            pending.append(
                Strip(
                    id=r["id"],
                    label=r["label"],
                    dev_seconds=r["dev_seconds"],
                    stop_seconds=r["stop_seconds"],
                    earliest=r["earliest"],
                    latest_leave=r["latest_leave"],
                )
            )
        strips.append(item)

    makespan = None
    end_candidates = [
        item["leave_stop"] for item in strips if "leave_stop" in item
    ]
    if end_candidates:
        makespan = max(end_candidates)

    return {
        "strips": strips,
        "current_second": meta["current_second"] if meta else 0,
        "feasible": bool(meta["feasible"]) if meta else True,
        "scheduled_count": len(schedule),
        "registered_count": len(fixed),
        "pending_count": len(pending),
        "makespan": makespan,
        "max_strips": MAX_STRIPS,
        "_fixed": fixed,
        "_pending": pending,
    }


def _replan(conn, current_second: int) -> None:
    """按当前秒给所有未入盘试条重排，结果写入 dev_schedule。

    排不开时撤下旧排单（清空 dev_schedule），已登记的入盘时刻原样保留，
    feasible 置 0。必须在写锁内调用。
    """
    state = _load_dev_state(conn)
    result = plan(
        state["_pending"],
        current_second=current_second,
        fixed=state["_fixed"],
    )
    conn.execute("DELETE FROM dev_schedule")
    if result is None:
        feasible = 0
    else:
        feasible = 1
        conn.executemany(
            "INSERT INTO dev_schedule (strip_id, enter_dev, enter_stop, leave_stop) "
            "VALUES (?, ?, ?, ?)",
            [
                (item.id, item.enter_dev, item.enter_stop, item.leave_stop)
                for item in result
            ],
        )
    conn.execute(
        "INSERT INTO dev_meta (id, current_second, feasible) VALUES (1, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET current_second = excluded.current_second, "
        "feasible = excluded.feasible",
        (current_second, feasible),
    )


def _event_dict(row) -> dict:
    return {
        "id": row["id"],
        "op": row["op"],
        "cell_index": row["cell_index"],
        "client_token": row["client_token"],
        "server_ts": row["server_ts"],
    }


def _state_payload(conn) -> dict:
    now = time.time()
    strip = conn.execute(
        "SELECT id, cell_count, created_at FROM strip WHERE id = 1"
    ).fetchone()

    if strip is None:
        return {
            "server_time": now,
            "configured": False,
            "light_on": False,
            "cells": [],
            "next_cover": None,
            "events": [],
            "developing": _empty_dev_payload(),
        }

    target_rows = conn.execute(
        "SELECT cell_index, target_seconds FROM cells ORDER BY cell_index"
    ).fetchall()
    targets = {r["cell_index"]: r["target_seconds"] for r in target_rows}

    event_rows = conn.execute(
        "SELECT id, op, cell_index, client_token, server_ts "
        "FROM events ORDER BY server_ts, id"
    ).fetchall()
    events = [
        Event(
            id=r["id"],
            op=r["op"],
            server_ts=r["server_ts"],
            cell_index=r["cell_index"],
            client_token=r["client_token"],
        )
        for r in event_rows
    ]

    light_on, cells = compute_states(events, targets, now)
    advice = next_cover(light_on, cells, now)

    return {
        "server_time": now,
        "configured": True,
        "cell_count": strip["cell_count"],
        "light_on": light_on,
        "cells": [
            {
                "index": c.index,
                "target_seconds": c.target_seconds,
                "exposed_seconds": c.exposed_seconds,
                "remaining_seconds": c.remaining_seconds,
                "over_seconds": c.over_seconds,
                "reached": c.reached,
                "uncovered": c.uncovered,
            }
            for c in cells
        ],
        "next_cover": advice,
        "events": [_event_dict(r) for r in event_rows],
        "developing": _dev_payload(conn),
    }


def _empty_dev_payload() -> dict:
    return {
        "strips": [],
        "current_second": 0,
        "feasible": True,
        "scheduled_count": 0,
        "registered_count": 0,
        "pending_count": 0,
        "makespan": None,
        "max_strips": MAX_STRIPS,
    }


def _dev_payload(conn) -> dict:
    state = _load_dev_state(conn)
    state.pop("_fixed", None)
    state.pop("_pending", None)
    return state
