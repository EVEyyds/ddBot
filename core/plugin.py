"""插件接口与事件派发 — 扩展性的核心。

核心只做管道:DanmakuClient 把 B 站事件归一化为 Event,PluginManager
分发给所有插件;插件想发弹幕只能通过 event.reply(),内部走 OutboundQueue,
全站限流唯一入口。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol


@dataclass
class Event:
    """归一化后的弹幕间事件。"""

    type: str                  # "danmaku" | "gift" | "guard" | ... (后期扩展)
    uid: int                   # 发送者 uid(@回复/冷却都靠它)
    uname: str                 # 发送者昵称(喂给 AI 做身份标注)
    text: str                  # 弹幕文本;非弹幕事件为 ""
    raw: dict = field(default_factory=dict)   # B 站原始数据(调试用)
    ts: float = 0.0
    at_bot: bool = False       # 弹幕 @ 了机器人账号(等效关键词触发)
    #: 弹幕"回复"的对象 uid(B 站 reply 功能);0=非回复,-1=是回复但解析不出对象
    reply_to_uid: int = 0

    async def reply(self, text: str) -> None:
        """插件发弹幕的唯一入口 → OutboundQueue(由 Bot 装配时注入)。"""
        if self._reply is None:
            raise RuntimeError("Event.reply 未装配(OutboundQueue 未注入)")
        await self._reply(text, self.uid)

    #: 装配时由 Bot 注入,插件不感知
    _reply: Optional[Callable[[str, int], Awaitable[None]]] = None


class Plugin(Protocol):
    """插件协议。实现一个类 + 在 plugins/__init__.py 注册即可接入。"""

    name: str

    async def on_event(self, event: Event) -> None: ...
    async def on_start(self) -> None: ...
    async def on_stop(self) -> None: ...


class PluginManager:
    """事件派发器:单插件异常被捕获记日志,不影响其他插件和主流程。"""

    def __init__(self, logger: Optional[logging.Logger] = None) -> None:
        self._plugins: list[Any] = []
        self._log = logger or logging.getLogger("ddbot.plugins")

    def register(self, plugin: Any) -> None:
        self._plugins.append(plugin)
        self._log.info("插件已注册: %s", plugin.name)

    async def dispatch(self, event: Event) -> None:
        for plugin in self._plugins:
            try:
                await plugin.on_event(event)
            except Exception as exc:  # noqa: BLE001 — 插件错误不拖垮主流程
                self._log.error(
                    "插件 %s 处理事件异常: %r", plugin.name, exc, exc_info=True)

    async def start_all(self) -> None:
        for plugin in self._plugins:
            try:
                await plugin.on_start()
            except Exception as exc:  # noqa: BLE001
                self._log.error("插件 %s on_start 异常: %r", plugin.name, exc)

    async def stop_all(self) -> None:
        for plugin in self._plugins:
            try:
                await plugin.on_stop()
            except Exception as exc:  # noqa: BLE001
                self._log.error("插件 %s on_stop 异常: %r", plugin.name, exc)
