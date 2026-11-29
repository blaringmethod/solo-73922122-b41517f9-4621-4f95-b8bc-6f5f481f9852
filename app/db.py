"""SQLite 连接与建表。

一张试条 = 一个数据库文件，保存两类数据：
1. strip / cells：格数和每格目标秒数（开晒前填写）；
2. events：灯与遮板的操作流水，幂等键 client_token 加唯一约束。

所有运行状态都可以由 events 重放得到，因此关页 / 重启后接着算
不需要额外的快照表。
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
