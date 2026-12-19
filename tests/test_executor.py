"""串行执行器: 手动与定时共用一把锁, 任何时刻只有一个任务在跑; submit 异步执行; 结束后回调重新规划。"""
import threading
import time

from app.executor import Executor
from app.store import Store
from tests.test_scheduler import FakeRunner
from tests.test_store import KEY


def test_run_holds_global_lock(tmp_path):
    store = Store(tmp_path / "t.sqlite3", cred_key=KEY); store.init()
    runner = FakeRunner(); runner.calls.clear()
    runner_lock = threading.Lock()
    ex = Executor(runner)
    active, peak = [], []

    def job(i):
        with runner_lock:
            active.append(i); peak.append(len(active))
        time.sleep(0.05)
        with runner_lock:
            active.remove(i)
        return {"status": "success"}

    runner.run = lambda account_id, task, trigger="manual": job(account_id)
    threads = [threading.Thread(target=ex.run, args=(i, "sync")) for i in range(4)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert max(peak) == 1
    assert ex.current is None


def test_submit_runs_in_background(tmp_path):
    store = Store(tmp_path / "t.sqlite3", cred_key=KEY); store.init()
    runner = FakeRunner()
    ex = Executor(runner)
    ex.submit(7, "reapply")
    deadline = time.time() + 5
    while not runner.calls and time.time() < deadline:
        time.sleep(0.01)
    assert runner.calls == [(7, "reapply", "manual")]


def test_on_done_called_after_manual_run(tmp_path):
    """手动任务结束后回调 on_done (调度器用它重新规划, 比如当天手动重提过就跳过当天槽位)。"""
    store = Store(tmp_path / "t.sqlite3", cred_key=KEY); store.init()
    runner = FakeRunner()
    done = []
    ex = Executor(runner, on_done=done.append)
    ex.submit(9, "reapply")
    deadline = time.time() + 5
    while not done and time.time() < deadline:
        time.sleep(0.01)
    assert done == [9]


def test_on_done_skipped_for_scheduler_runs(tmp_path):
    """定时任务由调度器自己规划, 不重复回调。"""
    store = Store(tmp_path / "t.sqlite3", cred_key=KEY); store.init()
    runner = FakeRunner()
    done = []
    ex = Executor(runner, on_done=done.append)
    ex.run(3, "reapply", "schedule")
    assert done == []
