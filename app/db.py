"""SQLite 连接与建表。

一张试条 = 一个数据库文件，保存三类数据：
1. strip / cells：格数和每格目标秒数（开晒前填写）；
2. events：灯与遮板的操作流水，幂等键 client_token 加唯一约束；
3. dev_strips / dev_schedule / dev_meta：冲洗排单（最多 6 条试条），
   已登记的实际入盘秒数固定两盘占用，未入盘试条的排单结果可整体重排。

曝光相关的运行状态可以由 events 重放得到；排单的入盘登记是人工上报的
事实记录，也全部落盘，因此关页 / 重启后接着排不需要内存快照。
"""
from __future__ import annotations

import os
import sqlite3
import threading

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS strip (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    cell_count  INTEGER NOT NULL,
    created_at  REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS cells (
    cell_index     INTEGER PRIMARY KEY,
    target_seconds REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    op           TEXT    NOT NULL,
    cell_index   INTEGER,
    client_token TEXT    NOT NULL UNIQUE,
    server_ts    REAL    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_order
    ON events (server_ts, id);

-- 冲洗排单：一批试条，条号唯一；时刻均为「自本批开始的整秒」
CREATE TABLE IF NOT EXISTS dev_strips (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    label         TEXT    NOT NULL UNIQUE,
    dev_seconds   INTEGER NOT NULL CHECK (dev_seconds > 0),
    stop_seconds  INTEGER NOT NULL CHECK (stop_seconds > 0),
    earliest      INTEGER NOT NULL CHECK (earliest >= 0),
    latest_leave  INTEGER NOT NULL CHECK (latest_leave >= 0),
    actual_enter  INTEGER
);

-- 未入盘试条的当前排单（已登记试条不在此表；无可行解时整表清空）
CREATE TABLE IF NOT EXISTS dev_schedule (
    strip_id    INTEGER PRIMARY KEY
                        REFERENCES dev_strips (id) ON DELETE CASCADE,
    enter_dev   INTEGER NOT NULL CHECK (enter_dev >= 0),
    enter_stop  INTEGER NOT NULL,
    leave_stop  INTEGER NOT NULL
);

-- 排单批次的单值元数据（id 固定为 1）
CREATE TABLE IF NOT EXISTS dev_meta (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    current_second  INTEGER NOT NULL DEFAULT 0,
    feasible        INTEGER NOT NULL DEFAULT 1
);
"""

# 同一进程内所有写入串行化，配合 SQLite 事务，保证两个标签页并发提交时
# 「服务器受理时刻」与入库顺序一致，不会交错出半条事务。
write_lock = threading.Lock()


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        path = current_app.config["DB_PATH"]
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        conn = sqlite3.connect(path, timeout=30)
        conn.row_factory = sqlite3.Row
        # WAL 让重启恢复更稳，外键约束打开
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        g.db = conn
    return g.db


def close_db(_exc=None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db() -> None:
    get_db().executescript(SCHEMA)


def init_app(app) -> None:
    app.teardown_appcontext(close_db)
    with app.app_context():
        init_db()
