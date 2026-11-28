"""SQLite 存储层:建表、从 config.yaml 初始化默认数据、读写设置。"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("GP_CONFIG", ROOT / "config.yaml"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS indices (
    id      TEXT PRIMARY KEY,
    name    TEXT NOT NULL,
    source  TEXT NOT NULL,
    symbol  TEXT NOT NULL,
    sort    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS etfs (
    code      TEXT PRIMARY KEY,
    name      TEXT NOT NULL,
    index_id  TEXT REFERENCES indices(id) ON DELETE CASCADE,   -- 可空:黄金、债券等没有对应指数的 ETF 只算 ETF 盈亏
    show      INTEGER NOT NULL DEFAULT 1      -- 1=在仪表盘卡片/详情页显示;0=隐藏(不影响交易与盈亏统计)
);
CREATE TABLE IF NOT EXISTS prices (
    kind   TEXT NOT NULL,          -- 'index' 或 'etf'
    code   TEXT NOT NULL,          -- 指数 id 或 ETF 代码
    date   TEXT NOT NULL,          -- YYYY-MM-DD
    close  REAL NOT NULL,
    PRIMARY KEY (kind, code, date)
);
CREATE TABLE IF NOT EXISTS trades (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    etf_code  TEXT NOT NULL,
    date      TEXT NOT NULL,
    side      TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    price     REAL NOT NULL,
    qty       REAL NOT NULL,
    fee       REAL NOT NULL DEFAULT 0,
    note      TEXT NOT NULL DEFAULT '',
    index_point REAL                -- 成交时的指数点位(手填,可空;空则自动取参考收盘点位)
);
CREATE TABLE IF NOT EXISTS valuations (            -- 指数估值快照(PE/PB 及百分位,每天一条,来自蛋卷基金)
    index_id    TEXT NOT NULL REFERENCES indices(id) ON DELETE CASCADE,
    date        TEXT NOT NULL,
    pe          REAL, pb REAL,
    pe_pct      REAL, pb_pct REAL,                -- 历史百分位 0~100
    roe         REAL, yield REAL, bond_yield REAL,  -- 百分数
    level       TEXT,                             -- low / mid / high
    PRIMARY KEY (index_id, date)
);
CREATE TABLE IF NOT EXISTS notify_log (            -- 通知发送记录(只保留最近 300 条)
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL,
    kind         TEXT NOT NULL,                  -- tier / move / morning / close / system / test
    title        TEXT NOT NULL,
    text         TEXT NOT NULL,
    channel_id   TEXT NOT NULL DEFAULT '',
    channel_name TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL,                  -- ok / failed / skipped
    error        TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);

-- 交易操作日志:只增不改不删。由触发器记录,所以无论经过页面、接口还是直接改库,每次
-- 新增/修改/删除都会留下完整内容,误删后可以从这里恢复。data 是 JSON(修改时含 old 和 new)。
CREATE TABLE IF NOT EXISTS trade_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    action    TEXT NOT NULL CHECK (action IN ('insert', 'update', 'delete')),
    trade_id  INTEGER NOT NULL,
    data      TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS trade_log_no_update BEFORE UPDATE ON trade_log
BEGIN SELECT RAISE(ABORT, 'trade_log 是只增日志,不允许修改'); END;
CREATE TRIGGER IF NOT EXISTS trade_log_no_delete BEFORE DELETE ON trade_log
BEGIN SELECT RAISE(ABORT, 'trade_log 是只增日志,不允许删除'); END;

CREATE TRIGGER IF NOT EXISTS trades_log_insert AFTER INSERT ON trades
BEGIN
  INSERT INTO trade_log(ts, action, trade_id, data) VALUES (
    datetime('now', 'localtime'), 'insert', NEW.id,
    json_object('etf_code', NEW.etf_code, 'date', NEW.date, 'side', NEW.side, 'price', NEW.price,
                'qty', NEW.qty, 'fee', NEW.fee, 'note', NEW.note, 'index_point', NEW.index_point));
END;
CREATE TRIGGER IF NOT EXISTS trades_log_update AFTER UPDATE ON trades
BEGIN
  INSERT INTO trade_log(ts, action, trade_id, data) VALUES (
    datetime('now', 'localtime'), 'update', NEW.id,
    json_object(
      'old', json_object('etf_code', OLD.etf_code, 'date', OLD.date, 'side', OLD.side, 'price', OLD.price,
                         'qty', OLD.qty, 'fee', OLD.fee, 'note', OLD.note, 'index_point', OLD.index_point),
      'new', json_object('etf_code', NEW.etf_code, 'date', NEW.date, 'side', NEW.side, 'price', NEW.price,
                         'qty', NEW.qty, 'fee', NEW.fee, 'note', NEW.note, 'index_point', NEW.index_point)));
END;
CREATE TRIGGER IF NOT EXISTS trades_log_delete AFTER DELETE ON trades
BEGIN
  INSERT INTO trade_log(ts, action, trade_id, data) VALUES (
    datetime('now', 'localtime'), 'delete', OLD.id,
    json_object('etf_code', OLD.etf_code, 'date', OLD.date, 'side', OLD.side, 'price', OLD.price,
                'qty', OLD.qty, 'fee', OLD.fee, 'note', OLD.note, 'index_point', OLD.index_point));
END;
"""


def load_config() -> dict[str, Any]:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def db_path() -> Path:
    env = os.environ.get("GP_DB")
    if env:
        return Path(env)
    cfg = load_config()
    p = Path(cfg.get("db_path", "data/app.db"))
    return p if p.is_absolute() else ROOT / p


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def session() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_setting(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )


def init_db() -> None:
    """建表;如果还没初始化过,用 config.yaml 里的默认值填充。"""
    cfg = load_config()
    with session() as conn:
        # 迁移要放在建触发器之前:旧库的 trades 表没有 index_point 列,而日志触发器会引用它
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(trades)")}
        if cols and "index_point" not in cols:
            conn.execute("ALTER TABLE trades ADD COLUMN index_point REAL")
        etf_cols = {r["name"] for r in conn.execute("PRAGMA table_info(etfs)")}
        if etf_cols and "show" not in etf_cols:
            conn.execute("ALTER TABLE etfs ADD COLUMN show INTEGER NOT NULL DEFAULT 1")
        # index_id 原来是 NOT NULL,SQLite 不能直接改约束:在一个事务里重建表并拷贝数据(失败整体回滚)
        notnull = {r["name"]: r["notnull"] for r in conn.execute("PRAGMA table_info(etfs)")}
        if notnull.get("index_id"):
            if not conn.in_transaction:
                conn.execute("BEGIN")
            conn.execute("ALTER TABLE etfs RENAME TO etfs_old")
            conn.execute("""CREATE TABLE etfs (
                code TEXT PRIMARY KEY, name TEXT NOT NULL,
                index_id TEXT REFERENCES indices(id) ON DELETE CASCADE,
                show INTEGER NOT NULL DEFAULT 1)""")
            conn.execute("INSERT INTO etfs(code, name, index_id, show) SELECT code, name, index_id, show FROM etfs_old")
            conn.execute("DROP TABLE etfs_old")
        conn.executescript(SCHEMA)
        if get_setting(conn, "seeded") is None:
            for i, idx in enumerate(cfg.get("indices", [])):
                conn.execute(
                    "INSERT OR IGNORE INTO indices(id, name, source, symbol, sort) VALUES(?,?,?,?,?)",
                    (idx["id"], idx["name"], idx["source"], idx["symbol"], i),
                )
                for etf in idx.get("etfs", []):
                    conn.execute(
                        "INSERT OR IGNORE INTO etfs(code, name, index_id) VALUES(?,?,?)",
                        (str(etf["code"]), etf["name"], idx["id"]),
                    )
            set_setting(conn, "tiers", cfg.get("tiers", []))
            set_setting(conn, "notify", cfg.get("notify", {"enabled": False, "type": "wecom", "webhook": ""}))
            set_setting(conn, "seeded", True)
