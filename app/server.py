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
    }
