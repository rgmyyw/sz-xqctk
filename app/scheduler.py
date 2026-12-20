"""调度器: 单线程轮询 (默认 30 秒), 串行执行到期任务, 避免并发访问站点。

两类触发:
- 每月重提槽位: 每个账号各自的 day/hour/minute (默认每月 2 日 09:30, 当月 8 日前提交才参加当月摇号);
  槽位任务失败后 1 小时重试, 当天最多 3 次, 然后等下个月。
- 同步: 每日同步 (全局时间, 默认 09:00, 可关), 每个账号每天最多一次, 用于刷新状态与「中签」提醒;
  摇号日 (26-28 日) 19:30 另加查一次, 因为官网摇号当日下午 6 点后才出结果, 只靠次日早上才太晚;
  自动同步失败不重试 (每账号每个时点最多一次), 要再试只能手动点。

纪律:
- 密码错误 (账号状态 auth_error) 即停: 不重试、不跑每日同步, 直到用户更新密码或手动运行;
- 只有「定时重提」失败才会重试。同步失败、手动重提失败都不算, 不会变成一次计划外的取消重提。
"""
from __future__ import annotations

import calendar
import logging
import threading
from datetime import datetime, timedelta
from typing import Callable

from .store import Store

log = logging.getLogger("xqctk.scheduler")
RETRY_MINUTES = 60
MAX_RETRIES_PER_DAY = 3
DAILY_SYNC_DEFAULT = {"enabled": True, "time": "09:00"}
AUTH_ERROR = "auth_error"
RESULT_DAYS = (26, 27, 28)  # 官网: 26 日现场摇号, 非工作日顺延; 连查三晚, 覆盖顺延过周末
RESULT_PUBLISHED = (18, 0)  # 官网: 摇号当日下午 6 点后可登录查询摇号结果
RESULT_CHECK = (19, 30)


def next_occurrence(day: int, hour: int, minute: int, after: datetime) -> datetime:
    """after 之后 (不含) 最近一次 day hour:minute; 跨月自动推进。"""
    y, m = after.year, after.month
    for _ in range(2):
        d = min(day, calendar.monthrange(y, m)[1])
        cand = after.replace(year=y, month=m, day=d, hour=hour, minute=minute, second=0, microsecond=0)
        if cand > after:
            return cand
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    raise AssertionError("unreachable")


def _month_later(dt: datetime) -> datetime:
    y, m = (dt.year + 1, 1) if dt.month == 12 else (dt.year, dt.month + 1)
    return dt.replace(year=y, month=m, day=min(dt.day, calendar.monthrange(y, m)[1]))


class Scheduler:
    def __init__(self, store: Store, runner, *, interval: float = 30, clock: Callable[[], datetime] | None = None) -> None:
        self.store = store
        self.runner = runner
        self.interval = interval
        self.clock = clock or (lambda: datetime.now().astimezone())
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    # ---------- 规划 ----------

    def plan_account(self, account_id: int) -> str | None:
        """算出下次自动执行时间并写回账号; 返回 ISO 时间, 密码错误暂停时返回 None。"""
        account = self.store.get_account(account_id)
        state = self.store.get_state(account_id) or {}
        now = self.clock()
        if state.get("state") == AUTH_ERROR:
            self.store.set_state(account_id, next_run_at=None)
            return None
        today = now.date().isoformat()
        if self._retry_waits(account_id, today):
            nxt = now + timedelta(minutes=RETRY_MINUTES)
        else:
            nxt = next_occurrence(account.schedule_day, account.schedule_hour, account.schedule_minute, now)
            # 当天已经重提过 (手动或定时), 不再重复跑当天槽位; 只跑过同步不算
            reran = self.store.query_one(
                "SELECT 1 AS x FROM runs WHERE account_id=? AND task='reapply' AND substr(started_at,1,10)=? LIMIT 1",
                (account_id, nxt.date().isoformat()),
            )
            if reran:
                nxt = _month_later(nxt)
        iso = nxt.isoformat()
        self.store.set_state(account_id, next_run_at=iso)
        return iso

    def _retry_waits(self, account_id: int, today: str) -> bool:
        """最近一次重提是「今天失败的定时重提」, 且今天还没失败满 3 次, 才排重试。"""
        last = self.store.query_one(
            "SELECT trigger, status, started_at FROM runs WHERE account_id=? AND task='reapply' ORDER BY id DESC LIMIT 1",
            (account_id,),
        )
        if not last or last["trigger"] != "schedule" or last["status"] != "error" or last["started_at"][:10] != today:
            return False
        failed_today = self.store.query_one(
            "SELECT COUNT(*) AS n FROM runs WHERE account_id=? AND task='reapply' AND trigger='schedule' "
            "AND status='error' AND substr(started_at,1,10)=?",
            (account_id, today),
        )["n"]
        return failed_today < MAX_RETRIES_PER_DAY

    def plan_all(self) -> None:
        for a in self.store.list_accounts():
            if a.enabled:
                self.plan_account(a.id)

    def due_syncs(self, now: datetime) -> list[tuple]:
        """到点的同步, 返回 (账号, 触发方式)。

        取今天最近一个已到点的时点; 每个时点有一条「有效线」: 线之后同步过的账号说明状态已经够新, 不再登录。
        每日同步的线是当天零点 (早上手动同步过就不再自动同步); 摇号日加查的线是 18 点 (之前同步时结果还没出)。
        线之后自动跑过同步的账号 (不论成败) 也不再登录: 自动同步失败不重试, 每账号每个时点最多一次。
        """
        cfg = {**DAILY_SYNC_DEFAULT, **(self.store.get_setting("daily_sync") or {})}
        if not cfg.get("enabled", True):
            return []
        try:
            hh, mm = (int(x) for x in str(cfg.get("time", "09:00")).split(":"))
        except ValueError:
            log.warning("每日同步时间格式错误: %r", cfg.get("time"))
            return []
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        slots = [(now.replace(hour=hh, minute=mm, second=0, microsecond=0), midnight, "daily")]
        if now.day in RESULT_DAYS:
            slots.append((now.replace(hour=RESULT_CHECK[0], minute=RESULT_CHECK[1], second=0, microsecond=0),
                          now.replace(hour=RESULT_PUBLISHED[0], minute=RESULT_PUBLISHED[1], second=0, microsecond=0), "result"))
        at, valid_since, trigger = max(slots)
        if at > now:
            return []
        line = valid_since.isoformat()
        # 只看 last_sync_at (成功才写回) 的话, 失败的同步每个轮询都会被重新选中, 变成每 30 秒敲一轮官网登录。
        # 只数自动触发的记录: 手动同步失败不占自动的次数, 手动同步成功过由 last_sync_at 体现。
        tried = {
            r["account_id"]: r["at"] for r in self.store.query(
                "SELECT account_id, MAX(started_at) AS at FROM runs "
                "WHERE task='sync' AND \"trigger\" IN ('daily', 'result') GROUP BY account_id"
            )
        }
        return [
            (a, trigger) for a in self.store.list_accounts()
            if a.enabled and a.state not in ("running", AUTH_ERROR)
            and (a.last_sync_at or "") < line and (tried.get(a.id) or "") < line
        ]

    # ---------- 执行 ----------

    def tick(self) -> list[int]:
        now = self.clock()
        ran: list[int] = []
        for acc in self.store.list_due_accounts(now.isoformat()):
            self.store.set_state(acc.id, next_run_at=None)  # 先摘掉, 防止执行期间重复被选中
            if self._safe_run(acc.id, "reapply", "schedule"):
                ran.append(acc.id)
            self.plan_account(acc.id)
        for acc, trigger in self.due_syncs(now):
            if acc.id in ran:
                continue
            if self._safe_run(acc.id, "sync", trigger):
                ran.append(acc.id)
            self.plan_account(acc.id)  # 同步也可能撞上密码错误, 结束后统一重新规划
        return ran

    def _safe_run(self, account_id: int, task: str, trigger: str) -> bool:
        try:
            self.runner.run(account_id, task, trigger)
            return True
        except Exception as e:  # 单账号失败不影响其它账号
            log.error("任务 %s/%s 执行异常: %s: %s", account_id, task, e.__class__.__name__, e)
            return False

    # ---------- 后台线程 ----------

    def _loop(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:
                log.exception("调度轮询异常")
            if self._stop.wait(self.interval):
                return

    def start(self) -> None:
        if self.is_alive():
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="xqctk-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._thread:
            self._stop.set()
            self._thread.join(timeout=10)

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())
