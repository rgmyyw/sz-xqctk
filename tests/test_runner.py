"""任务流水线: 登录纪律 (口令错即停 / 封禁冷却 / 会话失效重登一次)、同步、取消重提、安全闸联动。"""
import base64
from datetime import datetime

import pytest

from app.scheduler import Scheduler
from app.store import Store
from app.tasks.gate import Action
from app.tasks.runner import Runner, TaskError
from app.xqctk.client import SessionExpired, SiteError, XqctkClient
from app.xqctk.parsers import LoginOutcome, LoginResult, ManageInfo, parse_manage

from tests.test_client import FakeResponse, FakeSession, _login_resp
from tests.test_parsers import FIX
from tests.test_store import KEY

BEFORE = parse_manage((FIX / "manage_before.html").read_text(encoding="utf-8"))
AFTER = parse_manage((FIX / "manage_after.html").read_text(encoding="utf-8"))
INTRO_HTML = (FIX / "reapply_intro.html").read_text(encoding="utf-8")
FORM_HTML = (FIX / "reapply_form.html").read_text(encoding="utf-8")


class FakeClient:
    def __init__(self, *, logins=None, manages=None, intro=INTRO_HTML, form=FORM_HTML, cancel=None, submit=None):
        self.logins = list(logins or [])
        self.manages = list(manages or [])
        self.intro, self.form = intro, form
        self.cancel_result, self.submit_result = cancel, submit
        self.calls = []
        self.submitted = None
        self.last = AFTER

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def _pop(self, seq, default):
        v = seq.pop(0) if seq else default
        if isinstance(v, Exception):
            raise v
        return v

    def login_with_captcha(self, phone, password, solver, **kw):
        self.calls.append("login")
        return self._pop(self.logins, LoginResult(LoginOutcome.SUCCESS))

    def manage(self):
        self.calls.append("manage")
        if self.manages:
            v = self.manages.pop(0)
            if isinstance(v, Exception):
                raise v
            self.last = v
        return self.last

    def cancel(self):
        self.calls.append("cancel")
        return self._pop([self.cancel_result] if self.cancel_result else [], "取消申请成功")

    def get_intro(self):
        self.calls.append("intro")
        return self.intro

    def get_reapply_form(self, path):
        self.calls.append("form:" + path)
        return self.form

    def submit_reapply(self, path, fields):
        self.calls.append("submit")
        self.submitted = fields
        return self._pop([self.submit_result] if self.submit_result else [], "申请成功")


class FakeSolver:
    def solve(self, fetch, max_cycles=15, pause=0.0):
        return "ab12"


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def notify(self, level, title, content):
        self.sent.append((level, title, content))


@pytest.fixture()
def env(tmp_path):
    store = Store(tmp_path / "t.sqlite3", cred_key=KEY)
    store.init()
    acct = store.create_account(label="测试", phone="13800000000", password="pw")
    client = FakeClient()
    notifier = FakeNotifier()
    runner = Runner(store, client_factory=lambda: client, solver=FakeSolver(), notifier=notifier)
    return store, acct, client, notifier, runner


def test_sync_success_records_snapshot_and_state(env):
    store, acct, client, notifier, runner = env
    client.manages = [BEFORE]
    run = runner.run(acct.id, "sync")
    assert run.status == "success" and "指标失效" in run.summary
    st = store.get_state(acct.id)
    assert st.state == "ok" and st.state_text == "已同步: 申请状态「指标失效」" and st.last_sync_at and st.last_run_at
    snaps = store.list_snapshots(acct.id)
    assert len(snaps) == 1 and snaps[0].data["code"] == "1000000000001"
    assert client.calls == ["login", "manage"]
    steps = store.get_run_steps(run.id)
    assert [s.name for s in steps] == ["登录", "读取管理页"]


def test_sync_records_status_change_and_person_type(env):
    store, acct, client, notifier, runner = env
    client.manages = [BEFORE]
    runner.run(acct.id, "sync")
    client.manages = [AFTER]
    run = runner.run(acct.id, "sync")
    assert run.status == "success"
    ch = store.list_status_changes(acct.id)
    assert [(c.old, c.new, c.code) for c in ch][0] == ("指标失效", AFTER.status, "7430107692072")
    assert store.get_account(acct.id).person_type == "ZZZ"  # 自动识别身份类型
    assert len(store.list_snapshots(acct.id)) == 2
    assert notifier.sent == [("info", "申请状态变更", f"[测试] 指标失效 → {AFTER.status}")]  # 首次观察不打扰, 真变化才通知


def _seen(status, indicators=()):
    return ManageInfo(code="1000000000001", status=status, title=BEFORE.title, indicators=list(indicators), can_cancel=True)


LIVE_INDICATOR = {"code": "1000000000002", "date": "2027-01-28", "status": "待使用", "action": ""}


def test_status_change_to_won_is_announced(env):
    """申请状态变成中签: 明确报「恭喜中签」, 并带上官网细则第七十五条的后果 (指标 6 个月内要用掉)。"""
    store, acct, client, notifier, runner = env
    client.manages = [_seen("审核通过")]
    runner.run(acct.id, "sync")
    client.manages = [_seen("已中签")]
    runner.run(acct.id, "sync")
    assert notifier.sent == [("success", "恭喜中签", "[测试] 申请状态由「审核通过」变为「已中签」。" + "指标有效期 6 个月, 逾期未用视为放弃; 普通小汽车指标逾期未用的, 2 年内不得参加摇号。请尽快登录官网办理。")]


def test_status_change_to_not_won_is_announced(env):
    store, acct, client, notifier, runner = env
    client.manages = [_seen("审核通过")]
    runner.run(acct.id, "sync")
    client.manages = [_seen("未中签")]
    runner.run(acct.id, "sync")
    assert notifier.sent == [("info", "本期未中签", "[测试] 申请状态由「审核通过」变为「未中签」。")]


def test_new_live_indicator_is_announced_as_won(env):
    """中签后名下会多出一条未失效的指标: 申请状态文字没变也要报「恭喜中签」。"""
    store, acct, client, notifier, runner = env
    client.manages = [_seen("审核通过")]
    runner.run(acct.id, "sync")
    client.manages = [_seen("审核通过", [LIVE_INDICATOR])]
    runner.run(acct.id, "sync")
    assert notifier.sent == [("success", "恭喜中签", "[测试] 名下出现新的有效指标 (状态: 待使用)。" + "指标有效期 6 个月, 逾期未用视为放弃; 普通小汽车指标逾期未用的, 2 年内不得参加摇号。请尽快登录官网办理。")]


def test_status_change_with_longstanding_indicator_is_not_won(env):
    """指标早就有了, 只是申请状态变了: 按普通状态变化报, 不能把旧指标当成这次中签。"""
    store, acct, client, notifier, runner = env
    client.manages = [_seen("审核通过", [LIVE_INDICATOR]), _seen("已配置", [LIVE_INDICATOR])]
    runner.run(acct.id, "sync")
    runner.run(acct.id, "sync")
    assert notifier.sent == [("info", "申请状态变更", "[测试] 审核通过 → 已配置")]


def test_indicator_present_on_first_sync_is_not_announced(env):
    """刚添加的账号名下本来就有指标: 不算这次中签, 首次观察照旧不打扰。"""
    store, acct, client, notifier, runner = env
    client.manages = [_seen("审核通过", [LIVE_INDICATOR])]
    runner.run(acct.id, "sync")
    client.manages = [_seen("审核通过", [LIVE_INDICATOR])]
    runner.run(acct.id, "sync")
    assert notifier.sent == []


def test_lapsed_status_that_mentions_zhongqian_is_not_won(env):
    """「中签指标已过期」这类已失效的状态不是中签, 仍按普通的状态变化报。"""
    store, acct, client, notifier, runner = env
    client.manages = [_seen("已中签")]
    runner.run(acct.id, "sync")
    client.manages = [_seen("中签指标已过期")]
    runner.run(acct.id, "sync")
    assert notifier.sent == [("info", "申请状态变更", "[测试] 已中签 → 中签指标已过期")]


def test_bad_password_stops_without_retry(env):
    store, acct, client, notifier, runner = env
    client.logins = [LoginResult(LoginOutcome.BAD_CREDENTIALS, "用户名与密码不匹配")]
    run = runner.run(acct.id, "sync")
    assert run.status == "error" and "密码" in run.error
    assert client.calls == ["login"]
    assert store.get_state(acct.id).state == "auth_error"  # 密码错误: 调度器据此暂停该账号的自动任务


def test_manual_success_lifts_password_error_suspension(env):
    """密码错误后不用改密码也能恢复: 手动同步成功时状态必须离开 auth_error, 调度器随即恢复定时。"""
    store, acct, client, notifier, runner = env
    sched = Scheduler(store, runner)
    client.logins = [LoginResult(LoginOutcome.BAD_CREDENTIALS, "用户名与密码不匹配")]
    runner.run(acct.id, "reapply", "schedule")
    assert store.get_state(acct.id).state == "auth_error" and sched.plan_account(acct.id) is None
    client.manages = [BEFORE]
    run = runner.run(acct.id, "sync", "manual")
    assert run.status == "success" and store.get_state(acct.id).state == "ok"
    assert sched.plan_account(acct.id)  # 恢复后重新排出下次执行时间


def test_rate_limit_sets_cooldown(env):
    store, acct, client, notifier, runner = env
    client.logins = [LoginResult(LoginOutcome.RATE_LIMITED, "登录失败次数超过10次，5分钟内禁止登录")]
    run = runner.run(acct.id, "sync")
    assert run.status == "error" and "禁止登录" in run.error
    assert store.get_setting("login_cooldown_until")
    # 冷却期内再次运行: 不发登录请求
    client.logins = [LoginResult(LoginOutcome.SUCCESS)]
    run2 = runner.run(acct.id, "sync")
    assert run2.status == "error" and "冷却" in run2.error
    assert client.calls == ["login"]
    assert any(n[0] == "warn" for n in notifier.sent)


def test_unknown_login_outcome_is_error(env):
    store, acct, client, notifier, runner = env
    client.logins = [LoginResult(LoginOutcome.UNKNOWN, "HTTP 200, 未跳转到管理页")]
    run = runner.run(acct.id, "sync")
    assert run.status == "error" and "未跳转" in run.error


def test_session_expired_relogins_once(env):
    store, acct, client, notifier, runner = env
    client.manages = [SessionExpired("302"), AFTER]
    run = runner.run(acct.id, "sync")
    assert run.status == "success"
    assert client.calls == ["login", "manage", "login", "manage"]


def test_sync_unexpected_exception_is_recorded(env):
    store, acct, client, notifier, runner = env
    client.manages = [RuntimeError("boom")]
    run = runner.run(acct.id, "sync")
    assert run.status == "error" and "RuntimeError" in run.error and "boom" in run.error
    assert store.get_state(acct.id).state == "error"


def test_concurrent_run_rejected(env):
    store, acct, client, notifier, runner = env
    store.create_run(acct.id, "测试", task="sync", trigger="manual")
    with pytest.raises(RuntimeError):
        runner.run(acct.id, "sync")


# ---------- 取消重提 ----------


def test_reapply_skips_when_application_live(env):
    store, acct, client, notifier, runner = env
    client.manages = [AFTER]
    run = runner.run(acct.id, "reapply")
    assert run.status == "skipped" and "不操作" in run.summary
    assert client.calls == ["login", "manage"]
    assert store.get_state(acct.id).state == "skipped"


def test_reapply_blocked_sends_warning(env):
    store, acct, client, notifier, runner = env
    client.manages = [ManageInfo(code="1", status="系统维护中", can_cancel=True)]
    run = runner.run(acct.id, "reapply")
    assert run.status == "blocked" and "无法识别" in run.summary
    assert "cancel" not in client.calls
    assert notifier.sent and notifier.sent[0][0] == "warn"


def test_reapply_full_flow(env):
    store, acct, client, notifier, runner = env
    client.manages = [BEFORE, AFTER]
    run = runner.run(acct.id, "reapply")
    assert run.status == "success" and "7430107692072" in run.summary
    assert client.calls == ["login", "manage", "cancel", "intro", "form:/apply/app/login/person/zzz/reapply", "submit", "manage"]
    d = dict(client.submitted)
    assert d["regType"] == "PTC" and d["personType"] == "ZZZ" and d["address"] == "北京市朝阳区测试路1号2单元303"
    assert len(d["sequenceCode"]) == 4 and d["sequenceCode"].isdigit()
    steps = store.get_run_steps(run.id)
    assert [s.name for s in steps] == ["登录", "读取管理页", "安全闸", "取消当前申请", "读取重提表单", "提交重新申请", "核对结果"]
    assert AFTER.status in store.get_state(acct.id).state_text
    assert notifier.sent[-1][0] == "success"
    assert store.list_snapshots(acct.id)[0].data["code"] == "7430107692072"


def test_reapply_uses_account_overrides(env):
    store, acct, client, notifier, runner = env
    store.update_account(acct.id, reg_type="CDD", address_override="上海市浦东新区示例街8号", post_code_override="200001", person_type="ZZZ")
    client.manages = [BEFORE, AFTER]
    runner.run(acct.id, "reapply")
    d = dict(client.submitted)
    assert d["regType"] == "CDD" and d["address"] == "上海市浦东新区示例街8号" and d["postCode"] == "200001"


def test_reapply_without_cancel_button_skips_cancel(env):
    store, acct, client, notifier, runner = env
    lapsed = ManageInfo(code=None, status="已取消", title=BEFORE.title, can_cancel=False)
    client.manages = [lapsed, AFTER]
    run = runner.run(acct.id, "reapply")
    assert run.status == "success" and "cancel" not in client.calls and "submit" in client.calls


def test_reapply_failure_after_cancel_is_loud(env):
    store, acct, client, notifier, runner = env
    client.manages = [BEFORE]
    client.submit_result = SiteError("申请失败:重复申请")
    run = runner.run(acct.id, "reapply")
    assert run.status == "error" and "已取消原申请" in run.error and "重复申请" in run.error
    assert "cancel" in client.calls
    assert notifier.sent[-1][0] == "error" and "手动" in notifier.sent[-1][2]
    assert store.get_state(acct.id).state == "error"


def test_reapply_unknown_person_type_fails_before_cancel(env):
    store, acct, client, notifier, runner = env
    client.manages = [ManageInfo(code="1", status="指标失效", title=None, can_cancel=True)]
    run = runner.run(acct.id, "reapply")
    assert run.status == "error" and "cancel" not in client.calls
    assert "身份类型" in run.error


def test_reapply_falls_back_to_default_path_when_intro_unparsable(env):
    store, acct, client, notifier, runner = env
    client.intro = "<html></html>"  # 说明页结构变了: 退回内置入口表
    client.manages = [BEFORE, AFTER]
    run = runner.run(acct.id, "reapply")
    assert run.status == "success"
    assert "form:/apply/app/login/person/zzz/reapply" in client.calls


def test_reapply_uses_configured_person_type_path(env):
    store, acct, client, notifier, runner = env
    store.update_account(acct.id, person_type="BSHJ")
    client.manages = [BEFORE, AFTER]
    runner.run(acct.id, "reapply")
    assert "form:/apply/app/login/person/bshj/reapply" in client.calls


def test_reapply_after_verify_mismatch_still_reports(env):
    # 提交成功但复核页仍显示旧状态: 记为 error 并告警, 不谎报成功
    store, acct, client, notifier, runner = env
    client.manages = [BEFORE, BEFORE]
    run = runner.run(acct.id, "reapply")
    assert run.status == "error" and "复核" in run.error
    assert notifier.sent[-1][0] == "error"


def test_unknown_task_rejected(env):
    store, acct, client, notifier, runner = env
    with pytest.raises(ValueError):
        runner.run(acct.id, "hack")


# ---------- 与真实客户端的接缝 ----------
# 上面的用例都跑手写替身 FakeClient, 只验证流水线自己的逻辑; 替身比真类多出的协议、对不上的方法签名,
# 只有把真实 XqctkClient 接上来跑才测得出来 (假会话按脚本应答, 不联网)。


def _runner_with_real_client(store, script, clock=None):
    session = FakeSession(script)
    runner = Runner(
        store,
        client_factory=lambda: XqctkClient(session=session, captcha_getter=lambda: b"img"),
        solver=FakeSolver(), notifier=FakeNotifier(), pause=0, clock=clock,
    )
    return session, runner


def _page(name):
    return FakeResponse(200, text=(FIX / name).read_text(encoding="utf-8"))


def _ok(text):
    return FakeResponse(200, {"taiji_note": base64.b64encode(text.encode()).decode()})


def test_sync_runs_with_the_real_client(env):
    """曾因 XqctkClient 不支持 with 协议, 真机一进任务就报 TypeError; 替身自带该协议, 所以这里之前测不出来。"""
    store, acct, *_ = env
    s, runner = _runner_with_real_client(store, {
        ("POST", "/apply/app/increment/person/login"): [_login_resp()],
        ("GET", "/apply/app/login/person/manage"): [_page("manage_before.html")],
    })
    run = runner.run(acct.id, "sync")
    assert run.status == "success", run.error
    assert "指标失效" in run.summary and s.closed


def test_reapply_runs_with_the_real_client(env):
    """用真实 XqctkClient 走完取消重提全链路: 登录 → 管理页 → 取消 → 说明页 → 表单 → 提交 → 复核。"""
    store, acct, *_ = env
    form = "/apply/app/login/person/zzz/reapply"
    s, runner = _runner_with_real_client(store, {
        ("POST", "/apply/app/increment/person/login"): [_login_resp()],
        ("GET", "/apply/app/login/person/manage"): [_page("manage_before.html"), _page("manage_after.html")],
        ("POST", "/apply/app/login/person/cancel"): [_ok("取消申请成功")],
        ("GET", "/apply/app/login/person/reapply"): [_page("reapply_intro.html")],
        ("GET", form): [_page("reapply_form.html")],
        ("POST", form): [_ok("申请成功")],
    })
    run = runner.run(acct.id, "reapply")
    assert run.status == "success", run.error
    assert "重新申请成功" in run.summary and s.closed
    assert [p for _, p, _ in s.calls] == [
        "/apply/app/increment/person/login", "/apply/app/login/person/manage", "/apply/app/login/person/cancel",
        "/apply/app/login/person/reapply", form, form, "/apply/app/login/person/manage",
    ]


def test_scheduler_does_not_rehammer_a_failing_auto_sync(env):
    """部署实例上的事故: 任务失败后 last_sync_at 不写回, 调度器每个轮询 (30 秒) 都重新选中同一个账号。
    这里让验证码一直认不对 (每轮最多提交 3 次), 真实 Runner 接真实调度器: 同一个时点只登录一轮, 第二天的时点才再来。"""
    store, acct, *_ = env
    now = {"v": "2026-12-19T23:00:00+08:00"}
    s, runner = _runner_with_real_client(store, {
        ("POST", "/apply/app/increment/person/login"): [_login_resp("验证码不正确")] * 6,
    }, clock=lambda: now["v"])
    sched = Scheduler(store, runner, clock=lambda: datetime.fromisoformat(now["v"]))

    assert sched.tick() == [acct.id] and len(s.calls) == 3
    now["v"] = "2026-12-19T23:00:30+08:00"  # 下一个轮询
    assert sched.tick() == [] and len(s.calls) == 3
    now["v"] = "2026-12-19T23:59:00+08:00"  # 当天晚些时候 (比如容器重启过) 也不
    assert sched.tick() == [] and len(s.calls) == 3
    now["v"] = "2026-12-20T09:00:00+08:00"  # 第二天的时点
    assert sched.tick() == [acct.id] and len(s.calls) == 6
