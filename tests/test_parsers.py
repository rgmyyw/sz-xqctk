"""站点页面与响应解析: 登录跳转、manage 页、重提表单预填、身份类型入口、POST 载荷。"""
import json
from pathlib import Path

import pytest

from app.xqctk.parsers import (
    LoginOutcome,
    build_reapply_fields,
    decode_taiji_note,
    parse_intro,
    parse_login,
    parse_manage,
    parse_prefill,
    person_type_from_title,
)

FIX = Path(__file__).parent / "fixtures"
MANAGE_OK = "https://apply.jtys.sz.gov.cn/apply//app/login/person/manage"
PORTAL = "http://xqctk.jtys.sz.gov.cn/"


def _msg(text: str) -> str:
    import base64

    return PORTAL + "?message=" + base64.b64encode(text.encode()).decode()


# ---------- 登录跳转 ----------


@pytest.mark.parametrize(
    "location, outcome, message",
    [
        (MANAGE_OK, LoginOutcome.SUCCESS, ""),
        (_msg("验证码不正确"), LoginOutcome.CAPTCHA_WRONG, "验证码不正确"),
        (_msg("用户名与密码不匹配"), LoginOutcome.BAD_CREDENTIALS, "用户名与密码不匹配"),
        (_msg("登录失败次数超过10次，5分钟内禁止登录"), LoginOutcome.RATE_LIMITED, "登录失败次数超过10次，5分钟内禁止登录"),
    ],
)
def test_parse_login(location, outcome, message):
    res = parse_login(302, location)
    assert res.outcome is outcome
    assert res.message == message


def test_parse_login_unexpected_redirect_is_unknown():
    res = parse_login(302, "https://xqctk.jtys.sz.gov.cn/?message=%%not-base64%%")
    assert res.outcome is LoginOutcome.UNKNOWN
    assert "%%not-base64%%" in res.message or res.message


def test_parse_login_without_redirect_is_unknown():
    res = parse_login(200, None)
    assert res.outcome is LoginOutcome.UNKNOWN


def test_decode_taiji_note():
    import base64

    headers = {"taiji_note": base64.b64encode("取消申请成功".encode()).decode(), "Other": "x"}
    assert decode_taiji_note(headers) == "取消申请成功"
    assert decode_taiji_note({}) is None
    assert decode_taiji_note({"TAIJI_NOTE": base64.b64encode("申请成功".encode()).decode()}) == "申请成功"


# ---------- manage 页 ----------


def test_parse_manage_before_cancel():
    info = parse_manage((FIX / "manage_before.html").read_text(encoding="utf-8"))
    assert info.code == "1000000000001"
    assert info.status == "指标失效"
    assert info.title == "非本市户籍人员或持有深圳市有效居住证"
    assert info.can_cancel is True
    assert info.fields["申请人姓名"] == "*丰"
    assert info.fields["性别"] == "男"
    assert info.fields["出生日期"] == "1990 年 01 月 01 日"
    assert info.fields["证件号码"] == "**************4431"
    assert info.fields["申请类型"] == "纯电动小汽车"
    assert info.fields["申请日期"] == "2025年09月18日"
    assert info.fields["本人名下在本市登记的小汽车"] == "没有车或仅有一辆车"
    assert info.fields["机动车驾驶证档案编号"] == "110109012345"
    assert info.fields["准驾车型"] == "小型自动挡汽车(C2)"
    assert info.fields["手机号码"] == "138****8000"
    assert info.fields["电子邮箱"] == "*********@qq.com"
    assert info.fields["在深居住地址"] == "北京市朝阳区***"
    assert info.fields["邮编"] == "200000"
    assert list(info.fields)[0] == "申请人姓名"
    assert info.indicators == [{"code": "1000000000001", "date": "2025-09-25", "status": "已过期", "action": ""}]


def test_parse_manage_after_reapply():
    info = parse_manage((FIX / "manage_after.html").read_text(encoding="utf-8"))
    assert info.code == "7430107692072"
    assert info.status == "新申请，审核结果将于2027年01月23日公布。"
    assert info.fields["申请类型"] == "普通小汽车摇号"
    assert info.fields["本人名下是否有在本市登记的小汽车"] == "没有车"
    assert info.fields["最近连续两年以上在本市缴纳(含补缴)基本医疗保险"] == "是"
    assert info.indicators == []
    assert info.can_cancel is True


def test_parse_manage_without_cancel_button():
    html = (FIX / "manage_before.html").read_text(encoding="utf-8").replace('id="cancleButton"', 'id="x"')
    assert parse_manage(html).can_cancel is False


def test_parse_manage_redirected_to_portal_is_empty():
    info = parse_manage("<html><body>请先登录</body></html>")
    assert info.code is None and info.status is None and info.title is None
    assert info.fields == {} and info.indicators == [] and info.can_cancel is False


# ---------- 重提表单预填 ----------


def test_parse_prefill():
    pf = parse_prefill((FIX / "reapply_form.html").read_text(encoding="utf-8"))
    assert pf.name == "张三丰"
    assert pf.male == "MALE"
    assert (pf.year, pf.month, pf.day) == ("1990", "01", "01")
    assert pf.idCode == "110101199001011234"
    assert pf.driverIdType == "A"
    assert pf.driverIdCode == "110101199001011234"
    assert pf.driverId == "110109012345"
    assert pf.localDriverId == "true"
    assert pf.noCar == "true"
    assert pf.email == "test001@example.com"
    assert pf.address == "北京市朝阳区测试路1号2单元303"
    assert pf.postCode == "200000"
    assert pf.tel == ""
    assert pf.carType == ["C2"]
    assert pf.personType == "ZZZ"
    assert pf.idType == "JMSFZ"


def test_parse_prefill_multiple_car_types():
    html = (FIX / "reapply_form.html").read_text(encoding="utf-8").replace('var carTypeStr="C2"', 'var carTypeStr="C1,C2"')
    assert parse_prefill(html).carType == ["C1", "C2"]


def test_parse_prefill_rejects_page_without_data():
    with pytest.raises(ValueError):
        parse_prefill("<html><body>请先登录</body></html>")


# ---------- 身份类型入口 ----------


def test_parse_intro_maps_type_to_reapply_path():
    m = parse_intro((FIX / "reapply_intro.html").read_text(encoding="utf-8"))
    assert m["ZZZ"] == "/apply/app/login/person/zzz/reapply"
    assert m["BSHJ"] == "/apply/app/login/person/bshj/reapply"
    assert m["GATJZZ"] == "/apply/app/increment/person/gatzzz/apply"
    assert len(m) >= 13


def test_person_type_from_title():
    intro = (FIX / "reapply_intro.html").read_text(encoding="utf-8")
    assert person_type_from_title(intro, "非本市户籍人员或持有深圳市有效居住证") == "ZZZ"
    assert person_type_from_title(intro, "本市户籍人员") == "BSHJ"
    assert person_type_from_title(intro, "深汕特别合作区户籍居民") == "SS"
    assert person_type_from_title("", "非本市户籍人员或持有深圳市有效居住证") == "ZZZ"
    assert person_type_from_title("", "本市户籍人员") == "BSHJ"
    assert person_type_from_title("", "某种不存在的身份") is None


# ---------- POST 载荷 ----------


def test_build_reapply_fields_matches_har_order():
    pf = parse_prefill((FIX / "reapply_form.html").read_text(encoding="utf-8"))
    fields = build_reapply_fields(
        pf, reg_type="PTC", sequence_code="1234",
        overrides={"address": "上海市浦东新区示例街8号", "postCode": "200001"},
    )
    expected = [tuple(x) for x in json.loads((FIX / "reapply_post_fields.json").read_text(encoding="utf-8"))]
    assert fields == expected


def test_build_reapply_fields_defaults():
    pf = parse_prefill((FIX / "reapply_form.html").read_text(encoding="utf-8"))
    d = dict(build_reapply_fields(pf, reg_type="CDD", sequence_code="0000"))
    assert d["birthday"] == "1990-01-01"
    assert d["regType"] == "CDD"
    assert d["hasSs"] == "true"
    assert d["address"] == "北京市朝阳区测试路1号2单元303"
    assert d["postCode"] == "200000"
    assert d["sequenceCode"] == "0000"


def test_build_reapply_fields_rejects_bad_reg_type():
    pf = parse_prefill((FIX / "reapply_form.html").read_text(encoding="utf-8"))
    with pytest.raises(ValueError):
        build_reapply_fields(pf, reg_type="XXX", sequence_code="1234")
