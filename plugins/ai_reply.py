"""AI 回复插件 — ddBot 的核心业务。

两种触发(共用同一份群聊上下文):
1. 关键词触发:弹幕包含 bot_name → 整句弹幕原文完整喂给 AI,回复该条
2. 随机即时触发:每条新弹幕以 random_probability 概率被当场选中并立即回复,
   有最小间隔兜底防连发;绝不翻历史弹幕来回复

上下文:跨用户的"最近 N 条弹幕"滚动窗口(每条带"昵称(UID)"标注),
两种触发都带上它,让 AI 知道"直播间里大家正在聊什么"。
窗口里也收录机器人自己的回复,避免复读。
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from typing import Optional

from core.outbound import OutboundMessage
from core.plugin import Event
from llm import create_provider

logger = logging.getLogger("ddbot.plugins.ai_reply")


class AiReplyPlugin:
    name = "ai_reply"

    def __init__(self, cfg, bot_name: str = "", outbound=None) -> None:
        self._cfg = cfg                 # config.AppConfig(引用,支持热更新)
        self._outbound = outbound       # OutboundQueue
        self._provider = None
        self._provider_key: tuple = ()  # 当前 provider 对应的配置指纹(热更新用)
        self._context: deque[dict] = deque(maxlen=30)   # 群聊上下文窗口
        self._last_random_ts: float = 0.0
        self._last_keyword_ts: float = 0.0   # 关键词回复时间(随机回复静默期用)
        self._inflight = 0              # 正在调用的 LLM 数(并发上限)
        self._max_inflight = 2

    @property
    def bot_name(self) -> str:
        """机器人名字动态读配置,Web 改名即时生效。"""
        return self._cfg.bot.bot_name

    # ── 生命周期 ─────────────────────────────────────────

    async def on_start(self) -> None:
        self._refresh_provider()

    async def on_stop(self) -> None:
        pass

    # ── 事件入口 ─────────────────────────────────────────

    async def on_event(self, event: Event) -> None:
        if event.type != "danmaku" or not event.text:
            return
        reply_cfg = self._cfg.reply

        # 群聊上下文:所有观众的弹幕都进窗口(素材,不产生回复)
        self._context.append({
            "kind": "user",
            "uname": event.uname,
            "uid": event.uid,
            "text": event.text,
        })

        triggered = False
        source = ""

        # ① 关键词触发:整句原文喂给 AI(优先级最高,不受任何静默期限制)
        #    弹幕 @ 机器人账号昵称、或"回复"了机器人的弹幕(B 站 reply),
        #    同样视为关键词触发
        if reply_cfg.keyword_enabled and (
                self.bot_name in event.text or event.at_bot):
            triggered = True
            source = "keyword"
        # ② 随机即时触发:当场以概率选中这条最新弹幕
        #    双重静默期兜底:距上次随机回复不足 random_min_interval,
        #    或距上次关键词回复不足 keyword_random_cooldown,都不触发
        if not triggered and reply_cfg.random_enabled:
            now = time.time()
            since_random = now - self._last_random_ts
            since_keyword = now - self._last_keyword_ts
            kw_cooldown = getattr(reply_cfg, "keyword_random_cooldown_seconds", 60)
            if since_random < reply_cfg.random_min_interval_seconds:
                logger.debug("随机命中但距上次随机 %.0fs < %ss,跳过",
                             since_random, reply_cfg.random_min_interval_seconds)
            elif since_keyword < kw_cooldown:
                logger.debug("随机命中但刚关键词回复过 %.0fs < %ss,跳过",
                             since_keyword, kw_cooldown)
            elif random.random() < reply_cfg.random_probability:
                triggered = True
                source = "random"
                self._last_random_ts = now

        if not triggered:
            return
        await self._generate_reply(event, source)

    # ── 生成回复 ─────────────────────────────────────────

    async def _generate_reply(self, event: Event, source: str) -> None:
        if self._inflight >= self._max_inflight:
            logger.info("LLM 并发已满(%s),跳过 %s 触发", self._inflight, source)
            return
        provider = self._refresh_provider()
        if provider is None:
            logger.warning("未配置可用的 LLM API,跳过 AI 回复")
            return

        user_text = f'用户"{event.uname}"说: {event.text}'
        context = self._build_context()

        self._inflight += 1
        try:
            reply = await provider.chat(user_text, context=context)
        finally:
            self._inflight -= 1

        if not reply:
            logger.warning("LLM 无有效回复(%s 触发): %r", source, event.text[:40])
            return

        reply = provider.sanitize_output(reply)
        if not reply:
            return
        logger.info("[%s 触发] 弹幕: %s | AI 回复: %s", source, event.text[:30], reply)

        if source == "keyword":
            self._last_keyword_ts = time.time()
        elif source == "random":
            self._last_random_ts = time.time()

        # 机器人自己的回复也进上下文(避免复读)
        self._context.append({
            "kind": "bot", "uname": self.bot_name, "uid": 0, "text": reply,
        })

        self._outbound.put(OutboundMessage(
            text=reply, reply_uid=event.uid, source=source))

    def _build_context(self) -> Optional[list[dict[str, str]]]:
        """把上下文窗口拼成 [群聊摘要] 块,作为消息前缀附加给模型。"""
        n = max(1, self._cfg.reply.group_context_messages)
        recent = list(self._context)[-n:]
        if not recent:
            return None
        lines = []
        for item in recent:
            if item["kind"] == "bot":
                lines.append(f'{self.bot_name}: {item["text"]}')
            else:
                lines.append(f'{item["uname"]}: {item["text"]}')
        block = "【直播间最近的聊天】\n" + "\n".join(lines)
        # 作为额外的 system 提示(anthropic 格式不允许 messages 里出现 system)
        return [{"role": "user", "content": block}]

    # ── provider 热更新 ──────────────────────────────────

    def _refresh_provider(self):
        """配置变了就重建 provider(Web 改 Key/模型后即时生效)。"""
        llm_cfg = self._cfg.llm
        ep = llm_cfg.active_endpoint()
        if ep is None:
            self._provider = None
            return None
        key = (llm_cfg.active, ep.provider, ep.api_key, ep.base_url,
               ep.model, ep.proxy, llm_cfg.temperature, llm_cfg.max_tokens,
               llm_cfg.system_prompt, llm_cfg.prompt_suffix)
        if key != self._provider_key:
            proxy = None if ep.proxy == "" else (
                None if ep.proxy == "direct" else ep.proxy)
            if ep.proxy == "direct":
                proxy = ""   # 空串=强制直连
            self._provider = create_provider(
                provider=ep.provider,
                api_key=ep.api_key,
                base_url=ep.base_url,
                model=ep.model,
                temperature=llm_cfg.temperature,
                max_tokens=llm_cfg.max_tokens,
                system_prompt=llm_cfg.system_prompt or "你是一个直播间弹幕聊天机器人。",
                bot_name=self.bot_name,
                proxy=proxy,
                prompt_suffix=llm_cfg.prompt_suffix,
            )
            self._provider_key = key
            logger.info("LLM provider 就绪: %s / %s", llm_cfg.active, ep.model)
        return self._provider