"""XqctkClient: 请求头照 HAR 原样, 流程状态机 (登录重试 / 会话失效 / 成功信号) 用假会话验证。"""
import base64

import pytest

from app.xqctk import crypto
from app.xqctk.client import BASE, SessionExpired, SiteError, XqctkClient
from app.xqctk.parsers import LoginOutcome, build_reapply_fields, parse_prefill
from tests.test_parsers import FIX, MANAGE_OK, _msg

UA = "Mozilla/5.0 (Linux; Android 16; 24122RKC7C Build/BP2A.250605.031.A3; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/156.0.8078.81 Mobile Safari/537.36 XWEB/1560063 MMWEBSDK/20260502 MMWEBID/4204 REV/379ee0b45c94853caaf778fe44cd28565b749bd1 MicroMessenger/8.0.72.3100(0x28004853) WeChat/arm64 Weixin NetType/5G Language/zh_CN ABI/arm64"


class FakeResponse:
    def __init__(self, status=200, headers=None, content=b"", text=None):
        self.status_code = status
        self.headers = headers or {}
        self.content = content if text is None else text.encode("utf-8")

    @property
    def text(self):
        return self.content.decode("utf-8", "replace")

    @property
    def encoding(self):
        return "utf-8"


class FakeSession:
    """按 (method, path) 依次出队; 记录每次请求便于断言请求头/请求体。"""

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []
        self.closed = False

    def close(self):
        self.closed = True

    def request(self, method, url, **kw):
        path = "/" + url.split("//", 1)[1].split("/", 1)[1].split("?")[0]
        self.calls.append((method, path, kw))
        queue = self.script.get((method, path))
        if not queue:
            raise AssertionError(f"未预期的请求 {method} {path}")
        return queue.pop(0)


def _login_resp(message=None):
    if message is None:
        return FakeResponse(302, {"Location": MANAGE_OK})
    return FakeResponse(302, {"Location": _msg(message)})


def _hdr(kw, name):
    return {k.lower(): v for k, v in kw["headers"].items()}[name.lower()]


# ---------- 生命周期 ----------


def test_client_as_context_manager_closes_its_session():
    """Runner 用 `with client_factory() as client` 管理客户端: 每次任务新建一个, 跑完就关连接。
    真实客户端必须支持这个协议 —— 此前只有测试替身 FakeClient 支持, 真机一进任务就报 TypeError。"""
    s = FakeSession({})
    with XqctkClient(session=s) as c:
        assert c.s is s
    assert s.closed


def test_client_context_closes_on_error_and_lets_error_through():
    """任务中途出错: 连接照样关掉, 错误原样抛给 Runner 记进运行记录, 不能被 with 吞掉。"""
    s = FakeSession({})
    with pytest.raises(RuntimeError, match="boom"):
        with XqctkClient(session=s):
            raise RuntimeError("boom")
    assert s.closed


# ---------- 登录 ----------


def test_login_success_sends_har_shaped_request():
    s = FakeSession({("POST", "/apply/app/increment/person/login"): [_login_resp()]})
    c = XqctkClient(session=s)
    res = c.login("13800000000", "Dummy123456", "aB3d")
    assert res.outcome is LoginOutcome.SUCCESS
    method, path, kw = s.calls[0]
    assert method == "POST" and kw["allow_redirects"] is False
    assert kw["data"] == {"loginType": "MOBILE", "loginCode": "13800000000",
                          "password": crypto.encrypt_password("Dummy123456"), "validCode": "aB3d"}
    h = {k.lower(): v for k, v in kw["headers"].items()}
    assert h["user-agent"] == UA
    assert h["origin"] == "https://xqctk.jtys.sz.gov.cn"
    assert h["referer"] == "https://xqctk.jtys.sz.gov.cn/"
    assert h["x-requested-with"] == "com.tencent.mm"
    assert h["content-type"] == "application/x-www-form-urlencoded"
    assert h["sec-fetch-site"] == "same-site" and h["sec-fetch-mode"] == "navigate" and h["sec-fetch-dest"] == "document"
    assert h["sec-ch-ua-mobile"] == "?1" and h["sec-ch-ua-platform"] == '"Android"'
    assert h["accept-language"] == "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7"
    assert "Dummy123456" not in str(kw["data"]["password"])


@pytest.mark.parametrize("msg, outcome", [
    ("验证码不正确", LoginOutcome.CAPTCHA_WRONG),
    ("用户名与密码不匹配", LoginOutcome.BAD_CREDENTIALS),
    ("登录失败次数超过10次，5分钟内禁止登录", LoginOutcome.RATE_LIMITED),
])
def test_login_failures(msg, outcome):
    s = FakeSession({("POST", "/apply/app/increment/person/login"): [_login_resp(msg)]})
    assert XqctkClient(session=s).login("13800000000", "x", "aB3d").outcome is outcome


def test_login_unexpected_status_is_unknown():
    s = FakeSession({("POST", "/apply/app/increment/person/login"): [FakeResponse(200, text="<html>oops</html>")]})
    res = XqctkClient(session=s).login("13800000000", "x", "aB3d")
    assert res.outcome is LoginOutcome.UNKNOWN


def test_fetch_captcha_headers():
    s = FakeSession({("GET", "/apply/app/validCodeImage"): [FakeResponse(200, {"Content-Type": "image/jpeg"}, b"\xff\xd8png")]})
    c = XqctkClient(session=s)
    assert c.fetch_captcha() == b"\xff\xd8png"
    method, _, kw = s.calls[0]
    assert method == "GET" and kw["params"] == {"ee": "1"}
    h = {k.lower(): v for k, v in kw["headers"].items()}
    assert h["referer"] == "https://xqctk.jtys.sz.gov.cn/"
    assert h["x-requested-with"] == "com.tencent.mm"
    assert h["sec-fetch-dest"] == "image" and h["sec-fetch-mode"] == "no-cors" and h["sec-fetch-site"] == "same-site"
    assert h["accept"].startswith("image/wxpic,image/jxl,image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8")


class FakeSolver:
    def __init__(self, codes):
        self.codes = list(codes)

    def solve(self, fetch, max_cycles=15, pause=0.0):
        return self.codes.pop(0)


def test_login_with_captcha_retries_only_on_captcha_error():
    s = FakeSession({("POST", "/apply/app/increment/person/login"): [
        _login_resp("验证码不正确"), _login_resp("验证码不正确"), _login_resp(),
    ]})
    c = XqctkClient(session=s, captcha_getter=lambda: b"img")
    res = c.login_with_captcha("13800000000", "pw", FakeSolver(["a1b2", "c3d4", "e5f6"]), pause=0)
    assert res.outcome is LoginOutcome.SUCCESS
    submits = [kw for m, p, kw in s.calls if p.endswith("/login")]
    assert [kw["data"]["validCode"] for kw in submits] == ["a1b2", "c3d4", "e5f6"]


def test_login_with_captcha_stops_on_bad_credentials():
    s = FakeSession({("POST", "/apply/app/increment/person/login"): [_login_resp("用户名与密码不匹配")]})
    res = XqctkClient(session=s, captcha_getter=lambda: b"img").login_with_captcha(
        "13800000000", "pw", FakeSolver(["a1b2", "c3d4"]), pause=0)
    assert res.outcome is LoginOutcome.BAD_CREDENTIALS
    assert len([1 for *_, kw in s.calls if "validCode" in kw.get("data", {})]) == 1


def test_login_with_captcha_stops_when_solver_gives_up():
    s = FakeSession({("POST", "/apply/app/increment/person/login"): []})
    res = XqctkClient(session=s, captcha_getter=lambda: b"img").login_with_captcha(
        "13800000000", "pw", FakeSolver([None, None]), pause=0)
    assert res.outcome is LoginOutcome.UNKNOWN
    assert s.calls == []


# ---------- manage ----------


def test_manage_parses_page():
    s = FakeSession({("GET", "/apply/app/login/person/manage"): [
        FakeResponse(200, text=(FIX / "manage_before.html").read_text(encoding="utf-8"))]})
    info = XqctkClient(session=s).manage()
    assert info.code == "1000000000001" and info.status == "指标失效"
    m, _, kw = s.calls[0]
    h = {k.lower(): v for k, v in kw["headers"].items()}
    assert h["referer"] == f"{BASE}/app/login/person/manage"
    assert h["x-requested-with"] == "com.tencent.mm" and h["upgrade-insecure-requests"] == "1"
    assert h["sec-fetch-site"] == "same-origin" and h["sec-fetch-mode"] == "navigate" and h["sec-fetch-dest"] == "document"


def test_manage_redirect_means_session_expired():
    s = FakeSession({("GET", "/apply/app/login/person/manage"): [
        FakeResponse(302, {"Location": "https://xqctk.jtys.sz.gov.cn/"})]})
    with pytest.raises(SessionExpired):
        XqctkClient(session=s).manage()


def test_manage_page_without_data_is_session_expired():
    s = FakeSession({("GET", "/apply/app/login/person/manage"): [FakeResponse(200, text="<html>请先登录</html>")]})
    with pytest.raises(SessionExpired):
        XqctkClient(session=s).manage()


# ---------- 取消 / 重提 ----------


def test_cancel_sends_empty_xhr_and_reads_note():
    s = FakeSession({("POST", "/apply/app/login/person/cancel"): [
        FakeResponse(200, {"taiji_note": base64.b64encode("取消申请成功".encode()).decode()})]})
    c = XqctkClient(session=s)
    assert c.cancel() == "取消申请成功"
    m, p, kw = s.calls[0]
    assert not kw.get("data")
    h = {k.lower(): v for k, v in kw["headers"].items()}
    assert h["x-requested-with"] == "XMLHttpRequest"
    assert h["origin"] == "https://apply.jtys.sz.gov.cn"
    assert h["referer"] == f"{BASE}/app/login/person/manage"
    assert h["accept"] == "*/*" and h["sec-fetch-mode"] == "cors" and h["sec-fetch-dest"] == "empty"


def test_cancel_without_success_note_is_error():
    s = FakeSession({("POST", "/apply/app/login/person/cancel"): [FakeResponse(200, text="")]})
    with pytest.raises(SiteError):
        XqctkClient(session=s).cancel()


def test_reapply_form_get_and_submit():
    path = "/apply/app/login/person/zzz/reapply"
    s = FakeSession({
        ("GET", "/apply/app/login/person/reapply"): [FakeResponse(200, text=(FIX / "reapply_intro.html").read_text(encoding="utf-8"))],
        ("GET", path): [FakeResponse(200, text=(FIX / "reapply_form.html").read_text(encoding="utf-8"))],
        ("POST", path): [FakeResponse(200, {"taiji_note": base64.b64encode("申请成功".encode()).decode()})],
    })
    c = XqctkClient(session=s)
    intro = c.get_intro()
    form_html = c.get_reapply_form(path)
    pf = parse_prefill(form_html)
    assert pf.name == "张三丰"
    note = c.submit_reapply(path, build_reapply_fields(pf, reg_type="PTC", sequence_code="1234"))
    assert note == "申请成功"
    get_intro, _, kw1 = s.calls[0]
    assert _hdr(kw1, "Referer") == f"{BASE}/app/login/person/manage"
    assert _hdr(kw1, "Upgrade-Insecure-Requests") == "1" and _hdr(kw1, "X-Requested-With") == "com.tencent.mm"
    _, _, kw2 = s.calls[1]
    assert _hdr(kw2, "Referer") == f"{BASE}/app/login/person/reapply"
    assert intro and "personType" in intro
    m, p, kw3 = s.calls[2]
    assert isinstance(kw3["data"], list) and kw3["data"][0] == ("birthday", "1990-01-01")
    assert _hdr(kw3, "Content-Type") == "application/x-www-form-urlencoded; charset=UTF-8"
    assert _hdr(kw3, "X-Requested-With") == "XMLHttpRequest"
    assert _hdr(kw3, "Origin") == "https://apply.jtys.sz.gov.cn"
    assert _hdr(kw3, "Referer") == "https://apply.jtys.sz.gov.cn" + path


def test_submit_reapply_failure_note_is_error():
    path = "/apply/app/login/person/zzz/reapply"
    s = FakeSession({("POST", path): [FakeResponse(200, {"taiji_note": base64.b64encode("申请失败:重复申请".encode()).decode()})]})
    with pytest.raises(SiteError, match="申请失败:重复申请"):
        XqctkClient(session=s).submit_reapply(path, [("birthday", "1990-01-01")])
