"""弹幕历史存储 — 单文件 SQLite(WAL 模式)。

只存弹幕(收到的),供 Web 页面查看历史记录。设计原则:
- 零部署:一个 data/danmaku.db 文件,无任何数据库服务
- 写入永不阻塞弹幕主链路:record() 内部异常只记日志,绝不向上抛
- 自动清理:每次启动时删除超过 retention_days 的记录(默认 30 天)
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger("ddbot.storage")

_DEFAULT_RETENTION_DAYS = 30


class DanmakuStore:
    def __init__(self, db_path: str | Path = "data/danmaku.db",
                 retention_days: int = _DEFAULT_RETENTION_DAYS) -> None:
        self._path = Path(db_path)
        self._retention_days = retention_days
        # sqlite3 连接非线程安全,弹幕回调都在事件循环线程里,用检查线程保障
        self._lock = threading.Lock()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._create_tables()

    def _create_tables(self) -> None:
        with self._lock:
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS danmaku (
                    id      INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts      INTEGER NOT NULL,           -- unix 秒
                    date    TEXT    NOT NULL,           -- YYYY-MM-DD(本地时区,查询用)
                    uid     INTEGER NOT NULL,
                    uname   TEXT    NOT NULL,
                    text    TEXT    NOT NULL
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_danmaku_ts ON danmaku(ts)")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_danmaku_date ON danmaku(date)")
            self._conn.commit()

    def record(self, uid: int, uname: str, text: str, ts: Optional[float] = None) -> None:
        """记一条弹幕。任何异常都吞掉记日志——存储故障不能影响机器人运行。"""
        try:
            t = ts if ts is not None else time.time()
            date = time.strftime("%Y-%m-%d", time.localtime(t))
            with self._lock:
                self._conn.execute(
                    "INSERT INTO danmaku (ts, date, uid, uname, text) VALUES (?,?,?,?,?)",
                    (int(t), date, uid, uname, text),
                )
                self._conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("弹幕存储失败(忽略): %r", exc)

    def query(self, date: str = "", limit: int = 200, offset: int = 0,
              before_id: int = 0) -> list[dict]:
        """按日期查弹幕,倒序(最新在前)。date 为空查全部。"""
        sql = "SELECT id, ts, uid, uname, text FROM danmaku"
        params: list = []
        if date:
            sql += " WHERE date = ?"
            params.append(date)
        if before_id:
            sql += " WHERE " if not date else " AND "
            sql += "id < ?"
            params.append(before_id)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [
            {"id": r[0], "ts": r[1], "uid": r[2], "uname": r[3], "text": r[4]}
            for r in rows
        ]

    def list_dates(self, limit: int = 30) -> list[tuple[str, int]]:
        """有弹幕记录的日期和条数,倒序。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT date, COUNT(*) FROM danmaku GROUP BY date ORDER BY date DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def cleanup(self) -> int:
        """删除超过保留期的记录,返回删除条数。启动时和每日触发。"""
        cutoff = int(time.time()) - self._retention_days * 86400
        try:
            with self._lock:
                cur = self._conn.execute("DELETE FROM danmaku WHERE ts < ?", (cutoff,))
                self._conn.commit()
                return cur.rowcount
        except Exception as exc:  # noqa: BLE001
            logger.warning("过期弹幕清理失败(忽略): %r", exc)
            return 0

    def close(self) -> None:
        try:
            with self._lock:
                self._conn.close()
        except Exception:  # noqa: BLE001
            pass
