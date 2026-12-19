"""深圳小汽车增量调控管理系统 (apply.jtys.sz.gov.cn) 页面与响应解析。

全部基于脱敏 HAR 夹具验证; 页面是嵌套了多段 `<!DOCTYPE html>` 的老式 JSP 页,
因此用 BeautifulSoup 宽松解析 + 少量正则, 不依赖整体结构。
"""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from enum import Enum
from urllib.parse import unquote

from bs4 import BeautifulSoup, NavigableString, Tag

MANAGE_PATH_SUFFIX = "/app/login/person/manage"
VALID_REG_TYPES = ("CDD", "PTC", "JJC", "XNY")

# 身份类型 -> 重提入口: 正常从说明页 JS 实时解析, 这里只是页面不可用时的兜底
DEFAULT_TYPE_PATHS = {
    "BSHJ": "/apply/app/login/person/bshj/reapply",
    "ZZZ": "/apply/app/login/person/zzz/reapply",
    "TX": "/apply/app/increment/person/tx/reapply",
    "JJ": "/apply/app/login/person/jj/reapply",
    "GA": "/apply/app/login/person/ga/reapply",
    "TW": "/apply/app/login/person/tw/reapply",
    "HQ": "/apply/app/increment/person/hq/apply.html",
    "WJ": "/apply/app/login/person/wj/reapply",
    "SS": "/apply/app/login/person/ss/reapply",
    "SSZZZ": "/apply/app/login/person/sszzz/reapply",
    "RC": "/apply/app/increment/person/rc/apply",
    "RCYYK": "/apply/app/increment/person/rcyyk/apply",
    "GATJZZ": "/apply/app/increment/person/gatzzz/apply",
}
# manage 页 h1 括号里的身份名称 -> 身份类型
DEFAULT_TYPE_TITLES = {
    "本市户籍人员": "BSHJ",
    "非本市户籍人员或持有深圳市有效居住证": "ZZZ",
    "非本市户籍在深退休人员": "TX",
    "驻深部队（含武装警察部队）现役军人": "JJ",
    "港澳地区居民": "GA",
    "台湾地区居民": "TW",
    "华侨": "HQ",
    "外国人": "WJ",
    "深汕特别合作区户籍居民": "SS",
    "持深汕特别合作区有效居住证的非深汕户籍人员": "SSZZZ",
    "高层次人才（鹏城优才卡金卡、银卡、白金卡持有人）": "RC",
    "广东省人才优粤卡（A卡或B卡持有人）": "RCYYK",
    "港澳台居民居住证": "GATJZZ",
}


class LoginOutcome(str, Enum):
    SUCCESS = "success"
    CAPTCHA_WRONG = "captcha_wrong"
    BAD_CREDENTIALS = "bad_credentials"
    RATE_LIMITED = "rate_limited"
    UNKNOWN = "unknown"


@dataclass
class LoginResult:
    outcome: LoginOutcome
    message: str = ""


@dataclass
class Prefill:
    name: str
    male: str
    year: str
    month: str
    day: str
    idCode: str
    driverIdType: str
    driverIdCode: str
    driverId: str
    localDriverId: str
    noCar: str
    email: str
    address: str
    postCode: str
    tel: str
    carType: list[str]
    personType: str
    idType: str

    @property
    def birthday(self) -> str:
        return f"{self.year}-{self.month}-{self.day}"


@dataclass
class ManageInfo:
    code: str | None = None
    status: str | None = None
    title: str | None = None
    fields: dict[str, str] = field(default_factory=dict)
    indicators: list[dict[str, str]] = field(default_factory=list)
    can_cancel: bool = False


def _norm(text: str) -> str:
    return re.sub(r"[\s\u00a0]+", " ", text or "").strip()


def _label_key(text: str) -> str:
    return re.sub(r"[\s\u00a0]+", "", text or "").rstrip("：:")


def _decode_message(location: str) -> str:
    """门户跳转 `?message=<base64>`。站点把 `+` 原样放进 Location, 不能按表单规则解码成空格。"""
    m = re.search(r"[?&]message=([^&#]*)", location or "")
    raw = m.group(1) if m else ""
    if not raw:
        return ""
    try:
        return base64.b64decode(unquote(raw)).decode("utf-8", "replace").strip()
    except Exception:
        return raw


def parse_login(status_code: int, location: str | None) -> LoginResult:
    """登录接口永远 302: 跳 manage 即成功, 跳门户带 message 即失败。"""
    if location and location.rstrip("/").endswith(MANAGE_PATH_SUFFIX):
        return LoginResult(LoginOutcome.SUCCESS)
    msg = _decode_message(location)
    if not msg:
        return LoginResult(LoginOutcome.UNKNOWN, f"HTTP {status_code}, 未跳转到管理页")
    if "验证码" in msg:
        return LoginResult(LoginOutcome.CAPTCHA_WRONG, msg)
    if "禁止登录" in msg:
        return LoginResult(LoginOutcome.RATE_LIMITED, msg)
    if "密码" in msg or "不匹配" in msg:
        return LoginResult(LoginOutcome.BAD_CREDENTIALS, msg)
    return LoginResult(LoginOutcome.UNKNOWN, msg)


def decode_taiji_note(headers) -> str | None:
    """取消/重提成功时响应头 `taiji_note` 是 base64 文案。"""
    for k, v in (headers or {}).items():
        if str(k).lower() == "taiji_note" and v:
            try:
                return base64.b64decode(v).decode("utf-8", "replace").strip()
            except Exception:
                return str(v)
    return None


# ---------- manage 页 ----------


def _value_after_label(span: Tag) -> str:
    """标签 span 之后的同级内容即取值, 遇到下一个蓝色标签为止。"""
    parts = []
    for sib in span.next_siblings:
        if isinstance(sib, Tag):
            if "blue" in (sib.get("class") or []):
                break
            parts.append(sib.get_text())
        else:
            parts.append(str(sib))
    return _norm("".join(parts))


def parse_manage(html: str) -> ManageInfo:
    soup = BeautifulSoup(html or "", "html.parser")
    info = ManageInfo()
    h1 = soup.find("h1")
    if h1 is not None:
        title = _norm(h1.get_text())
        m = re.search(r"[（(]([^（）()]+)[）)]\s*$", title)
        info.title = m.group(1).strip() if m else None

    state = soup.find("dl", class_="state")
    if state is not None:
        text = _norm(state.get_text())
        m = re.search(r"申请编码[：:]\s*(\d+)", text)
        info.code = m.group(1) if m else None
        m = re.search(r"申请状态[：:]\s*(.+)$", text)
        info.status = m.group(1).strip() if m else None

    for sp in soup.find_all("span", class_="blue"):
        key = _label_key(sp.get_text())
        if not key or key in info.fields:
            continue
        info.fields[key] = _value_after_label(sp)

    for dl in soup.find_all("dl", class_="case2"):
        for tr in dl.find_all("tr"):
            cells = [_norm(td.get_text()) for td in tr.find_all("td")]
            if len(cells) != 4 or cells[0] in ("指标编号", ""):
                continue
            info.indicators.append(
                {"code": cells[0], "date": cells[1], "status": cells[2], "action": cells[3]}
            )

    info.can_cancel = soup.find(id="cancleButton") is not None  # 站点自己的拼写
    return info


# ---------- 重提表单预填 ----------


def _js_val(html: str, selector: str, default: str | None = None) -> str | None:
    m = re.search(re.escape(f'$("{selector}").val(') + r"'([^']*)'\)", html)
    return m.group(1) if m else default


def _js_checked(html: str, name: str, default: str | None = None) -> str | None:
    pat = r"""\$\("input\[name='%s'\]\[value='([^']*)'\]"\)\.attr\("checked",\s*true\)""" % re.escape(name)
    m = re.search(pat, html)
    return m.group(1) if m else default


def _hidden(html: str, name: str) -> str | None:
    m = re.search(r'<input[^>]*name="' + re.escape(name) + r'"[^>]*value="([^"]*)"', html)
    return m.group(1) if m else None


def parse_prefill(html: str) -> Prefill:
    """表单页用内联 JS 回填个人信息, 这里原样读取; 缺关键字段视为未登录/页面异常。"""
    name = _js_val(html, "#name")
    id_code = _js_val(html, "#idCode")
    if not name or not id_code:
        raise ValueError("重提表单页不含预填信息(可能未登录或页面结构已变)")
    car = re.search(r'var carTypeStr="([^"]*)"', html)
    car_type = [c for c in (car.group(1) if car else "").split(",") if c]
    person_type = _hidden(html, "personType") or ""
    id_type = _hidden(html, "idType") or ""
    return Prefill(
        name=name,
        male=_js_checked(html, "male") or "MALE",
        year=_js_val(html, "#year", ""),
        month=_js_val(html, "#month", ""),
        day=_js_val(html, "#day", ""),
        idCode=id_code,
        driverIdType=_js_checked(html, "driverIdType") or "A",
        driverIdCode=_js_val(html, "#driverIdCode", ""),
        driverId=_js_val(html, "#driverId", ""),
        localDriverId=_js_checked(html, "localDriverId") or "true",
        noCar=_js_checked(html, "noCar") or "true",
        email=_js_val(html, "#email", ""),
        address=_js_val(html, "#address", ""),
        postCode=_js_val(html, "#postCode", ""),
        tel=_js_val(html, "#tel", ""),
        carType=car_type,
        personType=person_type,
        idType=id_type,
    )


# ---------- 身份类型 ----------


def parse_intro(html: str) -> dict[str, str]:
    """说明页 JS 里 `if('ZZZ' == theValue){ ... window.location='...' }`, 解析成 类型 -> 路径。"""
    conds = [(m.start(), m.group(1)) for m in re.finditer(r"['\"](\w+)['\"]\s*==\s*theValue", html)]
    locs = [(m.start(), m.group(1)) for m in re.finditer(r"window\.location\s*=\s*'([^']+)'", html)]
    out: dict[str, str] = {}
    for i, (pos, code) in enumerate(conds):
        end = conds[i + 1][0] if i + 1 < len(conds) else len(html)
        path = next((p for lp, p in locs if pos < lp < end), None)
        if path and path.startswith("/apply/app/") and code not in out:
            out[code] = path
    return out


def person_type_from_title(intro_html: str, title: str | None) -> str | None:
    """manage 页标题括号里的身份名称 -> 身份类型; 优先用说明页实时文案, 否则用内置表。"""
    if not title:
        return None
    want = re.sub(r"\s+", "", title)
    html = re.sub(r"<!--.*?-->", "", intro_html or "", flags=re.S)
    for m in re.finditer(r'<input[^>]*name="personType"[^>]*value="(\w+)"[^>]*/?>\s*([^<\n]*)', html):
        text = re.sub(r"\s+", "", m.group(2))
        if text == want:
            return m.group(1)
    return DEFAULT_TYPE_TITLES.get(want)


# ---------- POST 载荷 ----------


def build_reapply_fields(
    pf: Prefill,
    *,
    reg_type: str,
    sequence_code: str,
    has_ss: bool = True,
    overrides: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """按 HAR 的字段顺序生成重提 POST; overrides 只允许改用户可在表单编辑的项。"""
    if reg_type not in VALID_REG_TYPES:
        raise ValueError(f"非法的申请类型 regType={reg_type!r}")
    o = {k: v for k, v in (overrides or {}).items() if v is not None}
    get = lambda k, d: str(o.get(k, d))  # noqa: E731
    return [
        ("birthday", get("birthday", pf.birthday)),
        ("personType", pf.personType),
        ("idType", pf.idType),
        ("name", get("name", pf.name)),
        ("regType", reg_type),
        ("male", get("male", pf.male)),
        ("idCode", get("idCode", pf.idCode)),
        ("year", pf.year),
        ("month", pf.month),
        ("day", pf.day),
        ("driverIdType", pf.driverIdType),
        ("driverIdCode", pf.driverIdCode),
        ("driverId", pf.driverId),
        ("carType", ",".join(pf.carType)),
        ("localDriverId", pf.localDriverId),
        ("noCar", pf.noCar),
        ("hasSs", "true" if has_ss else "false"),
        ("email", get("email", pf.email)),
        ("address", get("address", pf.address)),
        ("postCode", get("postCode", pf.postCode)),
        ("tel", get("tel", pf.tel)),
        ("sequenceCode", sequence_code),
    ]
