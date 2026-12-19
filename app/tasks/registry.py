"""能力注册表: 面板「能力」页与手动运行入口共用同一份定义。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Task:
    key: str
    name: str
    description: str
    destructive: bool = False  # 会改变官网上的申请状态


TASKS: dict[str, Task] = {
    "sync": Task(
        "sync", "同步申请状态",
        "登录官网读取管理页, 刷新个人信息、申请编码与申请状态; 只读, 不做任何修改。",
    ),
    "reapply": Task(
        "reapply", "取消并重新申请",
        "先同步; 申请状态已失效时取消当前申请并用原资料重新提交; 申请正常在途或状态无法识别时不操作。",
        destructive=True,
    ),
}


def get_task(key: str) -> Task:
    if key not in TASKS:
        raise ValueError(f"未知任务: {key}")
    return TASKS[key]
