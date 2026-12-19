"""通知渠道 (全部可选, 默认关闭)。发失败只记日志, 绝不影响任务本身。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any
from urllib.parse import quote_plus

import requests

from .xqctk.crypto import decrypt_secret, encrypt_secret

log = logging.getLogger("xqctk.notify")
SSL_PORT = 465  # 隐式 SSL 端口; 其它端口按「明文连接后 STARTTLS」处理

CHANNELS = {
    "webhook": {"name": "通用 Webhook", "hint": "POST JSON: {title, content, level}", "fields": ("url",)},
    "wecom": {"name": "企业微信群机器人", "hint": "群机器人 Webhook 地址", "fields": ("url",)},
    "pushplus": {"name": "PushPlus", "hint": "pushplus token", "fields": ("token",)},
    "serverchan": {"name": "Server酱 Turbo", "hint": "SendKey", "fields": ("sendkey",)},
    "bark": {"name": "Bark", "hint": "https://api.day.app/<你的key>", "fields": ("url",)},
    "dingtalk": {
        "name": "钉钉群机器人",
        "hint": "钉钉群「自定义机器人」的 Webhook 地址。安全设置选「自定义关键词」时加一个「深圳摇号」; 选「加签」再把密钥填在下面",
        "fields": ("url",),
        "optional": ("secret",),
    },
    "email": {
        "name": "邮件 (SMTP)",
        "hint": "用发件邮箱的 SMTP 服务直接发送: 先在邮箱后台开启 SMTP 并生成授权码 (不是登录密码)。465 端口走 SSL, 587 等端口走 STARTTLS",
        "fields": ("host", "port", "user", "password", "to"),
    },
}
LEVEL_LABEL = {"info": "提示", "success": "成功", "warn": "注意", "error": "失败"}
TIMEOUT = 10


class Notifier:
    def __init__(self, http: Any = requests, smtp: Any = smtplib) -> None:
        self._http = http
        self._smtp = smtp
        self._cfg: dict = {}

    @property
    def config(self) -> dict:
        return dict(self._cfg)

    def configure(self, cfg: dict | None) -> "Notifier":
        cfg = {k: (str(v).strip() if v is not None else "") for k, v in (cfg or {}).items()}
        if cfg:
            if cfg.get("type") not in CHANNELS:
                raise ValueError("未知的通知渠道")
            for f in CHANNELS[cfg["type"]]["fields"]:
                if not cfg.get(f):
                    raise ValueError(f"通知渠道缺少 {f}")
                if f == "url" and not str(cfg[f]).startswith(("https://", "http://")):
                    raise ValueError("通知地址必须是 http(s) URL")
            if cfg["type"] == "email":
                if not cfg["port"].isdecimal() or not 1 <= int(cfg["port"]) <= 65535:
                    raise ValueError("邮件端口应是 1 到 65535 的整数")
                if "@" not in cfg["user"] or "@" not in cfg["to"]:
                    raise ValueError("发件邮箱或收件邮箱的格式不对")
        self._cfg = cfg
        return self

    def _deliver(self, title: str, content: str) -> None:
        cfg, http = self._cfg, self._http
        t = cfg["type"]
        if t == "wecom":
            http.post(cfg["url"], json={"msgtype": "text", "text": {"content": f"{title}\n{content}"}}, timeout=TIMEOUT)
        elif t == "pushplus":
            http.post("https://www.pushplus.plus/send", json={"token": cfg["token"], "title": title, "content": content, "template": "txt"}, timeout=TIMEOUT)
        elif t == "serverchan":
            http.post(f"https://sctapi.ftqq.com/{cfg['sendkey']}.send", data={"title": title, "desp": content}, timeout=TIMEOUT)
        elif t == "bark":
            http.post(cfg["url"].rstrip("/"), json={"title": title, "body": content, "group": "sz-xqctk"}, timeout=TIMEOUT)
        elif t == "dingtalk":
            url = cfg["url"]
            if cfg.get("secret"):  # 机器人开了「加签」
                ts = str(int(time.time() * 1000))
                digest = hmac.new(cfg["secret"].encode("utf-8"), f"{ts}\n{cfg['secret']}".encode("utf-8"), hashlib.sha256).digest()
                url += f"{'&' if '?' in url else '?'}timestamp={ts}&sign={quote_plus(base64.b64encode(digest))}"
            resp = http.post(url, json={"msgtype": "text", "text": {"content": f"{title}\n{content}"}}, timeout=TIMEOUT)
            body = resp.json() if resp is not None and hasattr(resp, "json") else None
            if body and body.get("errcode", 0) != 0:  # 钉钉配置不对时仍是 HTTP 200, 只在 errcode 里报错
                raise RuntimeError(f"钉钉返回 errcode {body.get('errcode')}: {body.get('errmsg')}")
        elif t == "email":
            self._smtp_send(title, content)
        else:
            http.post(cfg["url"], json={"title": title, "content": content}, timeout=TIMEOUT)

    def _smtp_send(self, title: str, content: str) -> None:
        cfg = self._cfg
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = title, cfg["user"], cfg["to"]
        # RFC 5322 要求的两个头 EmailMessage 不会自动补; 缺了容易被反垃圾评分判成垃圾邮件
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=cfg["user"].partition("@")[2])
        msg.set_content(content)
        port = int(cfg["port"])
        # smtplib 默认的 SSL 上下文不校验证书, 冒充的 SMTP 服务器能骗走授权码; 两条路径都显式用校验证书的
        tls = ssl.create_default_context()
        if port == SSL_PORT:
            smtp = self._smtp.SMTP_SSL(cfg["host"], port, timeout=TIMEOUT, context=tls)
        else:
            smtp = self._smtp.SMTP(cfg["host"], port, timeout=TIMEOUT)
        with smtp:
            smtp.ehlo()
            if port != SSL_PORT:
                smtp.starttls(context=tls)  # 明文端口: 先升级成加密连接, 授权码不能裸着发出去
                smtp.ehlo()
            smtp.login(cfg["user"], cfg["password"])
            smtp.send_message(msg)

    def notify(self, level: str, title: str, content: str) -> None:
        if not self._cfg:
            return
        label = LEVEL_LABEL.get(level, level)
        try:
            self._deliver(f"[深圳摇号·{label}] {title}", content)
        except Exception as e:  # 通知只是附属能力
            log.warning("通知发送失败: %s: %s", e.__class__.__name__, e)

    def send_test(self) -> tuple[bool, str]:
        if not self._cfg:
            return False, "未配置通知渠道"
        try:
            self._deliver("[深圳摇号·测试] 通知已接通", "这是一条测试消息, 收到说明渠道配置正确。")
            return True, "已发送, 请在接收端查看"
        except Exception as e:
            return False, f"发送失败: {e.__class__.__name__}: {e}"


def to_storage(cfg: dict | None, cred_key: bytes) -> dict | None:
    """落库前的形态: 邮箱授权码换成密文, 其它渠道原样。"""
    if not cfg:
        return cfg
    out = {k: v for k, v in cfg.items() if k != "password"}
    if cfg.get("type") == "email" and cfg.get("password"):
        out["password_enc"] = encrypt_secret(cred_key, cfg["password"])
    return out


def to_memory(stored: dict | None, cred_key: bytes) -> dict:
    """读库后的形态: 把授权码解回内存。解不开 (换了 SECRET_KEY) 就停用通知等用户重填, 不能带着空授权码去登录。"""
    if not stored:
        return {}
    out = {k: v for k, v in stored.items() if k != "password_enc"}
    if stored.get("password_enc"):
        try:
            out["password"] = decrypt_secret(cred_key, stored["password_enc"])
        except ValueError as e:
            log.warning("邮件授权码无法解密 (SECRET_KEY 变了?), 邮件通知已停用, 请在设置里重填: %s", e)
            return {}
    return out
