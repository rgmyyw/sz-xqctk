"""调度: 每月重提槽位 (次日/跨月推进)、定时重提失败 1 小时重试且每天最多 3 次、密码错误即停、每日同步、摇号日晚上加查、后台线程可启停。"""
from datetime import datetime, timedelta, timezone

import pytest

from app.scheduler import RETRY_MINUTES, Scheduler, next_occurrence
from app.store import Store
from tests.test_store import KEY

TZ = timezone(timedelta(hours=8))


def at(s):
    return datetime.fromisoformat(s).replace(tzinfo=TZ)


class FakeRunner:
    def __init__(self):
        self.calls = []

    def run(self, account_id, task, trigger="manual"):
        self.calls.append((account_id, task, trigger))
        return {"status": "success"}


def make(tmp_path):
    store = Store(tmp_path / "t.sqlite3", cred_key=KEY)
    store.init()
    runner = FakeRunner()
    now = {"v": at("2026-12-18T10:00:00")}
    sched = Scheduler(store, runner, clock=lambda: now["v"])
    return store, runner, sched, now


def test_next_occurrence():
    assert next_occurrence(2, 9, 30, at("2026-12-01T10:00:00")).isoformat() == "2026-12-02T09:30:00+08:00"
    assert next_occurrence(2, 9, 30, at("2026-12-02T09:00:00")).isoformat() == "2026-12-02T09:30:00+08:00"
    assert next_occurrence(2, 9, 30, at("2026-12-02T09:30:00")).isoformat() == "2027-01-02T09:30:00+08:00"
    assert next_occurrence(2, 9, 30, at("2026-12-18T10:00:00")).isoformat() == "2027-01-02T09:30:00+08:00"
    assert next_occurrence(28, 23, 0, at("2026-12-31T23:30:00")).isoformat() == "2027-01-28T23:00:00+08:00"


def test_plan_new_account(tmp_path):
    store, runner, sched, now = make(tmp_path)
    a = store.create_account(label="a", phone="13800000000", password="p")
    assert sched.plan_account(a.id) == "2027-01-02T09:30:00+08:00"
    now["v"] = at("2026-12-01T08:00:00")
    assert sched.plan_account(a.id) == "2026-12-02T09:30:00+08:00"
    # 改了槽位时间后重新规划
    store.update_account(a.id, schedule_day=20, schedule_hour=18, schedule_minute=15)
    assert sched.plan_account(a.id) == "2026-12-20T18:15:00+08:00"


def recorded_run(store, account_id, started, *, task="reapply", trigger="schedule", status="error"):
    rid = store.create_run(account_id, "a", task=task, trigger=trigger, now=started)
    store.finish_run(rid, status, finished_at=started)


def test_plan_keeps_slot_unless_reapply_already_ran_today(tmp_path):
    store, runner, sched, now = make(tmp_path)
    now["v"] = at("2026-12-02T08:30:00")
    a = store.create_account(label="a", phone="13800000000", password="p")
    # 当天只跑过同步 (比如每日同步之后容器重启): 当月槽位保留, 不能被同步吃掉
    recorded_run(store, a.id, "2026-12-02T08:00:00+08:00", task="sync", trigger="daily", status="success")
    store.set_state(a.id, last_run_at="2026-12-02T08:00:05+08:00", state="ok")
    assert sched.plan_account(a.id) == "2026-12-02T09:30:00+08:00"
    # 当天手动重提过: 不再重复跑当天槽位
    recorded_run(store, a.id, "2026-12-02T08:40:00+08:00", trigger="manual", status="success")
    assert sched.plan_account(a.id) == "2027-01-02T09:30:00+08:00"


def test_plan_retries_failed_slot_hourly_up_to_three(tmp_path):
    store, runner, sched, now = make(tmp_path)
    now["v"] = at("2026-12-02T09:31:00")
    a = store.create_account(label="a", phone="13800000000", password="p")
    recorded_run(store, a.id, "2026-12-02T09:30:00+08:00")  # 当月槽位刚失败
    assert sched.plan_account(a.id) == "2026-12-02T10:31:00+08:00"
    # 等待重试期间跑了一次手动同步: 重试链不被打断
    recorded_run(store, a.id, "2026-12-02T09:40:00+08:00", task="sync", trigger="manual", status="success")
    assert sched.plan_account(a.id) == "2026-12-02T10:31:00+08:00"
    now["v"] = at("2026-12-02T11:40:00")
    for h in ("10:31", "11:30"):
        recorded_run(store, a.id, f"2026-12-02T{h}:00+08:00")
    assert sched.plan_account(a.id) == "2027-01-02T09:30:00+08:00"  # 当天已失败 3 次, 等下个月


def test_failed_sync_or_manual_run_is_not_retried_as_reapply(tmp_path):
    """只有「定时重提」失败才 1 小时后重试; 同步失败、手动重提失败都不能变成一次计划外的取消重提。"""
    store, runner, sched, now = make(tmp_path)
    now["v"] = at("2026-12-15T10:00:00")
    a = store.create_account(label="a", phone="13800000000", password="p")
    for task, trigger in (("sync", "daily"), ("sync", "manual"), ("reapply", "manual")):
        recorded_run(store, a.id, "2026-12-15T09:00:00+08:00", task=task, trigger=trigger)
        store.set_state(a.id, state="error")
        assert sched.plan_account(a.id) == "2027-01-02T09:30:00+08:00", (task, trigger)


def test_password_error_suspends_automatic_runs(tmp_path):
    """密码错误即停: 不重试、不跑每日同步, 残留的到期时间也不会触发; 用户处理后才恢复。"""
    store, runner, sched, now = make(tmp_path)
    store.set_setting("daily_sync", {"enabled": True, "time": "09:00"})
    now["v"] = at("2026-12-02T10:00:00")
    a = store.create_account(label="a", phone="13800000000", password="p")
    recorded_run(store, a.id, "2026-12-02T09:30:00+08:00")
    store.set_state(a.id, state="auth_error", next_run_at="2026-12-02T09:30:00+08:00")  # 槽位时间已过
    assert store.list_due_accounts(now["v"].isoformat()) == []  # 残留的到期时间不触发
    assert sched.due_syncs(now["v"]) == [] and sched.tick() == [] and runner.calls == []
    assert sched.plan_account(a.id) is None and store.get_state(a.id).next_run_at is None
    # 更新密码后 (状态清掉) 当天槽位仍会补跑
    store.set_state(a.id, state="idle")
    assert sched.plan_account(a.id) == "2026-12-02T11:00:00+08:00"


def test_tick_runs_due_monthly_and_replans(tmp_path):
    store, runner, sched, now = make(tmp_path)
    store.set_setting("daily_sync", {"enabled": False, "time": "09:00"})  # 本用例只看月度槽位
    a = store.create_account(label="a", phone="13800000000", password="p")
    b = store.create_account(label="b", phone="13900000000", password="p")
    store.set_state(a.id, next_run_at="2026-12-18T09:00:00+08:00")
    store.set_state(b.id, next_run_at="2026-12-19T09:00:00+08:00")
    assert sched.tick() == [a.id]
    assert runner.calls == [(a.id, "reapply", "schedule")]
    assert store.get_state(a.id).next_run_at == "2027-01-02T09:30:00+08:00"
    assert store.get_state(b.id).next_run_at == "2026-12-19T09:00:00+08:00"
    assert sched.tick() == [] and len(runner.calls) == 1


def test_tick_daily_sync_after_time_once_per_day(tmp_path):
    store, runner, sched, now = make(tmp_path)
    a = store.create_account(label="a", phone="13800000000", password="p")
    store.set_setting("daily_sync", {"enabled": True, "time": "09:00"})
    now["v"] = at("2026-12-18T08:59:00")
    assert sched.tick() == []
    now["v"] = at("2026-12-18T09:00:00")
    assert sched.tick() == [a.id] and runner.calls == [(a.id, "sync", "daily")]
    assert store.get_state(a.id).next_run_at == "2027-01-02T09:30:00+08:00"  # 同步结束后同样重新规划
    # 模拟同步已写入 last_sync_at
    store.set_state(a.id, last_sync_at="2026-12-18T09:00:05+08:00")
    assert sched.tick() == [] and len(runner.calls) == 1
    store.set_setting("daily_sync", {"enabled": False, "time": "09:00"})
    now["v"] = at("2026-12-19T09:00:00")
    assert sched.tick() == []


def test_failed_auto_sync_is_not_retried_until_the_next_slot(tmp_path):
    """自动同步失败不重试, 每账号每个时点最多一次 (设计纪律: 只有「定时重提」失败才重试)。
    曾经: last_sync_at 只在成功时写回, 失败的同步每个轮询 (30 秒) 都被重新选中 —— 部署实例一晚上
    记了 58 条同一条错误的失败记录; 要不是当时错在任何网络请求之前, 就是每 30 秒敲一轮官网登录。"""
    store, runner, sched, now = make(tmp_path)
    a = store.create_account(label="a", phone="13800000000", password="p")
    now["v"] = at("2026-12-18T09:00:00")
    assert sched.tick() == [a.id]
    recorded_run(store, a.id, "2026-12-18T09:00:05+08:00", task="sync", trigger="daily")  # 这次失败了
    store.set_state(a.id, state="error")
    now["v"] = at("2026-12-18T09:00:30")  # 下一个轮询
    assert sched.tick() == [] and runner.calls == [(a.id, "sync", "daily")]
    now["v"] = at("2026-12-18T23:00:00")  # 当天晚些时候 (比如容器重启过) 也一样
    assert sched.tick() == [] and len(runner.calls) == 1
    now["v"] = at("2026-12-19T09:00:00")  # 第二天的时点照常
    assert sched.tick() == [a.id] and len(runner.calls) == 2


def test_failed_morning_sync_does_not_block_the_evening_check(tmp_path):
    """摇号日: 早上那次失败了, 不影响 19:30 的加查 (它的有效线是 18 点); 加查自己也只跑一次。"""
    store, runner, sched, now = make(tmp_path)
    a = store.create_account(label="a", phone="13800000000", password="p")
    recorded_run(store, a.id, "2026-12-26T09:00:05+08:00", task="sync", trigger="daily")
    store.set_state(a.id, state="error")
    now["v"] = at("2026-12-26T19:30:00")
    assert sched.tick() == [a.id] and runner.calls == [(a.id, "sync", "result")]
    recorded_run(store, a.id, "2026-12-26T19:30:05+08:00", task="sync", trigger="result")  # 加查也失败了
    now["v"] = at("2026-12-26T19:31:00")
    assert sched.tick() == [] and len(runner.calls) == 1


def test_failed_manual_sync_does_not_use_up_the_automatic_slot(tmp_path):
    """手动同步是用户自己点的, 不占自动同步的次数: 时点到了照样自动同步一次 (手动同步成功过则算, 由 last_sync_at 体现)。"""
    store, runner, sched, now = make(tmp_path)
    a = store.create_account(label="a", phone="13800000000", password="p")
    recorded_run(store, a.id, "2026-12-18T08:30:00+08:00", task="sync", trigger="manual")
    store.set_state(a.id, state="error")
    now["v"] = at("2026-12-18T09:00:00")
    assert sched.tick() == [a.id] and runner.calls == [(a.id, "sync", "daily")]


def test_disabled_and_running_accounts_not_picked(tmp_path):
    store, runner, sched, now = make(tmp_path)
    a = store.create_account(label="a", phone="13800000000", password="p")
    store.set_setting("daily_sync", {"enabled": True, "time": "09:00"})
    store.update_account(a.id, enabled=False)
    assert sched.tick() == []
    store.update_account(a.id, enabled=True)
    store.set_state(a.id, state="running")
    assert sched.tick() == []


def test_background_thread_start_stop(tmp_path):
    store, runner, sched, now = make(tmp_path)
    store.set_setting("daily_sync", {"enabled": False, "time": "09:00"})
    a = store.create_account(label="a", phone="13800000000", password="p")
    store.set_state(a.id, next_run_at="2026-12-18T09:00:00+08:00")
    fast = Scheduler(store, runner, interval=0.05, clock=lambda: now["v"])
    fast.start()
    import time

    deadline = time.time() + 5
    while not runner.calls and time.time() < deadline:
        time.sleep(0.02)
    fast.stop()
    assert runner.calls == [(a.id, "reapply", "schedule")]
    assert not fast.is_alive()


def test_monthly_run_counts_as_synced_for_daily(tmp_path):
    store, runner, sched, now = make(tmp_path)
    a = store.create_account(label="a", phone="13800000000", password="p")
    store.set_state(a.id, next_run_at="2026-12-18T09:00:00+08:00")
    sched.tick()  # 10:00 已过每日同步时间, 但月度任务刚跑过 (内含同步), 不重复
    assert runner.calls == [(a.id, "reapply", "schedule")]


@pytest.mark.parametrize("day", [26, 27, 28])
def test_result_evening_sync_on_draw_days(tmp_path, day):
    """官网摇号日 (26 日, 非工作日顺延) 18 点后才出结果: 26-28 日 19:30 各加查一次, 结果当晚就能推送。"""
    store, runner, sched, now = make(tmp_path)
    a = store.create_account(label="a", phone="13800000000", password="p")
    store.set_state(a.id, last_sync_at=f"2026-12-{day}T09:00:05+08:00")  # 当天早上已经同步过
    now["v"] = at(f"2026-12-{day}T19:29:00")
    assert sched.tick() == []
    now["v"] = at(f"2026-12-{day}T19:30:00")
    assert sched.tick() == [a.id] and runner.calls == [(a.id, "sync", "result")]


@pytest.mark.parametrize("day", [25, 29])
def test_no_evening_sync_on_ordinary_days(tmp_path, day):
    store, runner, sched, now = make(tmp_path)
    a = store.create_account(label="a", phone="13800000000", password="p")
    store.set_state(a.id, last_sync_at=f"2026-12-{day}T09:00:05+08:00")
    now["v"] = at(f"2026-12-{day}T19:30:00")
    assert sched.tick() == [] and runner.calls == []


def test_result_evening_sync_skipped_if_synced_after_results_published(tmp_path):
    """18 点出结果之后已经同步过 (比如手动点过), 当晚不再重复登录; 18 点之前同步的不算。"""
    store, runner, sched, now = make(tmp_path)
    a = store.create_account(label="a", phone="13800000000", password="p")
    store.set_state(a.id, last_sync_at="2026-12-26T19:00:05+08:00")
    now["v"] = at("2026-12-26T19:30:00")
    assert sched.tick() == [] and runner.calls == []
    store.set_state(a.id, last_sync_at="2026-12-26T17:59:05+08:00")
    assert sched.tick() == [a.id] and runner.calls == [(a.id, "sync", "result")]


def test_result_evening_sync_follows_daily_sync_switch(tmp_path):
    """关掉自动同步就是一次都不自动登录: 摇号日晚上也不加查。"""
    store, runner, sched, now = make(tmp_path)
    store.set_setting("daily_sync", {"enabled": False, "time": "09:00"})
    store.create_account(label="a", phone="13800000000", password="p")
    now["v"] = at("2026-12-26T19:30:00")
    assert sched.tick() == [] and runner.calls == []
