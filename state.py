"""ddBot 共享运行时状态 — Web 状态栏与日志缓冲的数据源。

单进程内 Bot 和 Web 共用,不做任何锁(BotStatus 字段都是单写多读的
简单赋值,asyncio 单线程事件循环下天然安全)。
"""

from __future__ import annotations

import logging
import time
from collections import deque


class BotStatus:
    """机器人运行状态,Web 状态栏轮询这个对象。"""

    def __init__(self) -> None:
        self.connected: bool = False       # 弹幕连接是否在线
        self.needs_login: bool = False     # 凭据失效,等待重新扫码
        self.room_id: int = 0
        self.web_port: int = 0             # Web 实际监听端口(端口顺延后非配置值)
        self.replies_today: int = 0        # 今日回复条数(内存计数,重启归零)
        self.started_at: float = time.time()

    def snapshot(self) -> dict:
        return {
            "connected": self.connected,
            "needs_login": self.needs_login,
            "room_id": self.room_id,
            "web_port": self.web_port,
            "replies_today": self.replies_today,
            "uptime_seconds": int(time.time() - self.started_at),
        }


class LogRingBuffer:
    """内存日志环形缓冲。

    logging Handler 在每条日志产生时 append;Web 端用 after(seq) 增量拉取。
    每条记录带自增序号,前端记住最后看到的 seq,只拉新的。
    """

    def __init__(self, maxlen: int = 1000) -> None:
        self._buf: deque[dict] = deque(maxlen=maxlen)
        self._seq: int = 0

    def append(self, record: logging.LogRecord, formatted: str) -> int:
        self._seq += 1
        self._buf.append({
            "seq": self._seq,
            "ts": record.created,
            "level": record.levelname,
            "logger": record.name,
            "message": formatted,
        })
        return self._seq

    def after(self, seq: int) -> tuple[list[dict], int]:
        """返回 seq 之后的所有记录和最新序号。"""
        items = [entry for entry in self._buf if entry["seq"] > seq]
        return items, self._seq

    @property
    def latest_seq(self) -> int:
        return self._seq


#: 全局共享实例(main.py 装配时创建,各模块 import 使用)
status = BotStatus()
logs = LogRingBuffer()
