"""礼物价格缓存 — 全量礼物配置(名称 → 价格/coin_type)。

来源:B 站全量礼物配置接口(live.get_gift_config,约 2.8 万条)。
用途:coin_type=silver 判定免费礼物(辣条等,不计金额)。
注意:金额统计不依赖本缓存(事件自带 total_coin),缓存缺失只影响免费判定。

策略(参考 Ayabot):
- 启动先读落盘缓存 data/gift_prices.json,再异步拉接口
- 拉取失败 5 分钟后重试,不永久锁死(网络抖一下不能让缓存整个进程缺失)
- 每日自动刷新,新礼物上线后 24h 内 coin_type 齐全
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger("ddbot.gift_cache")

_CACHE_FILE = "data/gift_prices.json"
_RETRY_SECONDS = 300
_REFRESH_SECONDS = 86400   # 每日刷新


class GiftPriceCache:
    def __init__(self, path: str | Path = _CACHE_FILE) -> None:
        self._path = Path(path)
        # name → (price, coin_type)
        self._prices: dict[str, tuple[int, str]] = {}
        self._built_at: float = 0.0
        self._retry_at: float = 0.0
        self._task: Optional[asyncio.Task] = None
        self._load_disk()

    # ── 落盘缓存 ─────────────────────────────────────────

    def _load_disk(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._prices = {
                    k: (int(v[0]), str(v[1])) for k, v in data.items()
                }
                logger.info("礼物价格缓存(落盘): %s 条", len(self._prices))
        except (OSError, ValueError, json.JSONDecodeError):
            pass

    def _save_disk(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._prices, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)
        except OSError as exc:
            logger.warning("礼物价格缓存落盘失败(忽略): %r", exc)

    # ── 拉取 ─────────────────────────────────────────────

    async def _fetch(self) -> bool:
        from bilibili_api import live
        try:
            data = await asyncio.wait_for(live.get_gift_config(), timeout=15)
        except asyncio.TimeoutError:
            logger.warning("礼物配置拉取超时,%s 秒后重试", _RETRY_SECONDS)
            self._retry_at = time.time() + _RETRY_SECONDS
            return False
        except Exception as exc:  # noqa: BLE001
            logger.warning("礼物配置拉取失败(%s 秒后重试): %r", _RETRY_SECONDS, exc)
            self._retry_at = time.time() + _RETRY_SECONDS
            return False
        prices: dict[str, tuple[int, str]] = {}
        for g in data.get("list", []) or []:
            name = str(g.get("name", "")).strip()
            if name:
                prices[name] = (
                    int(g.get("price") or 0), str(g.get("coin_type") or "gold"))
        if prices:
            self._prices = prices
            self._built_at = time.time()
            self._save_disk()
            logger.info("礼物价格缓存已构建: %s 条", len(prices))
            return True
        return False

    def _is_stale(self) -> bool:
        return (not self._prices) or (
            time.time() - self._built_at > _REFRESH_SECONDS)

    # ── 对外 ─────────────────────────────────────────────

    async def start(self) -> None:
        """启动:先立即尝试构建,失败不阻塞主流程,定时循环兜底刷新。"""
        if await self._try_build():
            self._task = asyncio.create_task(self._refresh_loop())
        else:
            self._task = asyncio.create_task(self._refresh_loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            if time.time() < self._retry_at:
                continue
            if self._is_stale():
                await self._try_build()

    async def _try_build(self) -> bool:
        if time.time() < self._retry_at:
            return bool(self._prices)
        return await self._fetch()

    def coin_type(self, gift_name: str) -> Optional[str]:
        """gold=付费 / silver=免费 / None=缓存里没有(用事件金额兜底判断)。"""
        entry = self._prices.get(gift_name)
        return entry[1] if entry else None

    def is_free(self, gift_name: str, coin: int) -> bool:
        """免费礼物判定:silver 或金额为 0。缓存缺失时按金额兜底。"""
        ct = self.coin_type(gift_name)
        if ct == "silver":
            return True
        if coin <= 0:
            return True
        return False
