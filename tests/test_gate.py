"""安全闸: 只有「申请/指标已失效」才允许取消重提; 看不懂的状态一律拦截并告警。"""
import pytest

from app.tasks.gate import Action, decide
from app.xqctk.parsers import parse_manage
from tests.test_parsers import FIX

BEFORE = (FIX / "manage_before.html").read_text(encoding="utf-8")
AFTER = (FIX / "manage_after.html").read_text(encoding="utf-8")


def _info(status, indicators=None, can_cancel=True, code="1"):
    from app.xqctk.parsers import ManageInfo

    return ManageInfo(code=code, status=status, title="非本市户籍人员或持有深圳市有效居住证",
                      indicators=indicators or [], can_cancel=can_cancel)


@pytest.mark.parametrize("status", ["指标失效", "申请失效", "审核不通过", "已取消", "申请已过期"])
def test_lapsed_states_allow_reapply(status):
    d = decide(_info(status))
    assert d.action is Action.REAPPLY
    assert status in d.reason


def test_real_expired_page_allows_reapply():
    d = decide(parse_manage(BEFORE))
    assert d.action is Action.REAPPLY


@pytest.mark.parametrize("status", [
    "新申请，审核结果将于2027年01月23日公布。", "审核中", "审核通过", "已中签", "指标有效", "待使用",
    "已获得指标", "摇号中", "竞价成交，待付款",
])
def test_live_states_skip(status):
    d = decide(_info(status))
    assert d.action is Action.SKIP
    assert "不操作" in d.reason


def test_real_new_application_page_skips():
    d = decide(parse_manage(AFTER))
    assert d.action is Action.SKIP


def test_unknown_status_is_blocked():
    d = decide(_info("系统维护中，请稍后"))
    assert d.action is Action.BLOCK
    assert "无法识别" in d.reason


def test_live_indicator_blocks_even_if_status_says_expired():
    d = decide(_info("指标失效", indicators=[{"code": "1", "date": "2026-01-01", "status": "有效", "action": ""}]))
    assert d.action is Action.BLOCK
    assert "指标" in d.reason


def test_expired_indicator_does_not_block():
    d = decide(_info("指标失效", indicators=[{"code": "1", "date": "2025-09-25", "status": "已过期", "action": ""}]))
    assert d.action is Action.REAPPLY


def test_missing_status_is_blocked():
    d = decide(_info(None))
    assert d.action is Action.BLOCK


def test_reapply_without_cancel_button_only_skips_cancel():
    # 已取消/无申请时页面可能没有取消按钮: 仍可直接重提, 决策里标记 cancel=False
    d = decide(_info("已取消", can_cancel=False))
    assert d.action is Action.REAPPLY and d.cancel is False
    d2 = decide(parse_manage(BEFORE))
    assert d2.cancel is True
