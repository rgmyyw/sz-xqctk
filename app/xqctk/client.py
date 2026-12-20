"""apply.jtys.sz.gov.cn 站点客户端。请求头逐项照搬用户 HAR (微信 Android WebView), 不要“优化”。"""
from __future__ import annotations

import secrets
from typing import Callable

import requests

from .parsers import (
    LoginOutcome,
    LoginResult,
    ManageInfo,
    decode_taiji_note,
    parse_login,
    parse_manage,
)

BASE = "https://apply.jtys.sz.gov.cn/apply"
PORTAL = "https://xqctk.jtys.sz.gov.cn/"
ORIGIN = "https://apply.jtys.sz.gov.cn"
MANAGE_URL = f"{BASE}/app/login/person/manage"
INTRO_URL = f"{BASE}/app/login/person/reapply"

UA = (
    "Mozilla/5.0 (Linux; Android 16; 24122RKC7C Build/BP2A.250605.031.A3; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/156.0.8078.81 Mobile Safari/537.36 "
    "XWEB/1560063 MMWEBSDK/20260502 MMWEBID/4204 REV/379ee0b45c94853caaf778fe44cd28565b749bd1 "
    "MicroMessenger/8.0.72.3100(0x28004853) WeChat/arm64 Weixin NetType/5G Language/zh_CN ABI/arm64"
)
ACCEPT_HTML = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,image/jxl,image/wxpic,image/avif,image/webp,"
    "image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
)
ACCEPT_IMAGE = "image/wxpic,image/jxl,image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"
ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7"
ACCEPT_ENCODING = "gzip, deflate, br, zstd"
CH = {
    "sec-ch-ua": '"Not:A-Brand";v="8", "Chromium";v="156", "Android WebView";v="156"',
    "sec-ch-ua-mobile": "?1",
    "sec-ch-ua-platform": '"Android"',
}
PAGE_HEADERS = {
    **CH,
    "Upgrade-Insecure-Requests": "1",
    "User-Agent": UA,
    "Accept": ACCEPT_HTML,
    "X-Requested-With": "com.tencent.mm",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-User": "?1",
    "Sec-Fetch-Dest": "document",
    "Accept-Encoding": ACCEPT_ENCODING,
    "Accept-Language": ACCEPT_LANGUAGE,
}
LOGIN_HEADERS = {
    "Cache-Control": "max-age=0",
    **CH,
    "Upgrade-Insecure-Requests": "1",
    "Content-Type": "application/x-www-form-urlencoded",
    "User-Agent": UA,
    "Origin": PORTAL.rstrip("/"),
    "Accept": ACCEPT_HTML,
    "X-Requested-With": "com.tencent.mm",
    "Sec-Fetch-Site": "same-site",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-User": "?1",
    "Sec-Fetch-Dest": "document",
    "Referer": PORTAL,
    "Accept-Encoding": ACCEPT_ENCODING,
    "Accept-Language": ACCEPT_LANGUAGE,
}
CAPTCHA_HEADERS = {
    **CH,
    "User-Agent": UA,
    "Accept": ACCEPT_IMAGE,
    "X-Requested-With": "com.tencent.mm",
    "Sec-Fetch-Site": "same-site",
    "Sec-Fetch-Mode": "no-cors",
    "Sec-Fetch-Dest": "image",
    "Referer": PORTAL,
    "Accept-Encoding": ACCEPT_ENCODING,
    "Accept-Language": ACCEPT_LANGUAGE,
}
XHR_HEADERS = {
    "sec-ch-ua-platform": '"Android"',
    "X-Requested-With": "XMLHttpRequest",
    "User-Agent": UA,
    "Accept": "*/*",
    "sec-ch-ua": CH["sec-ch-ua"],
    "sec-ch-ua-mobile": "?1",
    "Origin": ORIGIN,
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
    "Accept-Encoding": ACCEPT_ENCODING,
    "Accept-Language": ACCEPT_LANGUAGE,
}


class SiteError(Exception):
    """站点返回了无法推进的结果。"""


class SessionExpired(SiteError):
    """会话失效 (被跳回门户或页面不含数据), 需要重新登录。"""


class XqctkClient:
    def __init__(
        self,
        session: requests.Session | None = None,
        base: str = BASE,
        timeout: float = 20,
        captcha_getter: Callable[[], bytes] | None = None,
    ) -> None:
        self.s = session or requests.Session()
        self.base = base.rstrip("/")
        self.timeout = timeout
        self._captcha_getter = captcha_getter

    def __enter__(self) -> XqctkClient:
        return self

    def __exit__(self, *exc_info) -> bool:
        self.s.close()  # Runner 每次任务新建一个客户端并用 with 管理: 跑完或出错都关掉连接; 返回 False 让错误原样上抛
        return False

    # ---------- 基础 ----------

    def _request(self, method: str, url: str, headers: dict, **kw):
        try:
            return self.s.request(method, url, headers=headers, timeout=self.timeout, allow_redirects=False, **kw)
        except requests.RequestException as e:
            raise SiteError(f"请求 {method} {url.split('?')[0]} 失败: {e.__class__.__name__}: {e}") from e

    def _get_page(self, url: str, referer: str) -> str:
        r = self._request("GET", url, {**PAGE_HEADERS, "Referer": referer})
        if r.status_code != 200:
            raise SessionExpired(f"GET {url.split('/apply')[-1]} 返回 HTTP {r.status_code}")
        text = r.content.decode("utf-8", "replace")
        if not text.strip():
            raise SessionExpired("页面内容为空")
        return text

    # ---------- 登录 ----------

    def fetch_captcha(self) -> bytes:
        r = self._request("GET", f"{self.base}/app/validCodeImage", CAPTCHA_HEADERS, params={"ee": "1"})
        if r.status_code != 200 or not r.content:
            raise SiteError(f"获取验证码失败 HTTP {r.status_code}")
        return r.content

    def login(self, phone: str, password: str, code: str) -> LoginResult:
        from .crypto import encrypt_password

        r = self._request(
            "POST",
            f"{self.base}/app/increment/person/login",
            LOGIN_HEADERS,
            data={
                "loginType": "MOBILE",
                "loginCode": phone,
                "password": encrypt_password(password),
                "validCode": code,
            },
        )
        return parse_login(r.status_code, r.headers.get("Location"))

    def login_with_captcha(
        self,
        phone: str,
        password: str,
        solver,
        *,
        max_submits: int = 3,
        pause: float = 0.4,
        on_event: Callable[[str], None] | None = None,
    ) -> LoginResult:
        """取码 -> 登录; 只有「验证码不正确」才换码重试, 口令错误/封禁立即停。"""
        fetch = self._captcha_getter or self.fetch_captcha
        res = LoginResult(LoginOutcome.UNKNOWN, "未尝试登录")
        for _ in range(max_submits):
            code = solver.solve(fetch, pause=pause)
            if code is None:
                return LoginResult(LoginOutcome.UNKNOWN, "验证码多次识别不一致, 放弃本次登录")
            res = self.login(phone, password, code)
            if on_event:
                on_event(f"登录 -> {res.outcome.value} {res.message}".strip())
            if res.outcome is not LoginOutcome.CAPTCHA_WRONG:
                return res
        return res

    # ---------- 页面 ----------

    def manage(self) -> ManageInfo:
        html = self._get_page(f"{self.base}/app/login/person/manage", f"{self.base}/app/login/person/manage")
        info = parse_manage(html)
        if info.status is None:
            raise SessionExpired("管理页不含申请状态")
        return info

    def get_intro(self) -> str:
        return self._get_page(f"{self.base}/app/login/person/reapply", f"{self.base}/app/login/person/manage")

    def get_reapply_form(self, path: str) -> str:
        return self._get_page(f"{self.base}{path.split('/apply', 1)[1]}", f"{self.base}/app/login/person/reapply")

    # ---------- 动作 ----------

    def cancel(self) -> str:
        r = self._request(
            "POST", f"{self.base}/app/login/person/cancel",
            {**XHR_HEADERS, "Referer": f"{self.base}/app/login/person/manage"}, data=b"",
        )
        return self._note(r)

    def submit_reapply(self, path: str, fields: list[tuple[str, str]]) -> str:
        url = f"{self.base}{path.split('/apply', 1)[1]}"
        r = self._request(
            "POST", url,
            {**XHR_HEADERS, "Referer": url, "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
            data=fields,
        )
        return self._note(r)

    @staticmethod
    def _note(r) -> str:
        if r.status_code == 302:
            raise SessionExpired("会话失效, 操作被跳转")
        note = decode_taiji_note(r.headers)
        if not note:
            raise SiteError(f"操作无结果返回 (HTTP {r.status_code}, 长度 {len(r.content)})")
        if "成功" not in note:
            raise SiteError(note)
        return note


def random_sequence_code() -> str:
    """页面 jquery.tjall.js 的 getRandCode(): 4 个随机数字, 纯客户端生成。"""
    return "".join(secrets.choice("0123456789") for _ in range(4))
