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
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

logger = logging.getLogger("ddbot.storage")

_DEFAULT_RETENTION_DAYS = 30


class DanmakuStore:
    def __init__(self, db_path: str | Path = "data/danmaku.db",
                 retention_days: int = _DEFAULT_RETENTION_DAYS,
                 room_id: int = 0) -> None:
        self._path = Path(db_path)
        self._retention_days = retention_days
        self._room_id = room_id   # 数据归属房间:插入打标,查询按此过滤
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
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS gift_events (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts          INTEGER NOT NULL,
                    date        TEXT    NOT NULL,
                    kind        TEXT    NOT NULL,       -- gift | guard | sc
                    uid         INTEGER NOT NULL,
                    uname       TEXT    NOT NULL,
                    gift_name   TEXT    NOT NULL,
                    num         INTEGER NOT NULL,
                    coin        INTEGER NOT NULL,       -- 金瓜子总额
                    yuan        REAL    NOT NULL,       -- coin/1000
                    is_blindbox INTEGER DEFAULT 0,
                    blindbox_name TEXT DEFAULT '',      -- 来源盲盒名(非盲盒为空)
                    bb_cost     REAL DEFAULT 0,         -- 盲盒成本(元)
                    bb_value    REAL DEFAULT 0,         -- 开出价值(元)
                    bb_profit   REAL DEFAULT 0,         -- 盈亏(元)=value-cost
                    dedupe_key  TEXT UNIQUE
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_gift_ts ON gift_events(ts)")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_gift_date ON gift_events(date)")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_gift_uid ON gift_events(uid)")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS pk_matches (
                    room_id     INTEGER NOT NULL,
                    opp_uid     INTEGER NOT NULL,       -- 对手 uid
                    opp_uname   TEXT    NOT NULL,
                    count       INTEGER NOT NULL,       -- 累计匹配次数
                    last_ts     INTEGER NOT NULL,       -- 最近一次匹配时间
                    PRIMARY KEY (room_id, opp_uid)
                )
            """)
            self._migrate_add_room_id()
            self._conn.commit()

    def _migrate_add_room_id(self) -> None:
        """旧表缺列时自动补齐(升级兼容)。

        room_id:历史数据标 0(未知房间,不参与房间过滤);
        blindbox_name(v0.2 新增):历史数据为空。
        """
        migrations = {
            "danmaku": [("room_id", "INTEGER DEFAULT 0")],
            "gift_events": [("room_id", "INTEGER DEFAULT 0"),
                            ("blindbox_name", "TEXT DEFAULT ''")],
        }
        for table, cols in migrations.items():
            existing = [r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")]
            for col, typedef in cols:
                if col not in existing:
                    self._conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {col} {typedef}")
                    logger.info("%s 表已补 %s 列", table, col)

    def record(self, uid: int, uname: str, text: str, ts: Optional[float] = None) -> None:
        """记一条弹幕。任何异常都吞掉记日志——存储故障不能影响机器人运行。"""
        try:
            t = ts if ts is not None else time.time()
            date = time.strftime("%Y-%m-%d", time.localtime(t))
            with self._lock:
                self._conn.execute(
                    "INSERT INTO danmaku (ts, date, uid, uname, text, room_id) VALUES (?,?,?,?,?,?)",
                    (int(t), date, uid, uname, text, self._room_id),
                )
                self._conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("弹幕存储失败(忽略): %r", exc)

    def query(self, date: str = "", limit: int = 200, offset: int = 0,
              before_id: int = 0) -> list[dict]:
        """按日期查弹幕,倒序(最新在前)。date 为空查全部。仅当前房间。"""
        sql = "SELECT id, ts, uid, uname, text FROM danmaku WHERE room_id = ?"
        params: list = [self._room_id]
        if date:
            sql += " AND date = ?"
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
        """当前房间有弹幕记录的日期和条数,倒序。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT date, COUNT(*) FROM danmaku WHERE room_id = ? GROUP BY date ORDER BY date DESC LIMIT ?",
                (self._room_id, limit),
            ).fetchall()
        return [(r[0], r[1]) for r in rows]

    # ── 礼物统计(v0.2)────────────────────────────────────

    def record_gift_event(self, ev: dict) -> bool:
        """记录一条礼物/上舰/SC 事件。

        ev 需含 ts/date/kind/uid/uname/gift_name/num/coin/yuan,可选
        is_blindbox/bb_cost/bb_value/bb_profit/dedupe_key。
        dedupe_key 撞唯一索引 → 静默忽略(跨协议重复),返回 False。
        """
        try:
            with self._lock:
                cur = self._conn.execute("""
                    INSERT OR IGNORE INTO gift_events
                        (ts, date, kind, uid, uname, gift_name, num, coin, yuan,
                         is_blindbox, blindbox_name, bb_cost, bb_value, bb_profit,
                         dedupe_key, room_id)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    int(ev["ts"]), ev["date"], ev["kind"], int(ev["uid"]),
                    ev["uname"], ev["gift_name"], int(ev["num"]),
                    int(ev["coin"]), float(ev["yuan"]),
                    int(ev.get("is_blindbox", 0)),
                    ev.get("blindbox_name") or '',
                    float(ev.get("bb_cost", 0)), float(ev.get("bb_value", 0)),
                    float(ev.get("bb_profit", 0)), ev.get("dedupe_key") or None,
                    self._room_id,
                ))
                self._conn.commit()
                return cur.rowcount > 0
        except Exception as exc:  # noqa: BLE001 — 存储故障不影响主链路
            logger.warning("礼物事件存储失败(忽略): %r", exc)
            return False

    def _gift_scope_where(self, scope: str) -> tuple[str, list]:
        """scope: today → 本地今天;month → 本月;all → 全部。始终限定当前房间。"""
        conds = ["room_id = ?"]
        params: list = [self._room_id]
        if scope == "today":
            conds.append("date = ?")
            params.append(time.strftime("%Y-%m-%d"))
        elif scope == "month":
            conds.append("date LIKE ?")
            params.append(time.strftime("%Y-%m") + "%")
        return "WHERE " + " AND ".join(conds), params

    def gift_summary(self, scope: str = "today") -> dict:
        """总览:收入(元)、件数、盲盒盈亏。仅当前房间。"""
        where, params = self._gift_scope_where(scope)
        with self._lock:
            row = self._conn.execute(f"""
                SELECT COALESCE(SUM(yuan),0), COALESCE(SUM(num),0), COUNT(*),
                       COALESCE(SUM(bb_profit),0), COALESCE(SUM(bb_cost),0),
                       COALESCE(SUM(bb_value),0)
                FROM gift_events {where}
            """, params).fetchone()
        return {
            "yuan": round(row[0], 2), "num": int(row[1]), "events": int(row[2]),
            "blindbox_profit": round(row[3], 2),
            "blindbox_cost": round(row[4], 2),
            "blindbox_value": round(row[5], 2),
        }

    def gift_top(self, scope: str = "today", limit: int = 20) -> list[dict]:
        """贡献榜:按用户聚合,金额倒序。"""
        where, params = self._gift_scope_where(scope)
        with self._lock:
            rows = self._conn.execute(f"""
                SELECT uid, uname, SUM(yuan) AS yuan, SUM(num) AS num, COUNT(*) AS cnt
                FROM gift_events {where}
                GROUP BY uid ORDER BY yuan DESC LIMIT ?
            """, params + [limit]).fetchall()
        return [
            {"uid": r[0], "uname": r[1], "yuan": round(r[2], 2),
             "num": int(r[3]), "events": int(r[4])}
            for r in rows
        ]

    def gift_records(self, limit: int = 50, before_id: int = 0) -> list[dict]:
        """最近礼物明细(倒序分页)。仅当前房间。"""
        with self._lock:
            sql = ("SELECT id, ts, kind, uid, uname, gift_name, num, yuan, is_blindbox, bb_profit, blindbox_name "
                   "FROM gift_events WHERE room_id = ?")
            params: list = [self._room_id]
            if before_id:
                sql += " AND id < ?"
                params.append(before_id)
            sql += " ORDER BY id DESC LIMIT ?"
            params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
        return [
            {"id": r[0], "ts": r[1], "kind": r[2], "uid": r[3], "uname": r[4],
             "gift_name": r[5], "num": r[6], "yuan": round(r[7], 2),
             "is_blindbox": r[8], "bb_profit": round(r[9], 2),
             "blindbox_name": r[10]}
            for r in rows
        ]

    def pk_match_bump(self, opp_uid: int, opp_uname: str) -> int:
        """PK 匹配计数:对手 uid 自增一次,返回这是第几次匹配(持久化,重启不丢)。"""
        try:
            with self._lock:
                self._conn.execute("""
                    INSERT INTO pk_matches (room_id, opp_uid, opp_uname, count, last_ts)
                    VALUES (?, ?, ?, 1, ?)
                    ON CONFLICT(room_id, opp_uid)
                    DO UPDATE SET count = count + 1,
                                  opp_uname = excluded.opp_uname,
                                  last_ts = excluded.last_ts
                """, (self._room_id, int(opp_uid), opp_uname, int(time.time())))
                self._conn.commit()
                row = self._conn.execute(
                    "SELECT count FROM pk_matches WHERE room_id = ? AND opp_uid = ?",
                    (self._room_id, int(opp_uid)),
                ).fetchone()
                return int(row[0]) if row else 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("PK 匹配计数失败(按 1 处理): %r", exc)
            return 1

    def blindbox_stats(self, scope: str, uid: int = 0,
                        month: Optional[int] = None) -> dict:
        """盲盒聚合查询:按时间范围统计盲盒数量与盈亏。

        scope: today|yesterday|day_before|month|month_n|year|last_year
        uid: 0=全房间,>0=仅该用户
        month: scope=month_n 时指定 1-12 月(当年)
        返回 {"count": 盲盒总件数, "profit": 盈亏(元)}
        """
        conds = ["room_id = ?", "is_blindbox = 1"]
        params: list = [self._room_id]
        now = datetime.now()

        if scope == "today":
            conds.append("date = ?")
            params.append(now.strftime("%Y-%m-%d"))
        elif scope == "yesterday":
            t = now - timedelta(days=1)
            conds.append("date = ?")
            params.append(t.strftime("%Y-%m-%d"))
        elif scope == "day_before":
            t = now - timedelta(days=2)
            conds.append("date = ?")
            params.append(t.strftime("%Y-%m-%d"))
        elif scope == "month":
            conds.append("date LIKE ?")
            params.append(now.strftime("%Y-%m") + "%")
        elif scope == "month_n" and month:
            conds.append("date LIKE ?")
            params.append(f"{now.year:04d}-{month:02d}%")
        elif scope == "year":
            conds.append("date LIKE ?")
            params.append(f"{now.year:04d}%")
        elif scope == "last_year":
            conds.append("date LIKE ?")
            params.append(f"{now.year - 1:04d}%")

        if uid:
            conds.append("uid = ?")
            params.append(uid)

        sql = ("SELECT COALESCE(SUM(num),0), COALESCE(SUM(bb_profit),0) "
               f"FROM gift_events WHERE {' AND '.join(conds)}")
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return {"count": int(row[0]), "profit": round(row[1], 2)}

    def cleanup(self) -> int:
        """删除超过保留期的记录(仅当前房间),返回删除条数。启动时触发。"""
        cutoff = int(time.time()) - self._retention_days * 86400
        try:
            with self._lock:
                cur = self._conn.execute(
                    "DELETE FROM danmaku WHERE ts < ? AND room_id = ?",
                    (cutoff, self._room_id))
                self._conn.execute(
                    "DELETE FROM gift_events WHERE ts < ? AND room_id = ?",
                    (cutoff, self._room_id))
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
