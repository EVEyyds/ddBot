"""盲盒查询插件 —— 用户发送"今日盲盒"等指令后播报盲盒盈亏。

触发:弹幕内容完全匹配独立指令:
- 今日盲盒 / 昨日盲盒 / 前天盲盒
- 本月盲盒 / x月盲盒(如"3月盲盒")
- 今年盲盒 / 去年盲盒

行为:
- 普通用户 → 播报该用户的盲盒数量与盈亏
- 主播(房间主) → 播报整个直播间的盲盒数量与盈亏
- 单用户查询冷却防刷屏(默认 10 秒)
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Optional

from core.outbound import OutboundMessage
from core.plugin import Event

logger = logging.getLogger("ddbot.plugins.blindbox_query")

#: 指令完全匹配表(独立弹幕,只匹配整句)
_QUERY = [
    (re.compile(r"^(今日盲盒|今天盲盒)$"), "today", "今日"),
    (re.compile(r"^(昨日盲盒|昨天盲盒)$"), "yesterday", "昨日"),
    (re.compile(r"^前天盲盒$"), "day_before", "前天"),
    (re.compile(r"^(本月盲盒|这个月盲盒)$"), "month", "本月"),
    (re.compile(r"^(\d{1,2})月盲盒$"), "month_n", None),  # month 从 group(1) 提取
    (re.compile(r"^今年盲盒$"), "year", "今年"),
    (re.compile(r"^去年盲盒$"), "last_year", "去年"),
]


class BlindboxQueryPlugin:
    name = "blindbox_query"

    def __init__(self, cfg, store, outbound) -> None:
        self._cfg = cfg
        self._store = store
        self._outbound = outbound
        self._owner_uid: int = 0          # 房间主播 uid
        self._last_query: dict[int, float] = {}  # uid → monotonic,查询冷却

    # ── 生命周期 ──────────────────────────────────────

    async def on_start(self) -> None:
        try:
            from bilibili_api import live
            room = live.LiveRoom(room_display_id=self._cfg.bot.room_id)
            info = await room.get_room_info()
            self._owner_uid = int(info.get("room_info", {}).get("uid", 0))
            if self._owner_uid:
                logger.info("盲盒查询:房间主播 uid=%s", self._owner_uid)
            else:
                logger.warning("盲盒查询:未取到主播 uid,主播判定将失效")
        except Exception as exc:  # noqa: BLE001
            logger.warning("盲盒查询:获取主播信息失败 %r,主播判定将失效", exc)

    async def on_stop(self) -> None:
        pass

    # ── 事件路由 ──────────────────────────────────────

    async def on_event(self, event: Event) -> None:
        if event.type != "danmaku" or not event.text:
            return
        gcfg = self._cfg.gift_stats
        if not gcfg.blindbox_query_enabled:
            return

        text = event.text.strip()
        scope_key, label, month = _match(text)
        if scope_key is None:
            return

        # 冷却:每用户 N 秒内只响应一次查询
        cooldown = gcfg.blindbox_query_cooldown_seconds
        if cooldown > 0:
            now_m = time.monotonic()
            last = self._last_query.get(event.uid, 0)
            if now_m - last < cooldown:
                return
            self._last_query[event.uid] = now_m
            if len(self._last_query) > 500:   # 防内存膨胀
                cutoff = now_m - cooldown * 2
                for k in list(self._last_query):
                    if self._last_query[k] < cutoff:
                        self._last_query.pop(k, None)

        # 主播(=房间主)发指令 → 查全屋;否则只查本人
        is_owner = self._owner_uid > 0 and event.uid == self._owner_uid
        query_uid = 0 if is_owner else event.uid

        stats = self._store.blindbox_stats(scope_key, uid=query_uid, month=month)
        reply_text = _format(label, stats["count"], stats["profit"], is_owner)
        logger.info("[盲盒查询] uid=%s scope=%s → count=%s profit=%s → %s",
                    event.uid, scope_key, stats["count"], stats["profit"], reply_text)

        self._outbound.put(OutboundMessage(
            text=reply_text,
            reply_uid=event.uid,    # @ 发送者
            source="blindbox_query",
        ))


# ── 解析────────────────────────────────────────────────

def _match(text: str) -> tuple[Optional[str], str, Optional[int]]:
    """匹配指令,返回 (scope_key, display_label, month_or_None);未命中返回 (None, "", None)。"""
    for rx, scope_key, label in _QUERY:
        m = rx.match(text)
        if m is None:
            continue
        if scope_key == "month_n":
            month = int(m.group(1))
            return scope_key, f"{month}月", month
        return scope_key, label, None
    return None, "", None


def _format(label: str, count: int, profit: float, is_owner: bool) -> str:
    """拼播报文案(无【】无句号、≤20 字)。"""
    if count == 0:
        return f"{label}没有盲盒记录"
    sign = "赚" if profit >= 0 else "亏"
    prefix = "本房间" if is_owner else ""
    return f"{prefix}{label}盲盒x{count} {sign}{abs(profit):.1f}元"