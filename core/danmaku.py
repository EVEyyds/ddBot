"""弹幕连接客户端 — 连接、事件归一化、断线重连。

基于 bilibili-api-python 的 LiveDanmaku(库自带 5 次重试),外面再包一层
监督循环:连接任务意外退出时按指数退避(2s→4s→…→60s 上限)重建连接;
主动 stop() 不触发重连。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Awaitable, Callable, Optional

from bilibili_api import Credential, live

from core.plugin import Event

logger = logging.getLogger("ddbot.danmaku")

#: 重连退避参数(秒)
RECONNECT_MIN = 2.0
RECONNECT_MAX = 60.0


def _parse_danmaku(event: dict) -> Optional[tuple[int, str, str]]:
    """从 DANMU_MSG 原始数据里取 (uid, uname, text)。解析失败返回 None。

    结构:B 站把有效载荷放在 info 列表里,info[1] 是文本,info[2] 是
    [uid, uname, 管理员标记, …]。参考 Ayabot 同款解析(经大量用户验证)。
    """
    data = event.get("data", {})
    info = data.get("info") if isinstance(data, dict) else None
    if not isinstance(info, list) or len(info) < 3:
        return None
    text = str(info[1]) if len(info) > 1 else ""
    user_info = info[2]
    if not isinstance(user_info, list) or not user_info:
        return None
    try:
        uid = int(user_info[0])
    except (TypeError, ValueError):
        return None
    uname = str(user_info[1]) if len(user_info) > 1 else ""
    return uid, uname, text.strip()


def _reply_to_uid(event: dict) -> int:
    """弹幕"回复"了某条消息时,取被回复者的 uid。

    真实报文结构(2026-12 抓包验证,房间 23878190 回复弹幕):
    - 回复关系在 info[0][15].extra(JSON 串)里:
      extra.reply_mid = 被回复者 uid(int,可能是超 2^31 的大数),
      extra.reply_uname = 被回复者昵称,extra.show_reply = true
    - info[3] 是空列表 [](旧版回复结构,现在没有数据)
    - info[9] 是 {"ct","ts"},与回复无关

    取不到返回 0(不是回复)。
    """
    data = event.get("data", {})
    info = data.get("info") if isinstance(data, dict) else None
    if not isinstance(info, list) or not info:
        return 0

    # 主路径:info[0][15].extra(JSON 串)里的 reply_mid / reply_uinfo.uid
    head = info[0]
    if isinstance(head, list) and len(head) > 15:
        extra_raw = head[15]
        if isinstance(extra_raw, dict):
            extra_raw = extra_raw.get("extra")
        if isinstance(extra_raw, str):
            try:
                extra_raw = json.loads(extra_raw)
            except (ValueError, TypeError):
                extra_raw = None
        if isinstance(extra_raw, dict):
            for key in ("reply_mid", "reply_uid"):
                try:
                    ru = int(extra_raw.get(key) or 0)
                except (TypeError, ValueError):
                    ru = 0
                if ru > 0:
                    return ru
            # 兜底:reply_uinfo.uid
            uinfo = extra_raw.get("reply_uinfo")
            if isinstance(uinfo, dict):
                try:
                    ru = int(uinfo.get("uid") or 0)
                except (TypeError, ValueError):
                    ru = 0
                if ru > 0:
                    return ru

    # 旧版兼容:info[3] = [mid, uname, uid, ...](部分老客户端仍是此结构)
    if len(info) > 3:
        reply_info = info[3]
        if isinstance(reply_info, list) and len(reply_info) >= 3:
            try:
                ru = int(reply_info[2])
            except (TypeError, ValueError):
                ru = 0
            if ru > 0:
                return ru

    # 旧版兼容:info[9] JSON 串
    if len(info) > 9:
        extra = info[9]
        if isinstance(extra, str):
            try:
                extra = json.loads(extra)
            except (ValueError, TypeError):
                extra = None
        if isinstance(extra, dict):
            for key in ("reply_mid", "reply_uid"):
                try:
                    ru = int(extra.get(key) or 0)
                except (TypeError, ValueError):
                    ru = 0
                if ru > 0:
                    return ru
    return 0


class DanmakuClient:
    """连接指定直播间,把弹幕归一化后回调 on_event。"""

    def __init__(
        self,
        room_id: int,
        credential: Credential,
        on_event: Callable[[Event], Awaitable[None]],
        status=None,   # state.BotStatus,可选(单测可不传)
    ) -> None:
        self._room_id = room_id
        self._credential = credential
        self._on_event = on_event
        self._status = status
        self._danmaku: Optional[live.LiveDanmaku] = None
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        self._backoff = RECONNECT_MIN

    @property
    def connected(self) -> bool:
        return (
            self._danmaku is not None
            and self._danmaku.get_status() == 2   # STATUS_ESTABLISHED
        )

    async def start(self) -> None:
        self._stopping = False
        self._task = asyncio.create_task(self._supervise(), name="danmaku-supervise")

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        await self._disconnect()
        logger.info("弹幕连接已停止")

    # ── 内部 ─────────────────────────────────────────────

    async def _supervise(self) -> None:
        """连接监督:断线自动按退避重连,成功后重置退避。"""
        while not self._stopping:
            try:
                await self._connect_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("弹幕连接异常退出: %r", exc)
            if self._stopping:
                break
            logger.info("%.0f 秒后重连直播间 %s", self._backoff, self._room_id)
            try:
                await asyncio.sleep(self._backoff)
            except asyncio.CancelledError:
                raise
            self._backoff = min(self._backoff * 2, RECONNECT_MAX)

    async def _connect_once(self) -> None:
        danmaku = live.LiveDanmaku(
            room_display_id=self._room_id,
            credential=self._credential,
        )

        @danmaku.on("DANMU_MSG")
        async def _on_danmu(event: dict) -> None:
            parsed = _parse_danmaku(event)
            if parsed is None:
                logger.debug("无法解析的弹幕事件: %s", str(event)[:200])
                return
            uid, uname, text = parsed
            await self._on_event(Event(
                type="danmaku", uid=uid, uname=uname, text=text,
                raw=event, ts=time.time(),
                reply_to_uid=_reply_to_uid(event),
            ))

        # ── 礼物/上舰/SC(v0.2 礼物统计)────────────────────
        # COMBO_SEND 是连击汇总(无明细),明细已在 SEND_GIFT 逐条计过,不监听
        # SEND_GIFT_V2/UNIVERSAL_EVENT_GIFT(_V2) 是 2026-07 起灰度的新协议
        # (protobuf 编码),不监听它们礼物统计就是 0(踩坑实录见 core/gift_v2.py)
        @danmaku.on("SEND_GIFT")
        async def _on_gift(event: dict) -> None:
            await self._on_event(Event(
                type="gift", uid=0, uname="", text="",
                raw=event, ts=time.time(),
            ))

        @danmaku.on("SEND_GIFT_V2")
        async def _on_gift_v2(event: dict) -> None:
            await self._on_event(Event(
                type="gift_v2", uid=0, uname="", text="",
                raw=event, ts=time.time(),
            ))

        @danmaku.on("UNIVERSAL_EVENT_GIFT")
        async def _on_ueg(event: dict) -> None:
            await self._on_event(Event(
                type="gift", uid=0, uname="", text="",
                raw=event, ts=time.time(),
            ))

        @danmaku.on("UNIVERSAL_EVENT_GIFT_V2")
        async def _on_ueg_v2(event: dict) -> None:
            await self._on_event(Event(
                type="gift_v2", uid=0, uname="", text="",
                raw=event, ts=time.time(),
            ))

        @danmaku.on("GUARD_BUY")
        async def _on_guard(event: dict) -> None:
            await self._on_event(Event(
                type="guard", uid=0, uname="", text="",
                raw=event, ts=time.time(),
            ))

        @danmaku.on("SUPER_CHAT_MESSAGE")
        async def _on_sc(event: dict) -> None:
            await self._on_event(Event(
                type="sc", uid=0, uname="", text="",
                raw=event, ts=time.time(),
            ))

        # ── 进房欢迎(v0.2)────────────────────────────────
        # INTERACT_WORD_V2 是主事件(pb_decoded.privilege_type 区分大航海);
        # WELCOME_GUARD 是兜底(大航海用户进房必推,有时比 V2 更准时)
        @danmaku.on("INTERACT_WORD_V2")
        async def _on_enter(event: dict) -> None:
            await self._on_event(Event(
                type="enter", uid=0, uname="", text="",
                raw=event, ts=time.time(),
            ))

        @danmaku.on("WELCOME_GUARD")
        async def _on_welcome_guard(event: dict) -> None:
            await self._on_event(Event(
                type="enter_guard", uid=0, uname="", text="",
                raw=event, ts=time.time(),
            ))

        # ── PK(v0.2)──────────────────────────────────────
        # PK 事件名多变(PK_BATTLE_PRE/START/START_NEW/PROCESS/SETTLE/
        # SETTLE_V2/END…),逐个注册不如通配:AsyncEvent 支持 __ALL__,
        # 这里只拦 PK_ 开头的,其余原样放行给已注册的处理器。
        # 注意:__ALL__ 的 kwargs = {"name": 事件名, "data": (原始dict,)}
        # ——data 是 tuple 包装(AsyncEvent.dispatch 里 args 是元组),
        # 必须取 [0];实测复现确认,list 只是抓包脚本转存后的形态。
        @danmaku.on("__ALL__")
        async def _on_pk_any(kwargs: dict) -> None:
            name = str(kwargs.get("name", ""))
            if not name.upper().startswith("PK_"):
                return
            payload = kwargs.get("data")
            if isinstance(payload, (tuple, list)) and payload:
                payload = payload[0]
            if not isinstance(payload, dict):
                return
            await self._on_event(Event(
                type="pk", uid=0, uname="", text=name,   # text 暂存事件名
                raw={"data": payload},   # 归一成 {"data": 原始dict} 与其他事件一致
                ts=time.time(),
            ))

        self._danmaku = danmaku
        logger.info("正在连接直播间 %s …", self._room_id)
        # 状态监视:connect() 会阻塞运行到断开为止,connected 与否必须由
        # 独立任务实时同步(否则状态永远停在"未连接")
        watcher = asyncio.create_task(
            self._watch_status(danmaku), name="danmaku-status-watch")
        try:
            await danmaku.connect()
        finally:
            watcher.cancel()
            self._set_status(False)
        # 走到这里 = connect() 返回了 = 连接已结束
        st = danmaku.get_status()
        if st == 2:
            return   # 主动 disconnect,正常退出
        raise ConnectionError(
            f"弹幕连接结束(状态 {st}): {danmaku.err_reason or '未知原因'}")

    async def _watch_status(self, danmaku) -> None:
        """轮询底层连接状态,同步到 BotStatus。"""
        reported_up = False
        while True:
            await asyncio.sleep(1.0)
            st = danmaku.get_status()
            if st == 2 and not reported_up:
                reported_up = True
                self._backoff = RECONNECT_MIN
                logger.info("弹幕连接已建立(房间 %s)", self._room_id)
                self._set_status(True)
            elif st in (4, 5) and reported_up:
                logger.warning("弹幕连接掉线(状态 %s)", st)
                self._set_status(False)
                return

    async def _disconnect(self) -> None:
        if self._danmaku is not None:
            try:
                if self._danmaku.get_status() == 2:
                    await self._danmaku.disconnect()
            except Exception as exc:  # noqa: BLE001
                logger.debug("disconnect 异常(忽略): %r", exc)
        self._danmaku = None
        self._set_status(False)

    def _set_status(self, connected: bool) -> None:
        if self._status is not None:
            self._status.connected = connected
