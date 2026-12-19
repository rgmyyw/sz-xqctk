"""安全闸: 决定本月是否需要「取消 + 重新申请」。

- REAPPLY: 申请/指标已失效 (指标失效、审核不通过、申请过期...) -> 可以取消重提
- SKIP:    申请正常在途 (新申请、审核通过、已中签...)       -> 不操作
- BLOCK:   看不懂的状态, 或名下有未失效的指标                -> 不操作并告警, 绝不取消
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from ..xqctk.parsers import ManageInfo


class Action(str, Enum):
    REAPPLY = "reapply"
    SKIP = "skip"
    BLOCK = "block"


LAPSED = re.compile(r"失效|过期|不通过|未通过|已取消|作废|未申请")
LIVE = re.compile(r"新申请|审核中|审核通过|中签|指标有效|待使用|已获得|摇号|竞价|轮候")
DEAD_INDICATOR = re.compile(r"过期|失效|作废|已使用")


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str
    cancel: bool = True


def decide(info: ManageInfo) -> Decision:
    status = (info.status or "").strip()
    live = [i for i in info.indicators if not DEAD_INDICATOR.search(i.get("status", ""))]
    if live:
        st = "、".join(i.get("status", "") or "未知" for i in live)
        return Decision(Action.BLOCK, f"名下存在未失效的指标({st}), 不做取消重提")
    if not status:
        return Decision(Action.BLOCK, "页面未显示申请状态, 无法判断")
    if LAPSED.search(status) and not LIVE.search(status.replace("不通过", "")):
        return Decision(Action.REAPPLY, f"申请状态「{status}」已失效, 需要取消后重新申请", cancel=info.can_cancel)
    if LIVE.search(status):
        return Decision(Action.SKIP, f"申请状态「{status}」正常在途, 本月不操作")
    return Decision(Action.BLOCK, f"无法识别的申请状态「{status}」, 已拦截, 请人工确认")
