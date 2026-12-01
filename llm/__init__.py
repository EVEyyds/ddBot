"""LLM 工厂 — 按配置构造对应格式的 Provider。"""

from __future__ import annotations

from .base import LLMProvider
from .openai_compat import OpenAICompatProvider
from .anthropic import AnthropicProvider

__all__ = [
    "LLMProvider", "OpenAICompatProvider", "AnthropicProvider", "create_provider",
]


def create_provider(
    provider: str,
    api_key: str,
    base_url: str,
    model: str,
    temperature: float = 0.7,
    max_tokens: int = 150,
    system_prompt: str = "你是一个直播间弹幕聊天机器人。",
    bot_name: str = "ddBot",
    proxy: str | None = None,
    prompt_suffix: str = "",
) -> LLMProvider:
    """按 provider 字段分发到具体实现。

    provider 取值:openai_compat | anthropic
    proxy: None=自动探测;""=强制直连;其他=代理地址
    """
    kwargs = dict(
        api_key=api_key, base_url=base_url, model=model,
        temperature=temperature, max_tokens=max_tokens,
        system_prompt=system_prompt, bot_name=bot_name, proxy=proxy,
        prompt_suffix=prompt_suffix,
    )
    if provider == "anthropic":
        return AnthropicProvider(**kwargs)
    if provider == "openai_compat":
        return OpenAICompatProvider(**kwargs)
    raise ValueError(f"不支持的 provider: {provider!r}(支持 openai_compat / anthropic)")


def create_from_config(llm_cfg, bot_name: str) -> LLMProvider | None:
    """从 LLMConfig 构造当前启用的 Provider;没配置返回 None。"""
    endpoint = llm_cfg.active_endpoint() if hasattr(llm_cfg, "active_endpoint") else None
    if endpoint is None:
        return None
    return create_provider(
        provider=endpoint.provider,
        api_key=endpoint.api_key,
        base_url=endpoint.base_url,
        model=endpoint.model,
        temperature=llm_cfg.temperature,
        max_tokens=llm_cfg.max_tokens,
        system_prompt=llm_cfg.system_prompt,
        bot_name=bot_name,
        prompt_suffix=getattr(llm_cfg, "prompt_suffix", ""),
    )