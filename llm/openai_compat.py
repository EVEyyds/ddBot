"""OpenAI 兼容格式 Provider(DeepSeek/通义/智谱/Kimi/硅基流动/Ollama 等)。

Chat Completions 格式的请求/解析逻辑都在基类 LLMProvider 里实现,
这里只把 provider 固定为 openai_compat。
"""

from __future__ import annotations

import logging

from .base import LLMProvider

logger = logging.getLogger("ddbot.llm.openai_compat")


class OpenAICompatProvider(LLMProvider):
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
            provider="openai_compat",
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
        logger.info("OpenAI 兼容端点就绪: %s | 模型: %s", self.base_url, self.model)