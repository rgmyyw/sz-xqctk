"""Web 面板: 首次设置/登录/登出、CSRF、账号增删改查、手动触发、设置保存、页面脱敏。"""
import json
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from app.notify import Notifier
from app.store import Store
from app.web.app import AppContext, create_app
from app.web.auth import Auth
from app.xqctk.crypto import derive_key
from tests.test_notify import EMAIL as EMAIL_CFG, FakeHttp, FakeSmtp
from tests.test_store import KEY

PW = "admin-pass-123"


class FakeExecutor:
    def __init__(self):
        self.calls = []
        self.current = None

    def submit(self, account_id, task):
        self.calls.append((account_id, task))

    def pending(self):
        return 0


class FakeScheduler:
    """调度替身: 真实 Scheduler.plan_account 会把计划时间写回 account_state, 这里照做, 页面才有「下次执行」可显示。"""

    def __init__(self, store):
        self.store = store

    def plan_account(self, account_id):
        self.store.set_state(account_id, next_run_at="2027-01-02T09:30:00+08:00")
        return "2027-01-02T09:30:00+08:00"

    def is_alive(self):
        return False


@pytest.fixture()
def env(tmp_path):
    store = Store(tmp_path / "t.sqlite3", cred_key=KEY)
    store.init()
    auth = Auth(store, derive_key("s" * 64, "session"))
    notifier = Notifier(FakeHttp(), smtp=FakeSmtp())
    ex = FakeExecutor()
    ctx = AppContext(store=store, auth=auth, executor=ex, notifier=notifier, scheduler=FakeScheduler(store))
    with TestClient(create_app(ctx)) as c:
        yield c, ctx


def _setup(c):
    r = c.post("/setup", data={"password": PW, "password2": PW}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    return c


def _login(c):
    r = c.post("/login", data={"password": PW}, follow_redirects=False)
    assert r.status_code == 303


def _csrf(c, path="/accounts/new") -> str:
    import re

    m = re.search(r'name="csrf" value="([^"]+)"', c.get(path).text)
    assert m, "页面缺少 csrf 字段"
    return m.group(1)


def _add(c, ctx, phone="13800000000", label="我的账号"):
    r = c.post("/accounts/new", data={"csrf": _csrf(c), "label": label, "phone": phone, "password": "SitePw!1",
                                       "reg_type": "PTC", "schedule_day": "2", "schedule_hour": "9", "schedule_minute": "30"},
                follow_redirects=False)
    assert r.status_code == 303, r.text
    return ctx.store.list_accounts()[-1].id


def test_healthz_no_auth(env):
    c, ctx = env
    assert c.get("/healthz").json()["ok"] is True


def test_first_visit_forces_setup_then_login(env):
    c, ctx = env
    assert c.get("/", follow_redirects=False).headers["location"] == "/setup"
    r = c.post("/setup", data={"password": "short", "password2": "short"})
    assert r.status_code == 400 and "至少 8 位" in r.text
    _setup(c)
    assert c.get("/", follow_redirects=False).status_code == 200  # 设置后自动登录
    c.post("/logout", data={"csrf": _csrf(c)})
    assert c.get("/", follow_redirects=False).headers["location"] == "/login"
    assert c.get("/setup", follow_redirects=False).headers["location"] == "/"  # 已有口令不能再设置


def test_wrong_password_rejected(env):
    c, ctx = env
    _setup(c)
    c.post("/logout", data={"csrf": _csrf(c)})
    r = c.post("/login", data={"password": "nope"})
    assert r.status_code == 401 and "口令错误" in r.text


def test_post_without_csrf_is_forbidden(env):
    c, ctx = env
    _setup(c)
    r = c.post("/accounts/new", data={"label": "x", "phone": "13800000000", "password": "p"}, follow_redirects=False)
    assert r.status_code == 403


def test_account_crud_and_masking(env):
    c, ctx = env
    _setup(c)
    aid = _add(c, ctx)
    detail = c.get(f"/accounts/{aid}")
    assert detail.status_code == 200
    assert "我的账号" in detail.text and "138****0000" in detail.text
    assert "SitePw!1" not in detail.text and "13800000000" not in detail.text
    assert "2027-01-02 09:30" in detail.text  # 下次运行时间
    assert "自动识别" in detail.text
    listing = c.get("/accounts")
    assert "我的账号" in listing.text and "未运行" in listing.text
    assert "账号已添加" in c.get(f"/accounts/{aid}?msg=added").text  # 操作反馈要真的显示出来
    assert "任务执行中" not in c.get(f"/accounts/{aid}").text
    # 修改: 换密码与申请类型
    r = c.post(f"/accounts/{aid}", data={"csrf": _csrf(c), "label": "改名", "phone": "13800000000", "password": "NewPw!2",
                                         "reg_type": "CDD", "schedule_day": "5", "schedule_hour": "18", "schedule_minute": "0",
                                         "enabled": "on", "address_override": "上海市浦东新区示例街8号"}, follow_redirects=False)
    assert r.status_code == 303 and "saved" in r.headers["location"]
    assert ctx.store.get_password(aid) == "NewPw!2"
    a = ctx.store.get_account(aid)
    assert a.label == "改名" and a.reg_type == "CDD" and (a.schedule_day, a.schedule_hour, a.schedule_minute) == (5, 18, 0)
    settings = c.get(f"/accounts/{aid}?tab=settings").text
    assert "上海市浦东新区示例街8号" in settings
    assert 'name="enabled"' in settings and f'action="/accounts/{aid}"' in settings  # 设置页内嵌编辑表单
    # 删除
    r = c.post(f"/accounts/{aid}/delete", data={"csrf": _csrf(c)}, follow_redirects=False)
    assert r.status_code == 303 and ctx.store.list_accounts() == []


def test_account_validation_errors(env):
    c, ctx = env
    _setup(c)
    r = c.post("/accounts/new", data={"csrf": _csrf(c), "label": "", "phone": "123", "password": "", "reg_type": "PTC",
                                       "schedule_day": "40", "schedule_hour": "9", "schedule_minute": "30"})
    assert r.status_code == 400
    for msg in ("请填写账号备注", "手机号应为 11 位", "请填写官网登录密码", "定时时间不合法"):
        assert msg in r.text


def test_duplicate_phone_shows_error(env):
    c, ctx = env
    _setup(c)
    _add(c, ctx)
    r = c.post("/accounts/new", data={"csrf": _csrf(c), "label": "二号", "phone": "13800000000", "password": "x",
                                       "reg_type": "PTC", "schedule_day": "2", "schedule_hour": "9", "schedule_minute": "30"})
    assert r.status_code == 400 and "账号保存失败" in r.text


def test_manual_run_submits_to_executor(env):
    c, ctx = env
    _setup(c)
    aid = _add(c, ctx)
    r = c.post(f"/accounts/{aid}/run", data={"csrf": _csrf(c, f"/accounts/{aid}"), "task": "reapply"}, follow_redirects=False)
    assert r.status_code == 303 and "started" in r.headers["location"]
    assert ctx.executor.calls == [(aid, "reapply")]
    # 已在运行则拒绝
    ctx.store.create_run(aid, "我的账号", task="sync", trigger="manual")
    r = c.post(f"/accounts/{aid}/run", data={"csrf": _csrf(c, f"/accounts/{aid}"), "task": "sync"}, follow_redirects=False)
    assert "busy" in r.headers["location"] and len(ctx.executor.calls) == 1


def test_pages_render_with_data(env):
    c, ctx = env
    _setup(c)
    assert "还没有账号" in c.get("/").text
    aid = _add(c, ctx)
    run = ctx.store.create_run(aid, "我的账号", task="reapply", trigger="manual")
    ctx.store.add_step(run, "登录", "ok", "验证码识别并登录成功")
    ctx.store.finish_run(run, "success", summary="重新申请成功: 新编码 1000000000001")
    ctx.store.set_state(aid, state="ok", state_text="已同步: 申请状态「指标失效」", latest_json='{"code":"1000000000001","status":"指标失效","title":"非本市户籍人员或持有深圳市有效居住证","fields":{"申请人姓名":"*丰","手机号码":"138****8000"},"indicators":[],"can_cancel":true}')
    ctx.store.record_status_change(aid, "指标失效", "审核通过", code="1000000000001")
    home = c.get("/").text
    assert "我的账号" in home and "取消并重新申请" in home and "同步申请状态" in home
    assert "指标失效" in home and "审核通过" in home
    for tab in ("profile", "runs", "changes", "settings"):
        t = c.get(f"/accounts/{aid}?tab={tab}").text
        assert t.count("138****8000") >= 1 or tab != "profile"
        assert "*丰" in t or tab != "profile"
    assert "1000000000001" in c.get(f"/accounts/{aid}?tab=changes").text
    assert "重新申请成功" in c.get("/runs").text
    daily = ctx.store.create_run(aid, "我的账号", task="sync", trigger="daily")
    ctx.store.finish_run(daily, "success", summary="已同步: 申请状态「指标失效」")
    assert "每日同步" in c.get("/runs").text  # 触发方式不能漏成英文原值
    assert "每日同步触发" in c.get(f"/runs/{daily}").text
    evening = ctx.store.create_run(aid, "我的账号", task="sync", trigger="result")
    ctx.store.finish_run(evening, "success", summary="已同步: 申请状态「已中签」")
    assert "摇号日加查" in c.get("/runs").text and "摇号日加查触发" in c.get(f"/runs/{evening}").text
    rd = c.get(f"/runs/{run}").text
    assert "验证码识别并登录成功" in rd and "取消并重新申请" in rd
    assert c.get(f"/runs?account_id={aid}").status_code == 200
    assert c.get("/runs/99999", follow_redirects=False).headers["location"] == "/runs"


def test_settings_save_and_notify_test(env):
    c, ctx = env
    _setup(c)
    r = c.post("/settings", data={"csrf": _csrf(c, "/settings"), "notify_type": "wecom",
                                  "notify_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k",
                                  "daily_enabled": "on", "sync_time": "10:30"}, follow_redirects=False)
    assert r.status_code == 303 and "saved" in r.headers["location"]
    assert ctx.notifier.config["type"] == "wecom"
    assert ctx.store.get_setting("daily_sync") == {"enabled": True, "time": "10:30"}
    r = c.post("/settings", data={"csrf": _csrf(c, "/settings"), "notify_type": "nope", "notify_url": "x"}, follow_redirects=False)
    assert "err=" in r.headers["location"]
    r = c.post("/settings/notify/test", data={"csrf": _csrf(c, "/settings")}, follow_redirects=False)
    assert "msg=" in r.headers["location"]
    page = c.get("/settings").text
    assert "企业微信群机器人" in page and "每日同步" in page


def test_notify_test_saves_typed_config_first(env):
    c, ctx = env
    _setup(c)
    r = c.post("/settings/notify/test", data={"csrf": _csrf(c, "/settings"), "notify_type": "bark",
                                              "notify_url": "https://api.day.app/demokey"}, follow_redirects=False)
    assert "msg=" in r.headers["location"]
    assert ctx.store.get_setting("notify") == {"type": "bark", "url": "https://api.day.app/demokey", "token": "", "sendkey": "", "secret": "",
                                               "host": "", "port": "", "user": "", "to": ""}
    assert ctx.notifier.config["url"] == "https://api.day.app/demokey"
    assert "https://api.day.app/demokey" in c.get("/settings").text
    r = c.post("/settings/notify/test", data={"csrf": _csrf(c, "/settings"), "notify_type": "wecom"}, follow_redirects=False)
    assert "err=" in r.headers["location"]  # 缺地址: 不保存, 带回错误


def test_settings_saves_dingtalk_signing_secret(env):
    c, ctx = env
    _setup(c)
    r = c.post("/settings", data={"csrf": _csrf(c, "/settings"), "notify_type": "dingtalk",
                                  "notify_url": "https://oapi.dingtalk.com/robot/send?access_token=tok",
                                  "notify_secret": "SECdemo"}, follow_redirects=False)
    assert "saved" in r.headers["location"]
    assert ctx.store.get_setting("notify") == {"type": "dingtalk", "url": "https://oapi.dingtalk.com/robot/send?access_token=tok",
                                               "token": "", "sendkey": "", "secret": "SECdemo", "host": "", "port": "", "user": "", "to": ""}
    page = c.get("/settings").text
    assert "钉钉群机器人" in page and 'data-field="secret"' in page and "SECdemo" in page


def test_pages_autorefresh_while_a_run_is_active(env):
    c, ctx = env
    _setup(c)
    aid = _add(c, ctx)
    assert 'http-equiv="refresh"' not in c.get(f"/accounts/{aid}").text
    run = ctx.store.create_run(aid, "我的账号", task="reapply", trigger="manual")
    ctx.store.set_state(aid, state="running", state_text="运行中")
    assert 'http-equiv="refresh"' in c.get(f"/accounts/{aid}?tab=runs").text
    assert 'http-equiv="refresh"' in c.get("/").text
    ctx.store.finish_run(run, "success", summary="ok")
    ctx.store.set_state(aid, state="ok", state_text="正常")
    assert 'http-equiv="refresh"' not in c.get(f"/accounts/{aid}").text
    assert 'http-equiv="refresh"' not in c.get("/").text


def test_password_error_is_suspended_until_password_updated(env):
    """密码错误: 面板标成「密码错误 / 已暂停」, 只改备注不恢复, 更新密码后才恢复定时。"""
    c, ctx = env
    _setup(c)
    aid = _add(c, ctx)
    ctx.store.set_state(aid, state="auth_error", state_text="账号或密码错误, 已暂停自动任务", next_run_at=None)
    home = c.get("/").text
    assert "密码错误" in home and "已暂停" in home
    assert "2027-01-02 09:30" not in home
    assert "密码错误" in c.get(f"/accounts/{aid}").text and "已暂停" in c.get(f"/accounts/{aid}").text
    form = {"csrf": _csrf(c, f"/accounts/{aid}"), "label": "我的账号", "phone": "13800000000", "password": "",
            "reg_type": "PTC", "schedule_day": "2", "schedule_hour": "9", "schedule_minute": "30", "enabled": "on"}
    assert c.post(f"/accounts/{aid}", data=form, follow_redirects=False).status_code == 303
    assert ctx.store.get_state(aid).state == "auth_error"  # 没改密码: 继续暂停
    assert c.post(f"/accounts/{aid}", data={**form, "password": "NewPw!2"}, follow_redirects=False).status_code == 303
    st = ctx.store.get_state(aid)
    assert st.state == "idle" and st.next_run_at == "2027-01-02T09:30:00+08:00"
    assert "已暂停" not in c.get("/").text


def test_change_admin_password(env):
    """修改面板口令: 验证当前口令、新口令至少 8 位、两次一致; 改完旧口令立即失效。"""
    c, ctx = env
    _setup(c)

    def post(**fields):
        return c.post("/settings/password", data={"csrf": _csrf(c, "/settings"), **fields}, follow_redirects=False)

    assert "err=" in post(current="wrong-pass-1", new="another-pass-1", confirm="another-pass-1").headers["location"]
    assert "err=" in post(current=PW, new="short", confirm="short").headers["location"]
    assert "err=" in post(current=PW, new="another-pass-1", confirm="another-pass-2").headers["location"]
    assert ctx.auth.check_password(PW)  # 以上都被拒绝, 口令未变
    r = post(current=PW, new="another-pass-1", confirm="another-pass-1")
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert ctx.auth.check_password("another-pass-1") and not ctx.auth.check_password(PW)
    assert "面板口令已更新" in c.get(r.headers["location"]).text
    c.post("/logout", data={"csrf": _csrf(c, "/settings")})
    assert c.post("/login", data={"password": PW}).status_code == 401
    assert c.post("/login", data={"password": "another-pass-1"}, follow_redirects=False).status_code == 303
    no_csrf = c.post("/settings/password", data={"current": "another-pass-1", "new": "x" * 10, "confirm": "x" * 10})
    assert no_csrf.status_code == 403 and ctx.auth.check_password("another-pass-1")


EMAIL_FORM = {"notify_type": "email", "notify_host": "smtp.qq.com", "notify_port": "465",
              "notify_user": "u@example.test", "notify_password": "auth-code-123", "notify_to": "me@example.test"}


def test_settings_saves_email_with_encrypted_password(env):
    """邮箱授权码是真实凭据: 数据库里只有密文, 页面不回显, 只在内存里给发信用。"""
    c, ctx = env
    _setup(c)
    smtp = FakeSmtp()
    ctx.notifier._smtp = smtp  # 注入假的 smtplib, 断言实际登录用的授权码
    r = c.post("/settings", data={"csrf": _csrf(c, "/settings"), **EMAIL_FORM}, follow_redirects=False)
    assert "saved" in r.headers["location"]
    stored = ctx.store.get_setting("notify")
    assert (stored["type"], stored["host"], stored["port"], stored["user"], stored["to"]) == ("email", "smtp.qq.com", "465", "u@example.test", "me@example.test")
    assert "password" not in stored and "auth-code-123" not in json.dumps(stored)
    assert ctx.notifier.config["password"] == "auth-code-123"
    page = c.get("/settings").text
    assert "邮件 (SMTP)" in page and "auth-code-123" not in page and "已保存, 留空表示不修改" in page


def test_email_blank_password_keeps_saved_one(env):
    """改收件人时授权码留空 = 沿用已保存的; 「保存并发送测试」用的就是它。"""
    c, ctx = env
    _setup(c)
    smtp = FakeSmtp()
    ctx.notifier._smtp = smtp
    c.post("/settings", data={"csrf": _csrf(c, "/settings"), **EMAIL_FORM}, follow_redirects=False)
    r = c.post("/settings/notify/test", data={"csrf": _csrf(c, "/settings"), **EMAIL_FORM, "notify_password": "", "notify_to": "new@example.test"},
               follow_redirects=False)
    assert "msg=" in r.headers["location"] and ("login", "u@example.test", "auth-code-123") in smtp.log
    assert ctx.store.get_setting("notify")["to"] == "new@example.test" and ctx.notifier.config["password"] == "auth-code-123"


def test_email_blank_password_is_not_reused_for_another_sender(env):
    """换了发件邮箱还把授权码留空: 旧授权码属于另一个邮箱, 不能配着新用户名去登录; 保存被拒, 原配置原样保留。"""
    c, ctx = env
    _setup(c)
    c.post("/settings", data={"csrf": _csrf(c, "/settings"), **EMAIL_FORM}, follow_redirects=False)
    r = c.post("/settings", data={"csrf": _csrf(c, "/settings"), **EMAIL_FORM, "notify_user": "other@example.test", "notify_password": ""},
               follow_redirects=False)
    assert "err=" in r.headers["location"] and "重新填写授权码" in unquote(r.headers["location"])
    assert ctx.notifier.config["user"] == "u@example.test" and ctx.store.get_setting("notify")["user"] == "u@example.test"
    r = c.post("/settings", data={"csrf": _csrf(c, "/settings"), **EMAIL_FORM, "notify_user": "other@example.test", "notify_password": "code-456"},
               follow_redirects=False)
    assert "saved" in r.headers["location"] and ctx.notifier.config["password"] == "code-456"  # 重新填了就正常保存


def test_email_without_password_is_rejected_first_time(env):
    c, ctx = env
    _setup(c)
    r = c.post("/settings", data={"csrf": _csrf(c, "/settings"), **EMAIL_FORM, "notify_password": ""}, follow_redirects=False)
    assert "err=" in r.headers["location"] and not ctx.store.get_setting("notify")
    r = c.post("/settings", data={"csrf": _csrf(c, "/settings"), **EMAIL_FORM, "notify_port": "abc"}, follow_redirects=False)
    assert "err=" in r.headers["location"] and not ctx.store.get_setting("notify")
