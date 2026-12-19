"""通知渠道: 默认关闭; 渠道请求体按各家官方格式; 发送失败绝不影响任务本身。"""
import email.utils
import re
import smtplib
import ssl
from datetime import datetime, timezone

import pytest

from app.notify import Notifier


class FakeHttp:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        if self.fail:
            raise OSError("net down")
        return {"ok": True}

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        return {"ok": True}


def test_disabled_by_default():
    http = FakeHttp()
    n = Notifier(http)
    n.notify("error", "t", "c")
    assert http.calls == []


@pytest.mark.parametrize("cfg, expect", [
    ({"type": "webhook", "url": "https://example.test/hook"}, ("POST", "https://example.test/hook")),
    ({"type": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k"}, ("POST", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k")),
    ({"type": "pushplus", "token": "tok"}, ("POST", "https://www.pushplus.plus/send")),
    ({"type": "serverchan", "sendkey": "sk"}, ("POST", "https://sctapi.ftqq.com/sk.send")),
    ({"type": "bark", "url": "https://api.day.app/key"}, ("POST", "https://api.day.app/key")),
])
def test_channels_send_expected_request(cfg, expect):
    http = FakeHttp()
    Notifier(http).configure(cfg).notify("info", "标题", "内容")
    method, url = http.calls[0][0], http.calls[0][1]
    assert (method, url) == expect
    sent = str(http.calls[0][2])
    assert "标题" in sent and "内容" in sent


def test_wecom_payload_is_official_format():
    http = FakeHttp()
    Notifier(http).configure({"type": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k"}).notify("info", "标题", "内容")
    body = http.calls[0][2]["json"]
    assert body["msgtype"] == "text" and set(body) == {"msgtype", "text"}
    content = body["text"]["content"]
    assert content.startswith("[深圳摇号·提示] 标题\n") and content.endswith("标题\n内容")


def test_failure_does_not_raise_but_test_send_reports():
    http = FakeHttp(fail=True)
    n = Notifier(http).configure({"type": "webhook", "url": "https://example.test/hook"})
    n.notify("error", "t", "c")
    ok, msg = n.send_test()
    assert ok is False and "net down" in msg
    ok2, _ = Notifier(FakeHttp()).configure({"type": "webhook", "url": "https://example.test/hook"}).send_test()
    assert ok2 is True


def test_incomplete_config_rejected():
    with pytest.raises(ValueError):
        Notifier(FakeHttp()).configure({"type": "webhook"})
    with pytest.raises(ValueError):
        Notifier(FakeHttp()).configure({"type": "nope", "url": "x"})
    with pytest.raises(ValueError):
        Notifier(FakeHttp()).configure({"type": "dingtalk", "secret": "SECdemo"})  # 只填加签密钥, 缺 Webhook 地址
    ok, msg = Notifier(FakeHttp()).send_test()
    assert ok is False and "未配置" in msg


DING = "https://oapi.dingtalk.com/robot/send?access_token=tok"


class DingReply:
    """钉钉的应答: 配置不对时仍是 HTTP 200, 只在应答 JSON 的 errcode 里报错。"""

    def __init__(self, errcode=0, errmsg="ok"):
        self.body = {"errcode": errcode, "errmsg": errmsg}

    def json(self):
        return self.body


class DingHttp(FakeHttp):
    def __init__(self, errcode=0, errmsg="ok"):
        super().__init__()
        self.reply = DingReply(errcode, errmsg)

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        return self.reply


def test_dingtalk_text_payload():
    http = DingHttp()
    Notifier(http).configure({"type": "dingtalk", "url": DING}).notify("info", "标题", "内容")
    method, url, kw = http.calls[0]
    assert (method, url) == ("POST", DING)
    assert kw["json"] == {"msgtype": "text", "text": {"content": "[深圳摇号·提示] 标题\n内容"}}


def test_dingtalk_signed_request_follows_official_algorithm(monkeypatch):
    """机器人开了「加签」: URL 追加 timestamp 与 sign = urlencode(base64(HMAC-SHA256(secret, "{timestamp}\\n{secret}")))。"""
    monkeypatch.setattr("app.notify.time.time", lambda: 1700000000.0)
    http = DingHttp()
    Notifier(http).configure({"type": "dingtalk", "url": DING, "secret": "SECdemo"}).notify("info", "标题", "内容")
    assert http.calls[0][1] == f"{DING}&timestamp=1700000000000&sign=lOvVf9TQCVugV68mGbSZCg0gzOl1SVjxWi1MyVZCUuA%3D"


def test_dingtalk_error_code_fails_the_test_send():
    """钉钉配置不对时仍回 HTTP 200: 测试发送必须如实报失败, 不能假成功; 后台通知照旧不抛出。"""
    n = Notifier(DingHttp(errcode=310000, errmsg="keywords not in content")).configure({"type": "dingtalk", "url": DING})
    n.notify("error", "t", "c")
    ok, msg = n.send_test()
    assert ok is False and "keywords not in content" in msg
    ok, _ = Notifier(DingHttp()).configure({"type": "dingtalk", "url": DING}).send_test()
    assert ok is True


class FakeSmtpClient:
    def __init__(self, log, fail, owner):
        self.log, self.fail, self.owner = log, fail, owner

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def ehlo(self):
        self.log.append("ehlo")

    def starttls(self, context=None):
        self.log.append("starttls")
        self.owner.contexts["starttls"] = context

    def login(self, user, password):
        self.log.append(("login", user, password))
        if self.fail:
            raise smtplib.SMTPAuthenticationError(535, self.fail.encode())

    def send_message(self, msg):
        self.log.append(("send", msg))


class FakeSmtp:
    """smtplib 的替身: 记录连接方式与调用顺序, 不连网。方法签名必须与真实 smtplib 一致 (SMTP 不收 context, SMTP_SSL / starttls 收)。"""

    def __init__(self, fail=""):
        self.log, self.fail, self.contexts = [], fail, {}

    def SMTP_SSL(self, host, port, timeout=None, context=None):
        self.log.append(("SMTP_SSL", host, port))
        self.contexts["SMTP_SSL"] = context
        return FakeSmtpClient(self.log, self.fail, self)

    def SMTP(self, host, port, timeout=None):
        self.log.append(("SMTP", host, port))
        return FakeSmtpClient(self.log, self.fail, self)


def _verifies_peer(ctx) -> bool:
    return ctx is not None and ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED


EMAIL = {"type": "email", "host": "smtp.qq.com", "port": "465", "user": "u@example.test", "password": "auth-code-123", "to": "me@example.test"}


def test_email_ssl_port_logs_in_and_sends():
    smtp = FakeSmtp()
    Notifier(FakeHttp(), smtp=smtp).configure(EMAIL).notify("info", "标题", "内容")
    assert smtp.log[0] == ("SMTP_SSL", "smtp.qq.com", 465) and "starttls" not in smtp.log
    assert ("login", "u@example.test", "auth-code-123") in smtp.log
    msg = [x[1] for x in smtp.log if isinstance(x, tuple) and x[0] == "send"][0]
    assert msg["Subject"] == "[深圳摇号·提示] 标题" and msg["From"] == "u@example.test" and msg["To"] == "me@example.test"
    assert "内容" in msg.get_content()
    assert _verifies_peer(smtp.contexts["SMTP_SSL"])  # smtplib 默认的 SSL 上下文不校验证书, 必须显式传校验的, 否则授权码会交给冒充的服务器


def test_email_other_ports_upgrade_to_tls_before_login():
    """587 这类端口是明文连接再升级: 授权码必须在 STARTTLS 之后才发出去。"""
    smtp = FakeSmtp()
    Notifier(FakeHttp(), smtp=smtp).configure({**EMAIL, "port": "587"}).notify("info", "标题", "内容")
    assert [x if isinstance(x, str) else x[0] for x in smtp.log] == ["SMTP", "ehlo", "starttls", "ehlo", "login", "send"]
    assert _verifies_peer(smtp.contexts["starttls"])


def test_email_carries_date_and_message_id():
    """Date 与 Message-ID 是 RFC 5322 要求的头, EmailMessage 不会自动补; 缺了会被反垃圾评分扣分, 通知容易进垃圾箱。"""
    smtp = FakeSmtp()
    Notifier(FakeHttp(), smtp=smtp).configure(EMAIL).notify("info", "标题", "内容")
    msg = [x[1] for x in smtp.log if isinstance(x, tuple) and x[0] == "send"][0]
    sent_at = email.utils.parsedate_to_datetime(str(msg["Date"]))
    assert abs((sent_at - datetime.now(timezone.utc)).total_seconds()) < 60
    assert re.fullmatch(r"<[^@\s]+@example\.test>", str(msg["Message-ID"]))  # 域名取自发件邮箱, 不是运行机器的主机名
    assert b"Date: " in msg.as_bytes() and b"Message-ID: <" in msg.as_bytes()


def test_email_login_failure_is_reported_by_test_send():
    """邮箱拒绝授权码: 后台通知照旧只记日志, 「发送测试消息」必须如实报失败。"""
    n = Notifier(FakeHttp(), smtp=FakeSmtp(fail="535 auth failed")).configure(EMAIL)
    n.notify("error", "t", "c")
    ok, msg = n.send_test()
    assert ok is False and "auth failed" in msg


def test_email_config_is_validated():
    for bad in ({"port": "abc"}, {"port": "70000"}, {"port": "0"}, {"user": "no-at-sign"}, {"to": "no-at-sign"}, {"password": ""}):
        with pytest.raises(ValueError):
            Notifier(FakeHttp()).configure({**EMAIL, **bad})


def test_email_password_is_encrypted_at_rest():
    from app.notify import to_memory, to_storage
    from tests.test_store import KEY

    stored = to_storage(EMAIL, KEY)
    assert "password" not in stored and "auth-code-123" not in str(stored)
    assert to_memory(stored, KEY) == EMAIL
    assert to_memory(stored, bytes(range(32))) == {}  # 密钥变了解不开: 停用通知, 不能带着空授权码去登录, 也不能让程序起不来
    assert to_memory(None, KEY) == {} and to_storage({"type": "bark", "url": "https://api.day.app/k"}, KEY) == {"type": "bark", "url": "https://api.day.app/k"}
