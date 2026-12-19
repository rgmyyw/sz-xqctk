"""SQLite 存储层 (标准库 sqlite3, WAL, 每次操作短连接, 可跨线程使用)。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .xqctk.crypto import decrypt_secret, encrypt_secret

SCHEMA_VERSION = "1"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  label TEXT NOT NULL,
  phone TEXT NOT NULL UNIQUE,
  password_enc TEXT NOT NULL,
  person_type TEXT NOT NULL DEFAULT '',
  reg_type TEXT NOT NULL DEFAULT 'PTC',
  address_override TEXT NOT NULL DEFAULT '',
  post_code_override TEXT NOT NULL DEFAULT '',
  schedule_day INTEGER NOT NULL DEFAULT 2,
  schedule_hour INTEGER NOT NULL DEFAULT 9,
  schedule_minute INTEGER NOT NULL DEFAULT 30,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS account_state (
  account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
  state TEXT NOT NULL DEFAULT 'idle',
  state_text TEXT NOT NULL DEFAULT '',
  last_sync_at TEXT,
  last_run_at TEXT,
  next_run_at TEXT,
  latest_json TEXT
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id INTEGER NOT NULL,
  account_label TEXT NOT NULL,
  task TEXT NOT NULL,
  trigger TEXT NOT NULL,
  status TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  summary TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_runs_account ON runs(account_id, id);
CREATE TABLE IF NOT EXISTS run_steps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  name TEXT NOT NULL,
  status TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_steps_run ON run_steps(run_id, seq);
CREATE TABLE IF NOT EXISTS snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  run_id INTEGER,
  taken_at TEXT NOT NULL,
  data_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snapshots_account ON snapshots(account_id, id);
CREATE TABLE IF NOT EXISTS status_changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  at TEXT NOT NULL,
  old TEXT NOT NULL,
  new TEXT NOT NULL,
  code TEXT NOT NULL DEFAULT ''
);
"""

ACCOUNT_FIELDS = (
    "label", "phone", "person_type", "reg_type", "address_override", "post_code_override",
    "schedule_day", "schedule_hour", "schedule_minute", "enabled",
)


def _now() -> str:
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


class Row(dict):
    """既支持 row["x"] 也支持 row.x, 可直接传给 Jinja2。"""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as e:
            raise AttributeError(name) from e


class Store:
    def __init__(self, path: str | Path, cred_key: bytes) -> None:
        self.path = str(path)
        self.cred_key = cred_key
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)

    # ---------- 基础 ----------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = lambda cur, row: Row(zip([d[0] for d in cur.description], row))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def init(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA)  # executescript 自带提交, 不能包在显式事务里
        finally:
            conn.close()
        self.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', ?) ON CONFLICT(key) DO NOTHING",
            (SCHEMA_VERSION,),
        )

    def query(self, sql: str, params: tuple | list = ()) -> list[Row]:
        conn = self._connect()
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def query_one(self, sql: str, params: tuple | list = ()) -> Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: tuple | list = ()) -> int:
        with self._tx() as conn:
            cur = conn.execute(sql, params)
            return cur.lastrowid or cur.rowcount

    # ---------- 设置 ----------

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.query_one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    # ---------- 账号 ----------

    @staticmethod
    def _public(row: Row | None) -> Row | None:
        if row is not None:
            row["enabled"] = bool(row["enabled"])
        return row

    def list_accounts(self) -> list[Row]:
        rows = self.query(
            "SELECT a.*, s.state, s.state_text, s.last_sync_at, s.last_run_at, s.next_run_at "
            "FROM accounts a LEFT JOIN account_state s ON s.account_id = a.id ORDER BY a.id"
        )
        return [self._public(r) for r in rows]

    def get_account(self, account_id: int) -> Row | None:
        return self._public(self.query_one("SELECT * FROM accounts WHERE id=?", (account_id,)))

    def create_account(self, *, label: str, phone: str, password: str, now: str | None = None, **fields) -> Row:
        now = now or _now()
        cols = ["label", "phone", "password_enc", "created_at", "updated_at"] + [k for k in ACCOUNT_FIELDS if k in fields]
        vals: list[Any] = [label.strip(), phone.strip(), encrypt_secret(self.cred_key, password), now, now]
        vals += [int(fields[k]) if k in ("schedule_day", "schedule_hour", "schedule_minute", "enabled") else str(fields[k]) for k in ACCOUNT_FIELDS if k in fields]
        try:
            with self._tx() as conn:
                aid = conn.execute(
                    f"INSERT INTO accounts({','.join(cols)}) VALUES({','.join('?' * len(cols))})", vals
                ).lastrowid
                conn.execute("INSERT INTO account_state(account_id) VALUES(?)", (aid,))
        except sqlite3.IntegrityError as e:
            raise ValueError(f"账号保存失败: {e}") from e
        return self.get_account(aid)

    def update_account(self, account_id: int, password: str | None = None, now: str | None = None, **fields) -> Row | None:
        now = now or _now()
        sets, vals = [], []
        for k in ACCOUNT_FIELDS:
            if k not in fields:
                continue
            v = fields[k]
            sets.append(f"{k}=?")
            vals.append(int(v) if k in ("schedule_day", "schedule_hour", "schedule_minute", "enabled") else str(v or ""))
        if password:
            sets.append("password_enc=?")
            vals.append(encrypt_secret(self.cred_key, password))
        if sets:
            sets.append("updated_at=?")
            vals.append(now)
            self.execute(f"UPDATE accounts SET {', '.join(sets)} WHERE id=?", [*vals, account_id])
        return self.get_account(account_id)

    def delete_account(self, account_id: int) -> None:
        """连同运行记录/步骤一并删除; 快照与状态变迁由外键级联。"""
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM run_steps WHERE run_id IN (SELECT id FROM runs WHERE account_id=?)", (account_id,)
            )
            conn.execute("DELETE FROM runs WHERE account_id=?", (account_id,))
            conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))

    def get_password(self, account_id: int) -> str:
        row = self.query_one("SELECT password_enc FROM accounts WHERE id=?", (account_id,))
        if not row:
            raise KeyError(account_id)
        return decrypt_secret(self.cred_key, row["password_enc"])

    # ---------- 状态 ----------

    def set_state(self, account_id: int, **fields) -> None:
        allowed = ("state", "state_text", "last_sync_at", "last_run_at", "next_run_at", "latest_json")
        cols = [k for k in allowed if k in fields]
        if not cols:
            return
        vals = [fields[k] for k in cols]
        self.execute(
            "INSERT INTO account_state(account_id, " + ", ".join(cols) + ") VALUES(?"
            + ", ?" * len(cols) + ") ON CONFLICT(account_id) DO UPDATE SET "
            + ", ".join(f"{c}=excluded.{c}" for c in cols),
            [account_id, *vals],
        )

    def get_state(self, account_id: int) -> Row | None:
        return self.query_one("SELECT * FROM account_state WHERE account_id=?", (account_id,))

    def list_due_accounts(self, now: str) -> list[Row]:
        """到期的月度槽位。auth_error (密码错误) 一律不触发, 哪怕残留着到期时间。"""
        rows = self.query(
            "SELECT a.*, s.state, s.next_run_at FROM accounts a JOIN account_state s ON s.account_id = a.id "
            "WHERE a.enabled=1 AND s.state NOT IN ('running', 'auth_error') AND s.next_run_at IS NOT NULL AND s.next_run_at <= ? "
            "ORDER BY s.next_run_at",
            (now,),
        )
        return [self._public(r) for r in rows]

    # ---------- 运行记录 ----------

    def create_run(self, account_id: int, account_label: str, *, task: str, trigger: str, now: str | None = None) -> int:
        now = now or _now()
        return self.execute(
            "INSERT INTO runs(account_id, account_label, task, trigger, status, started_at) VALUES(?, ?, ?, ?, 'running', ?)",
            (account_id, account_label, task, trigger, now),
        )

    def finish_run(self, run_id: int, status: str, *, finished_at: str | None = None, summary: str = "", error: str = "") -> None:
        finished_at = finished_at or _now()
        self.execute(
            "UPDATE runs SET status=?, finished_at=?, summary=?, error=? WHERE id=?",
            (status, finished_at, summary, error, run_id),
        )

    def add_step(self, run_id: int, name: str, status: str, detail: str = "", at: str | None = None) -> None:
        at = at or _now()
        seq = (self.query_one("SELECT COALESCE(MAX(seq), 0) AS n FROM run_steps WHERE run_id=?", (run_id,)) or {"n": 0})["n"] + 1
        self.execute(
            "INSERT INTO run_steps(run_id, seq, name, status, detail, at) VALUES(?, ?, ?, ?, ?, ?)",
            (run_id, seq, name, status, detail[:2000], at),
        )

    def get_run(self, run_id: int) -> Row | None:
        return self.query_one("SELECT * FROM runs WHERE id=?", (run_id,))

    def get_run_steps(self, run_id: int) -> list[Row]:
        return self.query("SELECT * FROM run_steps WHERE run_id=? ORDER BY seq", (run_id,))

    def list_runs(self, account_id: int | None = None, limit: int = 100) -> list[Row]:
        if account_id is None:
            return self.query("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))
        return self.query("SELECT * FROM runs WHERE account_id=? ORDER BY id DESC LIMIT ?", (account_id, limit))

    def active_run(self, account_id: int) -> Row | None:
        return self.query_one("SELECT * FROM runs WHERE account_id=? AND status='running' ORDER BY id DESC LIMIT 1", (account_id,))

    def recover_stale_runs(self, now: str | None = None) -> int:
        """进程重启后, 把上次残留的 running 记录标成失败, 否则账号会被永久判定为「运行中」。"""
        now = now or _now()
        rows = self.query("SELECT * FROM runs WHERE status='running'")
        with self._tx() as conn:
            for r in rows:
                conn.execute(
                    "UPDATE runs SET status='error', finished_at=?, error=? WHERE id=?",
                    (now, "进程重启, 任务中断 (官网侧可能已执行部分步骤, 请核对申请状态)", r["id"]),
                )
                conn.execute(
                    "UPDATE account_state SET state='error', state_text=? WHERE account_id=? AND state='running'",
                    ("任务被进程重启中断, 请核对", r["account_id"]),
                )
            conn.execute("UPDATE account_state SET state='idle', state_text='' WHERE state='running'")
        return len(rows)

    # ---------- 快照与变迁 ----------

    def record_snapshot(self, account_id: int, run_id: int | None, data: dict, taken_at: str | None = None) -> None:
        taken_at = taken_at or _now()
        self.execute(
            "INSERT INTO snapshots(account_id, run_id, taken_at, data_json) VALUES(?, ?, ?, ?)",
            (account_id, run_id, taken_at, json.dumps(data, ensure_ascii=False)),
        )

    def list_snapshots(self, account_id: int, limit: int = 60) -> list[Row]:
        rows = self.query(
            "SELECT * FROM snapshots WHERE account_id=? ORDER BY id DESC LIMIT ?", (account_id, limit)
        )
        for r in rows:
            r["data"] = json.loads(r["data_json"])
        return rows

    def record_status_change(self, account_id: int, old: str | None, new: str | None, *, code: str = "", at: str | None = None) -> bool:
        at = at or _now()
        old, new = old or "", new or ""
        if not new or old == new:
            return False
        self.execute(
            "INSERT INTO status_changes(account_id, at, old, new, code) VALUES(?, ?, ?, ?, ?)",
            (account_id, at, old, new, code or ""),
        )
        return True

    def list_status_changes(self, account_id: int, limit: int = 100) -> list[Row]:
        return self.query("SELECT * FROM status_changes WHERE account_id=? ORDER BY id DESC LIMIT ?", (account_id, limit))
