"""PK 播报插件 —— 对手信息 + 匹配次数 + 结果(v0.2)。

事件链(字段经真实报文验证,见 Ayabot/ tiny-bilibili-ws reference 样例):
- PK_BATTLE_PRE_NEW: 对手在 data.{uname,uid,room_id} —— 报开始
- PK_BATTLE_START(_NEW): data 为空或无对手信息(仅计时) —— 跳过(已在 PRE 报过)
- PK_BATTLE_PROCESS(_NEW/_FINAL): 中间刷分,忽略
- PK_BATTLE_SETTLE(_V2/USER)/PK_BATTLE_END: 结果
  data.result_type 1=对方胜 2=我方胜 -1=平/异常; SETTLE_V2 在
  data.result_info.total_score / pk_votes

对手信息查询(PK 事件常缺字段,主动查 API,单接口 5s 超时,失败不阻塞播报):
- 粉丝数: user.User.get_relation_info().follower
- 舰数:   LiveRoom.get_room_info().guard_info.count
- 在线人数: 同上 room_info.online(未开播=0)
- 在线大航海: get_dahanghai 翻页数 is_alive==1(缓存 guard_cache_seconds)
- 榜单金额: get_gaonengbang 翻页 score 求和 ÷ score_per_yuan(同缓存)

匹配次数: storage.pk_match_bump 持久化计数(重启不丢)。
播报: 三条(数据缺失的条自动跳过),每条超 20 字截断。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time

from core.outbound import OutboundMessage
from core.plugin import Event

logger = logging.getLogger("ddbot.plugins.pk_report")

_MAX_LEN = 20


def _safe_int(val) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def _fmt_wan(n: int) -> str:
    """大数缩写:≥1万 → x.x万,否则原样。"""
    if n >= 10000:
        return f"{n / 10000:.1f}万"
    return str(n)


def _walk_dicts(node, depth: int = 0):
    """深度遍历报文树,产出所有 dict(防 B 站挪字段层级,2023→2026 已挪过一次)。"""
    if depth > 8:
        return
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk_dicts(v, depth + 1)
    elif isinstance(node, (list, tuple)):
        for v in node:
            yield from _walk_dicts(v, depth + 1)


def _find_first(data, keys, pred=None):
    """在报文树里按 keys 顺序找第一个非空值(pred 可加过滤,如排除自己)。"""
    for d in _walk_dicts(data):
        for k in keys:
            v = d.get(k)
            if v and (pred is None or pred(v, d)):
                return v
    return None


class PKReportPlugin:
    name = "pk_report"

    def __init__(self, cfg, store, outbound, credential=None) -> None:
        self._cfg = cfg
        self._store = store
        self._outbound = outbound
        self._credential = credential       # BotApp 装配时注入(与弹幕连接同凭据)
        self._in_pk = False                 # 状态机:防开始事件重复触发
        self._last_pk_id = 0                # 同一场 PK 只报一次开始
        self._end_pending = None            # 结束播报收集窗:(deadline, (name, data))
        self._last_opp_name = ""            # 本场对手名(结束播报 {uname} 用)
        self._last_opp_room = 0             # 本场对手房间号(结束判我方/对方用)
        self._guard_cache: dict = {}        # opp_uid → (deadline, alive, score_yuan, have_score, supporters)

    # ── 生命周期 ─────────────────────────────────────────

    async def on_start(self) -> None:
        logger.info("PK 播报插件就绪(对手信息超时 %ss,缓存 %ss)",
                    self._cfg.pk.query_timeout_seconds,
                    self._cfg.pk.guard_cache_seconds)

    async def on_stop(self) -> None:
        pass

    # ── 事件入口 ─────────────────────────────────────────

    async def on_event(self, event: Event) -> None:
        if not self._cfg.pk.enabled:
            return
        if event.type != "pk":
            return
        name = event.text.upper()           # text 暂存事件名(danmaku.py 注入)
        raw = event.raw
        data = raw.get("data", {}) if isinstance(raw, dict) else {}
        if not isinstance(data, dict):
            data = {}

        if ("PRE" in name or "BATTLE_START" in name) and not self._in_pk:
            # 状态机主去重:同一场里 PRE→START 会连来多次,只处理第一次。
            # pk_id 去重在 _handle_start 里兜底(断线重连后 _in_pk 已复位
            # 但同一场 PK 的 PRE 可能重推,靠 pk_id 挡)。
            self._in_pk = True
            await self._handle_start(name, data)
        elif "SETTLE" in name or "BATTLE_END" in name:
            self._in_pk = False
            await self._handle_end(name, data)
        # PROCESS/PUNISH/LOTTERY 等中间事件忽略

    # ── 开始播报 ─────────────────────────────────────────

    async def _handle_start(self, name: str, data: dict) -> None:
        try:
            pk_id = _find_first(data, ["pk_id", "pkID"])
            pk_id = _safe_int(pk_id)
            if pk_id and pk_id == self._last_pk_id:
                return   # 同一场的重复开始事件(断线重连重推)
            self._last_pk_id = pk_id

            # 对手信息:层级随版本变(2023 在 data.top / match_info.init_info,
            # 2026 又挪),直接报文树递归找——哪层都能命中
            opp_name = str(_find_first(data, ["uname", "anchor_name"]) or "")
            opp_uid = _safe_int(_find_first(data, ["uid", "opp_uid"]) or 0)
            opp_room = _safe_int(_find_first(data, ["room_id", "roomid"]) or 0)

            if not opp_name and not opp_uid:
                # 找不到对手:原始报文落日志(供结构变更时排查)
                logger.warning(
                    "[PK] 开始事件无对手信息(%s pk_id=%s),原始报文: %s",
                    name, pk_id, str(data)[:800])
                return
            opp_name = opp_name or "对面主播"
            self._last_opp_name = opp_name
            self._last_opp_room = opp_room   # 结束判定我方/对方用(真实房间号)

            # 匹配次数(持久化,第几次)
            nth = 1
            if opp_uid and self._store is not None:
                nth = self._store.pk_match_bump(opp_uid, opp_name)

            # 对手数据(粉丝/舰/在线/在线大航海/榜单)——失败不阻塞
            fans = online = guards = guard_online = 0
            score_yuan = 0.0
            supporters = 0
            have_score = False
            if opp_uid:
                info = await self._query_opponent(opp_uid, opp_room)
                if info:
                    fans = info.get("fans", 0)
                    online = info.get("online", 0)
                    guards = info.get("guards", 0)
                    guard_online = info.get("guard_online", 0)
                    if info.get("have_score"):
                        score_yuan = info.get("score_yuan", 0.0)
                        supporters = info.get("supporters", 0)
                        have_score = True

            # 渲染四条(用户定稿 2026-12-03):
            # ① 第N次遇上【对手】 ② 对手阵容:【N】舰长,【N】粉丝
            # ③ 对面舰长N人在线巡航 ④ 【N】位观众助力,礼物累计【N】米!
            # 榜单无数据(刚开播/查询失败)→ ③④ 跳过
            pkcfg = self._cfg.pk
            vars_ = {
                "nth": nth, "uname": opp_name,
                "fans": _fmt_wan(fans), "guards": guards,
                "guard_online": guard_online, "online": _fmt_wan(online),
                "score": f"{score_yuan:.1f}", "supporters": supporters,
            }
            lines = [pkcfg.template_start1, pkcfg.template_start2,
                     pkcfg.template_start3, pkcfg.template_start4]
            if not have_score:
                lines = lines[:2]      # 无榜单数据:只报 ①②
            parts = []
            for tpl in lines:
                text = tpl
                for k, v in vars_.items():
                    text = text.replace("{" + k + "}", str(v))
                text = text.strip()
                if text:
                    parts.append(text[:_MAX_LEN])
            logger.info("[PK开始] 第%s次 %s | 粉%s 舰%s 在线大航海%s 在线%s 助力%s 榜单%.1f元 → %s",
                        nth, opp_name, fans, guards, guard_online, online,
                        supporters, score_yuan, parts)
            for p in parts:
                self._outbound.put(OutboundMessage(
                    text=p, reply_uid=None, source="pk_report"))
        except Exception as exc:  # noqa: BLE001
            logger.error("PK 开始播报异常: %r", exc)

    # ── 结束播报(SETTLE/SETTLE_V2/END 会连来多条,收集 1.5s 合并只播一条)──

    async def _handle_end(self, name: str, data: dict) -> None:
        """收集 1.5 秒窗口内的结束事件,只播信息最全的一条。

        并发安全:同一场 PK 的 SETTLE/SETTLE_V2 几乎同时到达,
        用窗口期"谁信息全归谁"合并,首个到达者负责 1.5s 后统一落播。
        """
        try:
            now = time.monotonic()
            pending = self._end_pending
            if pending is None or now - pending[0] > 1.5:
                # 新窗口(或旧窗已过期):接管
                self._end_pending = (now, (name, data))
                pending = self._end_pending
            else:
                # 同窗口:信息全的优先(有 result_type 的胜过全 0 的)
                self._end_pending = (pending[0],
                                     self._better_end(pending[1], (name, data)))
                return   # 后到者不落播,由首达者统一处理
            # 首达者:等 1.5 秒收集完再落播
            await asyncio.sleep(1.5)
            if self._end_pending is not None:
                final = self._end_pending[1]
                self._end_pending = None
                await self._flush_end(final)
        except Exception as exc:  # noqa: BLE001
            logger.error("PK 结束播报异常: %r", exc)

    def _better_end(self, old, new):
        """两选一:有 result_type 非零的优先;否则字段多的优先。"""
        def richness(item):
            name, d = item
            rt = _safe_int(_find_first(d, ["result_type"]) or 0)
            return (1 if rt else 0, len(str(d)))
        return new if richness(new) > richness(old) else old

    async def _flush_end(self, item) -> None:
        name, data = item
        try:
            # 只播胜负,不播分数:SETTLE_V2 的 total_score 是双方分差(可负),
            # 不是单方得分,播出来必然误导(2026-12 用户定稿:结束只报结果)
            result = self._judge_result(data)
            text = str(self._cfg.pk.template_end)
            text = (text.replace("{result}", result)
                        .replace("{uname}", self._last_opp_name))
            # 兼容旧配置遗留的 {score}(分数已不再播报):清掉未替换的占位符
            text = re.sub(r"\{[a-zA-Z_]+\}", "", text)
            text = re.sub(r"\s+", " ", text).strip()
            text = text[:_MAX_LEN]
            if text:
                logger.info("[PK结束] %s (%s) → %s", result, name, text)
                self._outbound.put(OutboundMessage(
                    text=text, reply_uid=None, source="pk_report"))
        except Exception as exc:  # noqa: BLE001
            logger.error("PK 结束播报异常: %r", exc)

    def _judge_result(self, data: dict) -> str:
        """胜负判定,两级来源:
        1) SETTLE(_V2/USER) 的 result_type:2=我方胜 1=对方胜 -1=平
        2) PK_BATTLE_END 无 result_type,但有双方票数(init_info/match_info
           .votes)——init 是发起方不固定是我方,须拿 room_id 与自己房间号
           比对后比大小(口径参考 tofu-danmaku PKDataCollector)"""
        result_type = _safe_int(_find_first(data, ["result_type"]) or 0)
        if result_type == 2:
            return "胜利！"
        if result_type == 1:
            return "对方获胜"
        if result_type == -1:
            return "平局"
        # result_type 缺失/为 0(典型是 PK_BATTLE_END):双方票数比大小
        init_info = match_info = None
        for d in _walk_dicts(data):
            if isinstance(d.get("init_info"), dict):
                init_info = d["init_info"]
            if isinstance(d.get("match_info"), dict):
                match_info = d["match_info"]
        if init_info is not None and match_info is not None:
            my_room = _safe_int(self._cfg.bot.room_id)
            init_votes = _safe_int(init_info.get("votes"))
            match_votes = _safe_int(match_info.get("votes"))
            init_room = _safe_int(init_info.get("room_id"))
            match_room = _safe_int(match_info.get("room_id"))
            opp_room = _safe_int(getattr(self, "_last_opp_room", 0))
            # init 是发起方,不固定是我方:config 房间号可能是短号,
            # 故同时拿"开始事件记下的对手真实房间号"双向比对
            if init_room == my_room or (opp_room and init_room != opp_room):
                my_votes, opp_votes = init_votes, match_votes   # init=我方
            elif match_room == my_room or (opp_room and match_room == opp_room):
                my_votes, opp_votes = match_votes, init_votes   # match=我方
            else:
                my_votes, opp_votes = match_votes, init_votes   # 默认 init=对方
            if my_votes > opp_votes:
                return "胜利！"
            if my_votes < opp_votes:
                return "对方获胜"
            if my_votes == opp_votes and my_votes > 0:
                return "平局"
        return "PK结束"

    # ── 对手数据查询 ─────────────────────────────────────

    async def _query_opponent(self, opp_uid: int, opp_room: int) -> dict:
        """查对手五项数据。单项失败不影响其他项;在线大航海/榜单带缓存。"""
        from bilibili_api import live as bili_live, user as bili_user
        pkcfg = self._cfg.pk
        timeout = pkcfg.query_timeout_seconds
        result: dict = {}

        # 粉丝数
        try:
            u = bili_user.User(opp_uid, credential=self._credential)
            rel = await asyncio.wait_for(u.get_relation_info(), timeout=timeout)
            result["fans"] = _safe_int(rel.get("follower"))
        except Exception as exc:  # noqa: BLE001
            logger.debug("PK 粉丝数查询失败: %r", exc)

        # 房间类数据:优先用事件里的 room_id,没有就查用户主页的直播间
        room_id = opp_room
        if not room_id:
            try:
                uinfo = await asyncio.wait_for(
                    bili_user.User(opp_uid, credential=self._credential
                                   ).get_user_info(), timeout=timeout)
                room_id = _safe_int(
                    (uinfo.get("live_room") or {}).get("roomid"))
            except Exception as exc:  # noqa: BLE001
                logger.debug("PK 对手房间号查询失败: %r", exc)
                return result
        if not room_id:
            return result

        # 舰数 + 在线人数(一次 get_room_info 都有)
        try:
            room = bili_live.LiveRoom(room_display_id=room_id,
                                      credential=self._credential)
            info = await asyncio.wait_for(room.get_room_info(), timeout=timeout)
            result["guards"] = _safe_int(
                info.get("guard_info", {}).get("count"))
            result["online"] = _safe_int(
                info.get("room_info", {}).get("online"))
        except Exception as exc:  # noqa: BLE001
            logger.debug("PK 房间信息查询失败: %r", exc)

        # 在线大航海 + 榜单金额(翻页,带缓存)
        now_mono = time.monotonic()
        cached = self._guard_cache.get(opp_uid)
        if cached and cached[0] > now_mono:
            result["guard_online"] = cached[1]
            result["score_yuan"] = cached[2]
            result["have_score"] = cached[3]
            result["supporters"] = cached[4]
        else:
            alive = 0
            score_yuan = 0.0
            have_score = False
            supporters = 0
            try:
                room = bili_live.LiveRoom(room_display_id=room_id,
                                          credential=self._credential)
                listed = 0
                for page in range(1, pkcfg.max_pages + 1):
                    dh = await asyncio.wait_for(
                        room.get_dahanghai(page=page), timeout=timeout)
                    lst = dh.get("list") or dh.get("info", {}).get("list") or []
                    if not lst:
                        break
                    listed += len(lst)
                    alive += sum(1 for it in lst
                                 if _safe_int(it.get("is_alive")) == 1)
                    if listed >= _safe_int(dh.get("info", {}).get("num")):
                        break
            except Exception as exc:  # noqa: BLE001
                logger.debug("PK 大航海名单查询失败: %r", exc)
            try:
                room = bili_live.LiveRoom(room_display_id=room_id,
                                          credential=self._credential)
                total_score = 0
                supporters = 0
                for page in range(1, pkcfg.max_pages + 1):
                    gnb = await asyncio.wait_for(
                        room.get_gaonengbang(page=page), timeout=timeout)
                    items = gnb.get("OnlineRankItem") or []
                    if not items:
                        break
                    total_score += sum(
                        _safe_int(it.get("score")) for it in items)
                    supporters += sum(1 for it in items
                                      if _safe_int(it.get("score")) > 0)
                    have_score = True
                score_yuan = total_score / pkcfg.score_per_yuan
            except Exception as exc:  # noqa: BLE001
                logger.debug("PK 高能榜查询失败: %r", exc)
            result["guard_online"] = alive
            result["score_yuan"] = score_yuan
            result["have_score"] = have_score
            result["supporters"] = supporters
            self._guard_cache[opp_uid] = (
                now_mono + pkcfg.guard_cache_seconds, alive, score_yuan,
                have_score, supporters)
        return result