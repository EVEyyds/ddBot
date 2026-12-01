"""发送队列 — 全站发弹幕的唯一出口。

职责分工:
- 插件只负责"想说什么"(投递 OutboundMessage)
- 这里统一做:AI 输出清洗 → @关联(reply_mid) → 长度截短 → 用户冷却 →
  发送间隔 → 失败重试;dry_run 模式下只记日志不真发

@ 的规范做法:不是文本里拼 "@昵称"(依赖昵称精确匹配,带空格/特殊字符就失效),
而是发弹幕 API 的 reply_mid 参数 —— 传触发者的 UID,由 B 站建立正式回复关联。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Optional

from state import status

logger = logging.getLogger("ddbot.outbound")

#: 文本中自带的 @xxx 一律剥离(@ 对象只由代码决定)
_AT_PATTERN = re.compile(r"@\S+")

#: 截短时优先在这些标点处断句(取放得下的最完整句子)
_BREAK_CHARS = "。！？!?;；,，、…~～"


@dataclass
class OutboundMessage:
    text: str
    reply_uid: Optional[int] = None   # 触发者 uid:用户冷却 + reply_mid @回复
    source: str = ""                  # 来源标识(日志/排查用)


def clean_text(text: str, max_len: int) -> str:
    """清洗 + 截短。

    1) 去掉模型自带 @xxx
    2) 合并多余空白
    3) 超长时优先在窗口后段(末端 40%)的标点处断句——既能整句收尾,
       又不会因为一个靠前的逗号浪费大段额度;后段无标点才硬截。
    """
    text = _AT_PATTERN.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_len:
        return text
    window = text[:max_len]
    floor = max(1, int(max_len * 0.6))   # 至少保留 60% 额度
    for i in range(len(window) - 1, floor - 1, -1):
        if window[i] in _BREAK_CHARS:
            return window[: i + 1].strip()
    return window.strip()


class OutboundQueue:
    def __init__(self, live_room, cfg, bot_status=None) -> None:
        self._room = live_room          # bilibili_api.live.LiveRoom
        self._cfg = cfg                 # config.OutboundConfig(引用,支持热更新)
        self._reply_cfg = None          # config.ReplyConfig(冷却与长度参数)
        self._status = bot_status or status
        self._queue: asyncio.Queue[OutboundMessage] = asyncio.Queue(
            maxsize=max(1, cfg.queue_size))
        self._last_send_ts = 0.0
        self._last_reply_by_uid: dict[int, float] = {}

    def attach_reply_config(self, reply_cfg) -> None:
        self._reply_cfg = reply_cfg

    def put(self, msg: OutboundMessage) -> bool:
        try:
            self._queue.put_nowait(msg)
            return True
        except asyncio.QueueFull:
            # 弹幕场景:旧消息过期就没价值,丢最旧腾位置
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(msg)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass
            logger.warning("发送队列已满,丢弃最旧消息")
            return False

    async def run(self) -> None:
        """常驻 worker:串行消费,保证发送间隔。"""
        while True:
            msg = await self._queue.get()
            try:
                await self._handle(msg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — 单条失败不能拖垮队列
                logger.error("发送消息异常: %r", exc)
            finally:
                self._queue.task_done()

    async def _handle(self, msg: OutboundMessage) -> None:
        cfg = self._cfg
        reply_cfg = self._reply_cfg
        max_len = getattr(reply_cfg, "max_reply_len", 20) if reply_cfg else 20
        cooldown = getattr(reply_cfg, "user_cooldown_seconds", 60) if reply_cfg else 60

        # 1) 用户冷却(同一观众一段时间内不重复回)
        now = time.time()
        if msg.reply_uid and cooldown > 0:
            last = self._last_reply_by_uid.get(msg.reply_uid, 0)
            if now - last < cooldown:
                logger.info(
                    "跳过(用户冷却 %ss): uid=%s text=%s",
                    cooldown, msg.reply_uid, msg.text[:40])
                return

        # 2) 清洗 + 截短
        text = clean_text(msg.text, max_len)
        if not text:
            logger.info("跳过(清洗后为空): uid=%s", msg.reply_uid)
            return

        # 3) @关联:reply_mid 传触发者 UID(@ 谁由代码决定)
        at_enabled = getattr(reply_cfg, "at_enabled", True) if reply_cfg else True
        reply_mid = msg.reply_uid if (at_enabled and msg.reply_uid) else None

        # 4) 演练模式:只记录,不真发(默认开启,防止误发到别人直播间)
        if getattr(cfg, "dry_run", True):
            logger.info(
                "[演练] 将发送: %r (reply_mid=%s, source=%s)",
                text, reply_mid, msg.source)
            if msg.reply_uid:
                self._last_reply_by_uid[msg.reply_uid] = now
            self._status.replies_today += 1
            return

        # 5) 发送间隔
        gap = max(0.5, getattr(cfg, "send_interval_seconds", 1.2))
        wait = gap - (time.time() - self._last_send_ts)
        if wait > 0:
            await asyncio.sleep(wait)

        # 6) 发送(失败重试 1 次)
        from bilibili_api.utils.danmaku import Danmaku
        danmaku = Danmaku(text=text)
        for attempt in (1, 2):
            try:
                await self._room.send_danmaku(danmaku=danmaku, reply_mid=reply_mid)
                self._last_send_ts = time.time()
                if msg.reply_uid:
                    self._last_reply_by_uid[msg.reply_uid] = now
                self._status.replies_today += 1
                logger.info("已发送: %r (reply_mid=%s)", text, reply_mid)
                return
            except Exception as exc:  # noqa: BLE001
                err = str(exc)
                logger.warning("发送失败(第 %s 次): %s", attempt, err[:200])
                if "登录" in err or "未登录" in err or "凭证" in err:
                    self._status.needs_login = True
                    logger.error("登录状态可能失效,请重新扫码登录")
                    return
                if attempt == 1:
                    await asyncio.sleep(1.0)
        logger.error("发送最终失败,丢弃: %r", text)