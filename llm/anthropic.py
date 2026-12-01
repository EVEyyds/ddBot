"""Anthropic Messages 格式 Provider(Claude 官方 / apimart 等原生协议中转)。"""

from __future__ import annotations

import logging

from .base import LLMProvider

logger = logging.getLogger("ddbot.llm.anthropic")


class AnthropicProvider(LLMProvider):
    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        temperature: float = 0.7,
        max_tokens: int = 150,
        system_prompt: str = "你是一个直播间弹幕聊天机器人。",
        bot_name: str = "ddBot",
        proxy: str | None = None,
        prompt_suffix: str = "",
    ) -> None:
        super().__init__(
            provider="anthropic",
            api_key=api_key,
            base_url=base_url,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            system_prompt=system_prompt,
            bot_name=bot_name,
            proxy=proxy,
            prompt_suffix=prompt_suffix,
        )
        logger.info("Anthropic 端点就绪: %s | 模型: %s", self.base_url, self.model)