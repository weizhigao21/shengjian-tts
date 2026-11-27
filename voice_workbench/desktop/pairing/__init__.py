"""主仆模式：一个窗口，两种角色。

`handoff` 搬资产（一次性），`dispatch` 搬活（可反复）。这两件事原本挤在
「设置 → 常规 → 设备间复制」同一张卡片里，还夹着一个「作为从机」按钮，
于是「我要发资产」和「我要派任务」被画成了同一排控件。
"""
from __future__ import annotations

__all__ = ["PairingWindow", "MasterPanel", "ReceivePanel"]

from .window import PairingWindow


def __getattr__(name):
    # 重面板按需导入：只打开主界面的人不必为「主仆模式」付 Qt 组件的导入成本。
    if name == "MasterPanel":
        from .master import MasterPanel
        return MasterPanel
    if name == "ReceivePanel":
        from .receive import ReceivePanel
        return ReceivePanel
    raise AttributeError(name)
