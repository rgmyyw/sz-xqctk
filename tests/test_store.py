"""SQLite 存储层: 账号 CRUD、凭据加密落盘、运行记录/步骤、快照与状态变迁、到期查询。"""
import sqlite3

import pytest

from app.xqctk.crypto import derive_key, decrypt_secret
from app.store import Store

KEY = derive_key("s" * 64, "cred")


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "t.sqlite3", cred_key=KEY)
    s.init()
    return s


def _acct(store, **kw):
    base = dict(label="我的账号", phone="13800000000", password="Dummy123456")
    base.update(kw)
    return store.create_account(**base)


def test_schema_init_is_idempotent(tmp_path):
    s = Store(tmp_path / "t.sqlite3", cred_key=KEY)
    s.init(); s.init()
    assert s.query_one("SELECT value FROM meta WHERE key='schema_version'")["value"] == "1"


def test_account_password_is_encrypted_at_rest(store, tmp_path):
    a = _acct(store)
    assert a.id and a.phone == "13800000000" and a.reg_type == "PTC" and a.enabled is True
    assert (a.schedule_day, a.schedule_hour, a.schedule_minute) == (2, 9, 30)
    assert store.get_password(a.id) == "Dummy123456"
    raw = (tmp_path / "t.sqlite3").read_bytes()
    assert b"Dummy123456" not in raw
    row = store.get_account(a.id)
    assert row.password_enc and decrypt_secret(KEY, row.password_enc) == "Dummy123456"


def test_update_password_only_when_given(store):
    a = _acct(store)
    store.update_account(a.id, label="新名字")
    assert store.get_account(a.id).label == "新名字"
    assert store.get_password(a.id) == "Dummy123456"
    store.update_account(a.id, password="N3wPass!")
    assert store.get_password(a.id) == "N3wPass!"


def test_duplicate_phone_rejected(store):
    _acct(store)
    with pytest.raises(ValueError):
        _acct(store, phone="13800000000")


def test_list_and_delete_account_cascades(store):
    a = _acct(store)
    run = store.create_run(a.id, a.label, task="reapply", trigger="manual")
    store.add_step(run, "登录", "ok", "done")
    store.record_snapshot(a.id, run, {"status": "指标失效", "code": "1"})
    store.record_status_change(a.id, "", "指标失效", code="1")
    assert [x.id for x in store.list_accounts()] == [a.id]
    store.delete_account(a.id)
    assert store.list_accounts() == []
    assert store.list_runs() == []
    assert store.list_snapshots(a.id) == []
    assert store.list_status_changes(a.id) == []


def test_runs_and_steps(store):
    a = _acct(store)
    run = store.create_run(a.id, a.label, task="sync", trigger="schedule")
    store.add_step(run, "登录", "ok", "成功")
    store.add_step(run, "读取管理页", "ok", "状态: 新申请")
    store.finish_run(run, "success", summary="已同步")
    r = store.get_run(run)
    assert r.status == "success" and r.finished_at and r.task == "sync"
    steps = store.get_run_steps(run)
    assert [(s.seq, s.name, s.status) for s in steps] == [(1, "登录", "ok"), (2, "读取管理页", "ok")]


def test_list_runs_filters_and_orders_newest_first(store):
    a1 = _acct(store)
    a2 = _acct(store, label="二号", phone="13900000000")
    r1 = store.create_run(a1.id, a1.label, task="sync", trigger="manual")
    r2 = store.create_run(a2.id, a2.label, task="reapply", trigger="schedule")
    r3 = store.create_run(a1.id, a1.label, task="reapply", trigger="schedule")
    assert [r.id for r in store.list_runs()] == [r3, r2, r1]
    assert [r.id for r in store.list_runs(account_id=a1.id)] == [r3, r1]
    assert [r.id for r in store.list_runs(limit=2)] == [r3, r2]


def test_state_and_due_accounts(store):
    a = _acct(store)
    assert store.list_due_accounts("2026-12-18T09:30:00+08:00") == []
    store.set_state(a.id, next_run_at="2026-12-18T09:00:00+08:00", state="idle")
    due = store.list_due_accounts("2026-12-18T09:30:00+08:00")
    assert [x.id for x in due] == [a.id]
    assert store.list_due_accounts("2026-12-18T08:00:00+08:00") == []
    store.update_account(a.id, enabled=False)
    assert store.list_due_accounts("2026-12-18T10:30:00+08:00") == []
    store.update_account(a.id, enabled=True)
    store.set_state(a.id, state="running")
    assert store.list_due_accounts("2026-12-18T10:30:00+08:00") == []


def test_active_run_guard(store):
    a = _acct(store)
    assert store.active_run(a.id) is None
    r = store.create_run(a.id, a.label, task="sync", trigger="manual")
    assert store.active_run(a.id).id == r
    store.finish_run(r, "error", error="boom")
    assert store.active_run(a.id) is None


def test_status_change_recorded_only_on_change(store):
    a = _acct(store)
    run = store.create_run(a.id, a.label, task="sync", trigger="manual")
    store.record_status_change(a.id, "", "新申请", code="111")
    store.record_status_change(a.id, "新申请", "新申请", code="111")
    store.record_status_change(a.id, "新申请", "审核通过", code="111")
    ch = store.list_status_changes(a.id)
    assert [(c.old, c.new) for c in ch] == [("新申请", "审核通过"), ("", "新申请")]  # 新的在前


def test_settings_roundtrip(store):
    store.set_setting("notify", {"type": "webhook", "url": "https://x"})
    assert store.get_setting("notify") == {"type": "webhook", "url": "https://x"}
    assert store.get_setting("missing", 3) == 3


def test_concurrent_connections_use_wal(store):
    mode = store.query_one("PRAGMA journal_mode")["journal_mode"]
    assert mode == "wal"


def test_recover_stale_runs(store):
    a = _acct(store)
    r = store.create_run(a.id, a.label, task="sync", trigger="schedule")
    store.set_state(a.id, state="running")
    b = _acct(store, label="二号", phone="13900000000")
    store.set_state(b.id, state="running")  # 没有 run 记录却卡在 running
    assert store.recover_stale_runs("2026-12-18T10:00:00+08:00") == 1
    run = store.get_run(r)
    assert run.status == "error" and "中断" in run.error and run.finished_at
    assert store.get_state(a.id).state == "error" and store.get_state(b.id).state == "idle"
    assert store.active_run(a.id) is None
