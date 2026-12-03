"""BotApp — 机器人运行时的装配与生命周期。

main.py 只负责启动 Web;机器人本体(弹幕连接/插件/发送队列)都在这里,
Web 改配置后可调用 restart() 平滑重建(room_id 变更、重新扫码后)。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable, Optional

from bilibili_api import Credential, live as bili_live

from config import AppConfig
from core.danmaku import DanmakuClient
from core.outbound import OutboundMessage, OutboundQueue
from core.plugin import Event, PluginManager
from plugins.ai_reply import AiReplyPlugin
from state import status
from storage import DanmakuStore

logger = logging.getLogger("ddbot.bot")


class BotApp:
    def __init__(self, config_path: str = "config.yaml",
                 on_stopped: Optional[Callable[[], None]] = None) -> None:
        self.config_path = config_path
        self.cfg: Optional[AppConfig] = None
        #: Web 保存配置后若发现 web 段变更,置 True 提示需重启整个程序
        self.program_restart_required = False

        self.store: Optional[DanmakuStore] = None
        self.outbound: Optional[OutboundQueue] = None
        self.manager: Optional[PluginManager] = None
        self.client: Optional[DanmakuClient] = None
        self._queue_task: Optional[asyncio.Task] = None
        self.bot_uid: int = 0
        self.bot_uname: str = ""    # 机器人账号昵称(识别弹幕里的 @机器人)
        self._running = False
        self._on_stopped = on_stopped   # 意外退出时通知 main(Web 可以提示)

    # ── 生命周期 ─────────────────────────────────────────

    async def start(self) -> None:
        cfg = self.cfg
        if cfg is None:
            raise RuntimeError("先调用 load_config()")

        from auth.credential import resolve_active_credential
        credential, used_uid = resolve_active_credential(cfg, self.config_path)
        if credential is None:
            raise RuntimeError("未找到有效凭据,请先扫码登录")
        try:
            self.bot_uid = int(credential.dedeuserid or 0)
        except (TypeError, ValueError):
            self.bot_uid = 0
        if self.bot_uid:
            logger.info("bot 账号 UID: %s(账号 %s,自己的弹幕将不触发回复)",
                        self.bot_uid, used_uid or "?")
            # 拿机器人昵称:弹幕 @机器人昵称 时等效关键词触发
            try:
                from bilibili_api import user as bili_user
                u = bili_user.User(self.bot_uid, credential=credential)
                info = await u.get_user_info()
                self.bot_uname = str(info.get("name", ""))[:30]
                logger.info("bot 账号昵称: %s(弹幕 @此昵称 也会触发回复)", self.bot_uname)
            except Exception as exc:  # noqa: BLE001 — 拿不到昵称只影响 @触发
                logger.warning("获取 bot 昵称失败(弹幕 @机器人 将不触发回复): %r", exc)
                self.bot_uname = ""

        self.store = DanmakuStore(room_id=cfg.bot.room_id)
        removed = self.store.cleanup()
        if removed:
            logger.info("已清理 %s 条过期弹幕记录", removed)

        live_room = bili_live.LiveRoom(
            room_display_id=cfg.bot.room_id, credential=credential)
        self.outbound = OutboundQueue(live_room, cfg.outbound, status)
        self.outbound.attach_reply_config(cfg.reply)

        self.manager = PluginManager(logger)
        from core.gift_cache import GiftPriceCache
        self._price_cache = GiftPriceCache()
        from plugins.ai_reply import AiReplyPlugin
        from plugins.gift_stats import GiftStatsPlugin
        from plugins.blindbox_query import BlindboxQueryPlugin
        from plugins.welcome import WelcomePlugin
        from plugins.pk_report import PKReportPlugin
        self.manager.register(GiftStatsPlugin(cfg, self.store, self.outbound,
                                              self._price_cache))
        self.manager.register(BlindboxQueryPlugin(cfg, self.store, self.outbound))
        self.manager.register(AiReplyPlugin(cfg, cfg.bot.bot_name, self.outbound))
        self._welcome = WelcomePlugin(cfg, self.outbound)
        self._welcome._bot_uid = self.bot_uid   # 过滤自己的进房事件
        self.manager.register(self._welcome)
        self.manager.register(PKReportPlugin(cfg, self.store, self.outbound,
                                             credential=credential))
        await self.manager.start_all()

        self.client = DanmakuClient(
            cfg.bot.room_id, credential, self._on_event, status)
        await self.client.start()
        self._queue_task = asyncio.create_task(
            self.outbound.run(), name="outbound")
        status.room_id = cfg.bot.room_id
        self._running = True

        mode = "演练模式(只记录不发送)" if cfg.outbound.dry_run else "真实发送"
        logger.info("ddBot 已启动,监听直播间 %s | %s | 触发词: %s",
                    cfg.bot.room_id, mode, cfg.bot.bot_name)

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._welcome = None
        if self._queue_task is not None:
            self._queue_task.cancel()
            try:
                await self._queue_task
            except (asyncio.CancelledError, Exception):
                pass
            self._queue_task = None
        if self.client is not None:
            await self.client.stop()
            self.client = None
        if self.manager is not None:
            await self.manager.stop_all()
            self.manager = None
        if self.store is not None:
            self.store.close()
            self.store = None
        self.outbound = None
        logger.info("ddBot 已停止")

    async def restart(self) -> None:
        """平滑重启:停掉旧管线,用当前配置重建。"""
        await self.stop()
        await self.start()
        logger.info("ddBot 已用新配置重启")

    @property
    def running(self) -> bool:
        return self._running

    # ── 事件处理 ─────────────────────────────────────────

    async def _on_event(self, event: Event) -> None:
        # 礼物/上舰/SC 等非弹幕事件:直接派发给插件(不入弹幕表、不打弹幕日志)
        if event.type != "danmaku":
            await self._on_raw_event(event)
            return
        if self.store is None:
            return
        if self.bot_uid and event.uid == self.bot_uid:
            # 自己发出的弹幕:入库留档,但绝不触发回复(防自问自答死循环)
            print(f"[自己的弹幕] {event.text}")
            self.store.record(event.uid, event.uname, event.text, event.ts)
            return
        self.store.record(event.uid, event.uname, event.text, event.ts)
        print(f"[弹幕] {event.uname}({event.uid}): {event.text}")
        # 触发判定 1:弹幕"回复"了机器人账号的某条弹幕(B 站 reply 功能,
        # 文本里不一定带 @,必须看 reply_to_uid)
        if self.bot_uid and event.reply_to_uid == self.bot_uid:
            event.at_bot = True
        # 触发判定 2:弹幕 @ 了机器人账号昵称
        elif self.bot_uname and f"@{self.bot_uname}" in event.text:
            event.at_bot = True
        elif event.reply_to_uid == -1:
            # 是回复链路但解析不出对象 uid:退回文本里带 @昵称的判断,
            # 若仍无法确认,交由关键词兜底(已是 @ 触发的场景不会漏)
            logger.debug("回复弹幕无法定位对象 uid: %s", event.text[:50])
        if self.manager is None:
            return
        # 注入回复通道(插件发弹幕的唯一入口)
        event._reply = self._make_reply()
        await self.manager.dispatch(event)

    async def _on_raw_event(self, event: Event) -> None:
        """礼物/上舰/SC 等非弹幕事件:直接派发,不入弹幕表、不打弹幕日志。"""
        if self.store is None or self.manager is None:
            return
        event._reply = self._make_reply()
        await self.manager.dispatch(event)

    def _make_reply(self):
        outbound = self.outbound

        async def _reply(text: str, uid: int) -> None:
            if outbound is not None:
                outbound.put(OutboundMessage(
                    text=text, reply_uid=uid, source="plugin"))
        return _reply
