"""礼物统计插件 — 收礼入账、盲盒盈亏、合并播报(v0.2)。

事件链:DanmakuClient 归一化出 gift/guard/sc 事件 → 本插件:
1. 解析 payload(Ayabot 已验证的字段口径)
2. 内存 TTL + DB 唯一索引 双重去重(新旧协议灰度双推)
3. 免费礼物过滤(coin_type=silver 或金额 0)
4. 立即入账 SQLite(统计永远准)
5. 2 秒防抖聚合(键 = uid+礼物名)→ 关窗播报(固定模板不烧 API)

播报模板(用户定稿):
- 单个普通礼物:感谢【昵称】的【礼物名】。
- 多个/连击:感谢【昵称】的【礼物名】x【数量】
- 盲盒:感谢【昵称】的【礼物名】x【数量】 赚/亏【金额】元
超 20 字按字数硬切两条。
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Optional

from core.gift_cache import GiftPriceCache
from core.outbound import OutboundMessage
from core.plugin import Event

logger = logging.getLogger("ddbot.plugins.gift_stats")

#: 免费礼物的兜底判定(事件金额为 0)
_ANNOUNCE_MAX = 20          # 单条弹幕字数上限(超过硬切两条)
_DEDUPE_TTL = 120.0         # 去重键内存保留时长(秒)

#: 普通礼物第一条的随机感谢语(用户定稿:"表达感谢开心"类文案,前缀空格由格式串拼接)
_THANKS_PHRASES = (
    "礼物 主包好开心！",
    "礼物 主包开心收下啦",
    "礼物 太感谢啦~",
    "礼物 主包超级开心！",
    "礼物 爱你哟~",
)


def _safe_int(val) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def _extract_gift_payload(raw: dict) -> Optional[dict]:
    """从 SEND_GIFT 事件取有效载荷。结构:{"type":…, "data": {…payload…}}"""
    data = raw.get("data", {})
    payload = data.get("data") if isinstance(data, dict) else None
    return payload if isinstance(payload, dict) else None


def _extract_guard_payload(raw: dict) -> Optional[dict]:
    data = raw.get("data", {})
    payload = data.get("data") if isinstance(data, dict) else None
    return payload if isinstance(payload, dict) else None


def _extract_sc_payload(raw: dict) -> Optional[dict]:
    data = raw.get("data", {})
    payload = data.get("data") if isinstance(data, dict) else None
    return payload if isinstance(payload, dict) else None


def _extract_blindbox(payload: dict) -> tuple[bool, int, int]:
    """盲盒判定与盈亏(金瓜子)。返回 (is_blindbox, cost_coin, value_coin)。

    Ayabot 已验证的口径:
    - 判定:blind_gift 字段 / is_blind_box / blind_box / 名称含"盲盒"
    - 成本 = blind_gift.original_gift_price × num(用户付的钱)
    - 开出价值 = blind_gift.gift_tip_price × num
    - 陷阱:total_coin 是付的钱,不是开出价值
    """
    gift_name = str(payload.get("giftName") or payload.get("gift_name") or "")
    blind = payload.get("blind_gift")

    def _truthy(v) -> bool:
        if isinstance(v, bool):
            return v
        if isinstance(v, dict):
            return len(v) > 0
        return _safe_int(v) == 1

    is_blind = (_truthy(blind) or _truthy(payload.get("is_blind_box"))
                or _truthy(payload.get("blind_box")) or ("盲盒" in gift_name))
    if not is_blind:
        return False, 0, 0, ""

    num = max(_safe_int(payload.get("num") or payload.get("gift_num") or 1), 1)
    blind_dict = blind if isinstance(blind, dict) else {}

    cost_unit = _safe_int(blind_dict.get("original_gift_price"))
    if cost_unit == 0:
        for key in ("blind_gift_price", "blind_price", "box_price"):
            if _safe_int(payload.get(key)) > 0:
                cost_unit = _safe_int(payload.get(key))
                break
    cost_coin = cost_unit * num

    value_coin = _safe_int(blind_dict.get("gift_tip_price")) * num
    if value_coin == 0:
        for key in ("total_coin", "original_gift_price_total", "gift_price_total"):
            if _safe_int(payload.get(key)) > 0:
                value_coin = _safe_int(payload.get(key))
                break
    if value_coin == 0:
        for key in ("original_gift_price", "original_price", "gift_price"):
            if _safe_int(payload.get(key)) > 0:
                value_coin = _safe_int(payload.get(key)) * num
                break
    blind_name = str(blind_dict.get("original_gift_name")
                     or blind_dict.get("gift_name") or "")
    return True, cost_coin, value_coin, blind_name


def _dedupe_key(payload: dict, uid: int) -> str:
    """跨协议去重键:优先 tid/rnd(新旧协议同礼物同值);
    缺失时兜底 name:num:timestamp(含 _v2_index 防同款盲盒撞键)。"""
    tid = str(payload.get("tid") or payload.get("rnd") or "")
    if tid:
        return f"{uid}:{tid}"
    gift_name = str(payload.get("giftName") or payload.get("gift_name") or "")
    num = _safe_int(payload.get("num") or payload.get("gift_num") or 1)
    return (f"{uid}:{gift_name}:{num}:{_safe_int(payload.get('timestamp') or 0)}:"
            f"{_safe_int(payload.get('_v2_index', -1))}:{_safe_int(payload.get('giftId') or 0)}")


class GiftStatsPlugin:
    name = "gift_stats"

    def __init__(self, cfg, store, outbound, price_cache: GiftPriceCache) -> None:
        self._cfg = cfg                    # AppConfig 引用(热更新)
        self._store = store
        self._outbound = outbound
        self._cache = price_cache
        #: 聚合器:键 (uid, gift_name) → 累计桶
        self._buckets: dict[tuple, dict] = {}
        #: 去重键 → 最近的 monotonic 时间
        self._seen: dict[str, float] = {}
        self._warn_no_uid = 0

    # ── 生命周期 ─────────────────────────────────────────

    async def on_start(self) -> None:
        await self._cache.start()
        logger.info("礼物统计插件就绪(合并窗口 %ss)",
                    self._cfg.gift_stats.combo_window_seconds)

    async def on_stop(self) -> None:
        await self._cache.stop()
        # 关窗播报剩余桶,避免收尾丢播报
        for key in list(self._buckets.keys()):
            self._flush_bucket(key)

    # ── 事件入口 ─────────────────────────────────────────

    async def on_event(self, event: Event) -> None:
        if not self._cfg.gift_stats.enabled:
            return
        if event.type in ("gift", "gift_v2"):
            await self._on_gift_raw(event.raw, event.ts)
        elif event.type == "guard":
            await self._on_guard(event.raw, event.ts)
        elif event.type == "sc":
            await self._on_sc(event.raw, event.ts)

    async def _on_gift_raw(self, raw: dict, ts: float) -> None:
        """礼物事件统一入口:优先 JSON 平铺字段,没有再走 protobuf 解码
        (SEND_GIFT_V2 的礼物数据在 data.data.pb,base64 protobuf)。"""
        data = raw.get("data", {})
        inner = data.get("data") if isinstance(data, dict) else None
        inner = inner if isinstance(inner, dict) else {}
        pb = inner.get("pb")
        if pb:
            # 有 pb 必须走 protobuf 解码;注意 data.data 里只有 pb 时
            # 不能走 JSON 分支(那会得到 {"pb":…} 这种无 uid 的假 payload)
            from core.gift_v2 import decode_send_gift_v2
            payloads = decode_send_gift_v2(pb)
            if not payloads:
                logger.warning("SEND_GIFT_V2 解码失败(pb 长度 %s),礼物未记录——"
                               "若持续出现说明协议又变了", len(pb))
                return
            for idx, p in enumerate(payloads):
                p["_v2_index"] = idx   # 同批第 N 件参与去重键,防同款盲盒撞键
                await self._process_gift_payload(p, ts)
            return
        payload = _extract_gift_payload(raw)
        if payload is not None:
            await self._process_gift_payload(payload, ts)
            return
        logger.debug("礼物事件无可用数据(JSON 与 pb 均缺失): %s", str(raw)[:150])

    async def _process_gift_payload(self, payload: dict, ts: float) -> None:
        uid = _safe_int(payload.get("uid"))
        if uid <= 0:
            # 凭据未生效时 B 站抹掉 uid,无法归属,丢弃并告警
            self._warn_no_uid += 1
            if self._warn_no_uid % 10 == 1:
                logger.warning(
                    "收到无 uid 礼物事件(已丢弃 %s 条)——通常意味着 B 站凭据未生效,"
                    "请重新扫码登录", self._warn_no_uid)
            return
        uname = str(payload.get("uname") or "") or f"用户{uid}"
        gift_name = str(payload.get("giftName") or payload.get("gift_name") or "礼物")
        num = max(_safe_int(payload.get("num") or payload.get("gift_num") or 1), 1)
        coin = _safe_int(payload.get("total_coin"))
        if coin == 0:
            coin = _safe_int(payload.get("price")) * num

        # 跨协议去重(内存 TTL + DB 唯一索引双保险)
        dkey = _dedupe_key(payload, uid)
        now_mono = time.monotonic()
        if dkey in self._seen:
            logger.debug("礼物去重跳过: %s", dkey)
            return
        self._seen[dkey] = now_mono
        if len(self._seen) > 2000:   # 防内存膨胀:清过期键
            cutoff = now_mono - _DEDUPE_TTL
            for k in [k for k, t in self._seen.items() if t < cutoff]:
                self._seen.pop(k, None)
        dkey = dkey[:200]

        is_blind, bb_cost_coin, bb_value_coin, blind_name = _extract_blindbox(payload)
        if not is_blind and self._cache.is_free(gift_name, coin):
            logger.debug("免费礼物忽略: %s x%s", gift_name, num)
            return

        self._record_and_aggregate(
            kind="gift", uid=uid, uname=uname, gift_name=gift_name, num=num,
            coin=coin, is_blind=is_blind, blind_name=blind_name,
            bb_cost=bb_cost_coin / 1000, bb_value=bb_value_coin / 1000,
            ts=ts, dkey=dkey)

    async def _on_guard(self, raw: dict, ts: float) -> None:
        payload = _extract_guard_payload(raw)
        if payload is None:
            return
        uid = _safe_int(payload.get("uid"))
        if uid <= 0:
            return
        uname = str(payload.get("uname") or "") or f"用户{uid}"
        gift_name = str(payload.get("gift_name") or "上舰")
        num = max(_safe_int(payload.get("num") or 1), 1)   # 月数
        coin = _safe_int(payload.get("price")) * num
        self._record_and_aggregate(
            kind="guard", uid=uid, uname=uname, gift_name=gift_name, num=num,
            coin=coin, is_blind=False, bb_cost=0, bb_value=0,
            ts=ts, dkey=f"{uid}:guard:{gift_name}:{_safe_int(payload.get('start_time') or ts)}")

    async def _on_sc(self, raw: dict, ts: float) -> None:
        payload = _extract_sc_payload(raw)
        if payload is None:
            return
        uid = _safe_int(payload.get("uid"))
        if uid <= 0:
            return
        uname = str(payload.get("uname") or "") or f"用户{uid}"
        yuan = _safe_int(payload.get("price"))          # SC 的 price 直接是元
        coin = yuan * 1000
        self._record_and_aggregate(
            kind="sc", uid=uid, uname=uname, gift_name="醒目留言", num=1,
            coin=coin, is_blind=False, bb_cost=0, bb_value=0,
            ts=ts, dkey=f"{uid}:sc:{_safe_int(payload.get('id') or ts)}")

    # ── 入账 + 聚合 ──────────────────────────────────────

    def _record_and_aggregate(self, *, kind: str, uid: int, uname: str,
                              gift_name: str, num: int, coin: int,
                              is_blind: bool, blind_name: str = "",
                              bb_cost: float, bb_value: float,
                              ts: float, dkey: str) -> None:
        yuan = coin / 1000
        bb_profit = bb_value - bb_cost if is_blind else 0
        if self._cfg.gift_stats.record_enabled:
            inserted = self._store.record_gift_event({
                "ts": int(ts), "date": time.strftime("%Y-%m-%d", time.localtime(ts)),
                "kind": kind, "uid": uid, "uname": uname,
                "gift_name": gift_name, "num": num, "coin": coin, "yuan": yuan,
                "is_blindbox": is_blind, "blindbox_name": blind_name,
                "bb_cost": bb_cost, "bb_value": bb_value,
                "bb_profit": bb_profit, "dedupe_key": dkey,
            })
            if not inserted:
                return   # DB 唯一索引拦截(跨协议重复),不重复聚合/播报
        else:
            # 记录关闭:入库去重兜底失效,依赖内存去重即可,聚合照常
            logger.debug("礼物记录开关关闭,不入库: %s x%s", gift_name, num)

        # 聚合播报仅针对礼物(上舰/SC 单次大额,直接播报不合并)
        if kind != "gift":
            self._announce(kind, uid, uname, gift_name, num, yuan,
                           is_blind=False, bb_profit=0)
            return

        key = (uid, gift_name)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = {
                "uname": uname, "num": 0, "yuan": 0.0,
                "is_blind": is_blind, "bb_profit": 0.0,
                "blind_name": blind_name,
            }
            self._buckets[key] = bucket
        bucket["num"] += num
        bucket["yuan"] += yuan
        if is_blind:
            bucket["is_blind"] = True
            bucket["bb_profit"] += bb_profit
            if blind_name and not bucket.get("blind_name"):
                bucket["blind_name"] = blind_name   # 同批混发以首个盲盒名为准

        # 防抖窗口:同键 2 秒内再来 → 重置计时器;到点关窗播报
        old_timer = bucket.get("timer")
        if old_timer is not None:
            old_timer.cancel()
        bucket["timer"] = asyncio.get_running_loop().call_later(
            self._cfg.gift_stats.combo_window_seconds,
            self._flush_bucket, key)

    # ── 关窗播报 ─────────────────────────────────────────

    def _flush_bucket(self, key: tuple) -> None:
        bucket = self._buckets.pop(key, None)
        if bucket is None:
            return
        uid, gift_name = key
        self._announce(
            "gift", uid, bucket["uname"], gift_name,
            bucket["num"], bucket["yuan"],
            is_blind=bucket["is_blind"], bb_profit=bucket["bb_profit"],
            blind_name=bucket.get("blind_name", ""))

    def _announce(self, kind: str, uid: int, uname: str, gift_name: str,
                  num: int, yuan: float, *, is_blind: bool, bb_profit: float,
                  blind_name: str = "") -> None:
        """关窗播报:统一两段式(第一条人物+动作,第二条价值明细)。

        模板(用户定稿 2026-12-02):
        - 普通礼物:① 感谢{昵称}的<随机感谢语> ② {礼物名}x{数量} 共{电池}电池
        - 盲盒:   ① 感谢{昵称}的{礼物名}x{数量}
                  ② {盲盒名}x{数量} 共{电池}电池 赚/亏{X.X}元
        - 上舰:   感谢{昵称}开通{月数}个月{舰长/提督/总督}(单条,不播价值)
        - SC:     感谢{昵称}的醒目留言(单条,不播价值)
        任一条超 20 字自动截断。
        """
        if not self._cfg.gift_stats.announce_enabled:
            return
        battery = int(yuan * 10)   # 1 元 = 10 电池 = 1000 金瓜子

        if kind == "guard":
            parts = [f"感谢{uname}开通{num}个月{gift_name}"]
        elif kind == "sc":
            parts = [f"感谢{uname}的醒目留言"]
        else:
            # 第一条:感谢语(普通礼物随机一条;盲盒直接带礼物名)
            if is_blind:
                first = f"感谢{uname}的{gift_name}x{num}"
                sign = "赚" if bb_profit >= 0 else "亏"
                bb = f"{blind_name or '盲盒'}x{num}" if blind_name else "盲盒"
                second = f"{bb} 共{battery}电池 {sign}{abs(bb_profit):.1f}元"
            else:
                first = f"感谢{uname}的{random.choice(_THANKS_PHRASES)}"
                second = f"{gift_name}x{num} 共{battery}电池"
            parts = [first, second]

        for part in parts:
            part = part[:_ANNOUNCE_MAX]   # 超长截断(单条兜底)
            if part:
                logger.info("[礼物播报] %s", part)
                self._outbound.put(OutboundMessage(
                    text=part, reply_uid=None, source="gift_stats"))
