"""任务流水线。每个任务 = 一条 runs 记录 + 若干 run_steps, 结束后回写账号状态。

纪律:
- 口令错误立即停 (不重试, 不再消耗失败次数); 站点封禁后进入全局冷却;
- 会话失效只允许重登一次;
- 取消申请之后出的任何错都要大声报出来 (此时账号可能已没有在途申请)。
"""
from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Callable

from ..store import Store
from ..xqctk.client import SessionExpired, XqctkClient, random_sequence_code
from ..xqctk.parsers import (
    DEFAULT_TYPE_PATHS,
    LoginOutcome,
    ManageInfo,
    build_reapply_fields,
    parse_intro,
    parse_prefill,
    person_type_from_title,
)
from .gate import DEAD_INDICATOR, LAPSED, Action, decide
from .registry import get_task

COOLDOWN_MINUTES = 6  # 站点提示 5 分钟, 多留 1 分钟余量
STATE_BY_STATUS = {"success": "ok", "skipped": "skipped", "blocked": "blocked", "error": "error"}
# 官网《实施细则》第七十五条: 指标有效期 6 个月; 摇号获得的普通小汽车指标逾期未用的, 2 年内不得参加摇号
WON_TAIL = "指标有效期 6 个月, 逾期未用视为放弃; 普通小汽车指标逾期未用的, 2 年内不得参加摇号。请尽快登录官网办理。"


def _live_indicators(rows) -> list[dict]:
    return [i for i in (rows or []) if not DEAD_INDICATOR.search(i.get("status", ""))]


def _status_notice(label: str, old: str, new: str, live_indicators: list[dict]) -> tuple[str, str, str]:
    """申请状态变化的通知: 摇号结果说成「中签 / 未中签」, 其余如实报 A → B。
    官网摇号结果页的实际文案没有抓到过, 这里按字面匹配; 对不上时用户看到的就是官网原文。"""
    if live_indicators:
        state = "、".join(i.get("status", "") or "未知" for i in live_indicators)
        return ("success", "恭喜中签", f"[{label}] 名下出现新的有效指标 (状态: {state})。{WON_TAIL}")
    if "未中签" in new:
        return ("info", "本期未中签", f"[{label}] 申请状态由「{old}」变为「{new}」。")
    if "中签" in new and not LAPSED.search(new):
        return ("success", "恭喜中签", f"[{label}] 申请状态由「{old}」变为「{new}」。{WON_TAIL}")
    return ("info", "申请状态变更", f"[{label}] {old} → {new}")


class TaskError(Exception):
    def __init__(self, message: str, *, level: str = "error", notify_level: str | None = "error") -> None:
        super().__init__(message)
        self.level = level  # 写入 runs.status
        self.notify_level = notify_level  # 失败通知级别, None 表示不通知


class CancelledError(TaskError):
    """已成功取消原申请, 但后续重提失败。"""


class CredentialsError(TaskError):
    """官网账号或密码错误: 账号进入 auth_error, 自动任务暂停, 直到用户更新密码或手动运行。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)


AUTH_ERROR_STATE = "auth_error"


class NoopNotifier:
    def notify(self, level: str, title: str, content: str) -> None:
        return None


class Runner:
    def __init__(
        self,
        store: Store,
        *,
        client_factory: Callable[[], XqctkClient] = XqctkClient,
        solver=None,
        notifier=None,
        pause: float = 0.4,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self.store = store
        self.client_factory = client_factory
        self.solver = solver
        self.notifier = notifier or NoopNotifier()
        self.pause = pause
        self.clock = clock or (lambda: datetime.now().astimezone().replace(microsecond=0).isoformat())

    # ---------- 入口 ----------

    def run(self, account_id: int, task: str, trigger: str = "manual"):
        get_task(task)
        account = self.store.get_account(account_id)
        if not account:
            raise KeyError(account_id)
        if self.store.active_run(account_id):
            raise RuntimeError("该账号已有任务在运行")
        # started_at 也取执行器的时钟: 调度器拿它和自己的时钟比「这个时点是否已自动跑过」, 两边必须是同一个时钟
        run_id = self.store.create_run(account_id, account.label, task=task, trigger=trigger, now=self.clock())
        self.store.set_state(account_id, state="running", state_text="任务执行中")
        status, summary, error, fail_state = "error", "", "", None
        try:
            with self.client_factory() as client:
                self._login(client, account, run_id)
                status, message = self._sync(client, account, run_id) if task == "sync" else self._reapply(client, account, run_id)
                if status == "error":
                    error = message
                else:
                    summary = message
        except TaskError as e:
            status, error = e.level, str(e)
            if isinstance(e, CredentialsError):
                fail_state = AUTH_ERROR_STATE
            if e.notify_level:
                self.notifier.notify(e.notify_level, f"任务失败: {get_task(task).name}", f"[{account.label}] {error}")
        except Exception as e:  # 任何意外都要落到运行记录里, 不能静默
            error = f"{e.__class__.__name__}: {e}"
            self._step(run_id, "异常", "error", error)
            self.notifier.notify("error", f"任务失败: {get_task(task).name}", f"[{account.label}] {error}")
        finally:
            self.store.finish_run(run_id, status, finished_at=self.clock(), summary=summary, error=error)
            self.store.set_state(
                account_id, state=fail_state or STATE_BY_STATUS[status], state_text=summary or error, last_run_at=self.clock()
            )
        return self.store.get_run(run_id)

    # ---------- 公共步骤 ----------

    def _step(self, run_id: int, name: str, status: str, detail: str = "") -> None:
        self.store.add_step(run_id, name, status, detail, at=self.clock())

    def _login(self, client, account, run_id: int) -> None:
        now = self.clock()
        cool = self.store.get_setting("login_cooldown_until")
        if cool and cool > now:
            raise TaskError(f"站点登录冷却中 (至 {cool[11:16]}), 冷却结束后才能登录", notify_level=None)
        attempts: list[str] = []

        def on_event(msg: str) -> None:
            attempts.append(msg)

        res = client.login_with_captcha(
            account.phone, self.store.get_password(account.id), self.solver, pause=self.pause, on_event=on_event
        )
        if res.outcome is LoginOutcome.SUCCESS:
            retried = len(attempts) - 1
            self._step(run_id, "登录", "ok", "验证码识别并登录成功" + (f" (换码 {retried} 次)" if retried > 0 else ""))
            return
        if res.outcome is LoginOutcome.BAD_CREDENTIALS:
            self._step(run_id, "登录", "error", res.message)
            raise CredentialsError("账号或密码错误, 已暂停该账号的自动任务; 请在面板「设置」里更新密码, 或改好后手动运行一次")
        if res.outcome is LoginOutcome.RATE_LIMITED:
            until = (datetime.fromisoformat(now) + timedelta(minutes=COOLDOWN_MINUTES)).isoformat()
            self.store.set_setting("login_cooldown_until", until)
            self._step(run_id, "登录", "error", res.message)
            raise TaskError(f"站点限制登录: {res.message}; 已进入冷却", notify_level="warn")
        self._step(run_id, "登录", "error", res.message)
        raise TaskError(f"登录失败: {res.message}")

    def _manage(self, client, account, run_id: int) -> ManageInfo:
        try:
            return client.manage()
        except SessionExpired as e:
            self._step(run_id, "会话失效", "warn", f"{e}, 重新登录")
            self._login(client, account, run_id)
            return client.manage()

    def _absorb(self, account, run_id: int, info: ManageInfo) -> None:
        """快照 + 状态变迁 + 自动识别身份类型 + 刷新账号状态。"""
        now = self.clock()
        st = self.store.get_state(account.id)
        prev_info: dict = json.loads(st.latest_json) if st and st.latest_json else {}
        prev = prev_info.get("status") or ""
        self.store.record_snapshot(account.id, run_id, asdict(info), now)
        # 首次观察 (之前没读到过管理页) 只记录不通知, 避免刚添加账号就被打扰
        live = _live_indicators(info.indicators)
        gained = bool(prev_info) and not _live_indicators(prev_info.get("indicators")) and bool(live)
        changed = bool(prev) and self.store.record_status_change(account.id, prev, info.status, code=info.code or "", at=now)
        if changed or gained:
            self.notifier.notify(*_status_notice(account.label, prev, info.status or "", live if gained else []))
        if not account.person_type and info.title:
            ptype = person_type_from_title("", info.title)
            if ptype:
                self.store.update_account(account.id, person_type=ptype, now=now)
        self.store.set_state(account.id, latest_json=json.dumps(asdict(info), ensure_ascii=False), last_sync_at=now)

    # ---------- 同步 ----------

    def _sync(self, client, account, run_id: int) -> tuple[str, str]:
        info = self._manage(client, account, run_id)
        self._absorb(account, run_id, info)
        self._step(run_id, "读取管理页", "ok", f"申请编码 {info.code or '-'}; 申请状态 {info.status}")
        return "success", f"已同步: 申请状态「{info.status}」"

    # ---------- 取消重提 ----------

    def _reapply(self, client, account, run_id: int) -> tuple[str, str]:
        info = self._manage(client, account, run_id)
        self._absorb(account, run_id, info)
        self._step(run_id, "读取管理页", "ok", f"申请编码 {info.code or '-'}; 申请状态 {info.status}")
        d = decide(info)
        self._step(run_id, "安全闸", "ok" if d.action is not Action.BLOCK else "error", d.reason)
        if d.action is Action.SKIP:
            return "skipped", d.reason
        if d.action is Action.BLOCK:
            self.notifier.notify("warn", "已拦截取消重提", f"[{account.label}] {d.reason}")
            return "blocked", d.reason

        # 身份类型必须在取消之前确定, 否则取消后可能找不到重提入口
        ptype = account.person_type or person_type_from_title("", info.title)
        if not ptype:
            raise TaskError("无法识别身份类型 (管理页无身份标题, 且未手动指定), 未执行取消")

        if d.cancel:
            self._step(run_id, "取消当前申请", "ok", client.cancel())
        else:
            self._step(run_id, "取消当前申请", "skip", "当前无需取消")
        prefix = "已取消原申请, 但重新提交失败" if d.cancel else "重新提交失败"
        try:
            intro = client.get_intro()
            path = parse_intro(intro).get(ptype) or DEFAULT_TYPE_PATHS.get(ptype)
            if not path or not path.endswith("reapply"):
                raise TaskError(f"身份类型 {ptype} 暂不支持在线重新申请")
            pf = parse_prefill(client.get_reapply_form(path))
            self._step(run_id, "读取重提表单", "ok", f"姓名 {pf.name[:1]}**; 身份类型 {ptype}; 准驾车型 {','.join(pf.carType) or '-'}")
            overrides = {k: v for k, v in (("address", account.address_override), ("postCode", account.post_code_override)) if v}
            fields = build_reapply_fields(pf, reg_type=account.reg_type, sequence_code=random_sequence_code(), overrides=overrides)
            note = client.submit_reapply(path, fields)
            self._step(run_id, "提交重新申请", "ok", note)
        except Exception as e:
            reason = str(e) if isinstance(e, TaskError) else f"{e.__class__.__name__}: {e}"
            raise CancelledError(f"{prefix}: {reason}。请尽快登录官网手动重新申请!" if d.cancel else f"{prefix}: {reason}") from e

        new = self._manage(client, account, run_id)
        if new.code == info.code and new.status == info.status:
            msg = f"重提接口返回「{note}」, 但复核页面仍显示「{new.status}」, 请登录官网人工确认"
            self._step(run_id, "核对结果", "error", msg)
            self.notifier.notify("error", "重提结果存疑", f"[{account.label}] {msg}")
            return "error", msg
        self._absorb(account, run_id, new)
        self._step(run_id, "核对结果", "ok", f"新申请编码 {new.code or '-'}; 申请状态 {new.status}")
        summary = f"重新申请成功: 新编码 {new.code or '-'}, 状态「{new.status}」"
        self.notifier.notify("success", "重新申请成功", f"[{account.label}] {summary}")
        return "success", summary
