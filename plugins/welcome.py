"""进房欢迎插件 —— 观众/舰长/提督/总督 分级欢迎(v0.2)。

事件链:
- INTERACT_WORD_V2(主):pb_decoded.privilege_type 区分身份
  0=普通 3=舰长 2=提督 1=总督
- WELCOME_GUARD(兜底):大航海用户进房必推,事件本身即代表大航海
  (优先级低于 V2 的 privilege_type——V2 带准确等级,WELCOME_GUARD 默认按舰长处理,
   若 V2 稍后也到,同人冷却保证只欢迎一次)

防刷屏:同人冷却(默认 300 秒)、过滤机器人自己。
文案:模板可配,{uname} 占位,超 20 字截断(沿用全站文案规范)。
"""

from __future__ import annotations

import asyncio
import logging
import time

from core.outbound import OutboundMessage
from core.plugin import Event

logger = logging.getLogger("ddbot.plugins.welcome")

#: privilege_type → 身份名(INTERACT_WORD_V2 pb_decoded)
#: 0=普通 1=总督 2=提督 3=舰长
_GUARD_NAMES = {1: "governor", 2: "commander", 3: "captain"}

#: 内存中同人冷却表的容量上限(防长期运行膨胀)
_MAX_COOLDOWN_ENTRIES = 2000


def _safe_int(val) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def _extract_enter_user(raw: dict) -> tuple[int, str]:
    """从进房事件取 (uid, uname)。取不到返回 (0, "")。

    结构(Ayabot 验证):
    - INTERACT_WORD_V2:data.data.pb_decoded = {uid, uname, ...}
      (部分旧推送 pb_decoded 缺失时退回 data.data 顶层)
    - WELCOME_GUARD:data.data = {uid, uname, guard_level, ...}
    """
    data = raw.get("data", {})
    if not isinstance(data, dict):
        return 0, ""
    nested = data.get("data") if isinstance(data.get("data"), dict) else {}
    pb = nested.get("pb_decoded") if isinstance(nested.get("pb_decoded"), dict) else {}

    for src in (pb, nested, data):
        uid = _safe_int(src.get("uid") or src.get("uMid") or 0)
        uname = str(src.get("uname") or src.get("uName") or "")
        if uid > 0 and uname:
            return uid, uname
    return 0, ""


def _extract_privilege_type(raw: dict) -> int:
    """取大航海等级。0=普通,1=总督,2=提督,3=舰长。

    INTERACT_WORD_V2:pb_decoded.privilege_type(0 是有效值=普通观众);
    WELCOME_GUARD:guard_level(1/2/3),事件缺该字段时默认 3(舰长)
    —— WELCOME_GUARD 本身就代表大航海用户。
    """
    data = raw.get("data", {})
    if not isinstance(data, dict):
        return 0
    nested = data.get("data") if isinstance(data.get("data"), dict) else {}
    pb = nested.get("pb_decoded") if isinstance(nested.get("pb_decoded"), dict) else {}

    pt = _safe_int(pb.get("privilege_type") or nested.get("privilege_type")
                   or data.get("privilege_type") or 0)
    if pt in (1, 2, 3):
        return pt
    if pt == 0 and (pb or nested):
        # INTERACT_WORD_V2 的 pb_decoded 存在但 privilege_type=0 → 真普通观众
        if pb.get("privilege_type") is not None or nested.get("privilege_type") is not None:
            return 0

    gl = _safe_int(data.get("guard_level") or nested.get("guard_level") or 0)
    if gl in (1, 2, 3):
        return gl
    # WELCOME_GUARD 事件类型本身 → 大航海用户兜底按舰长
    cmd = str(data.get("cmd") or "")
    if cmd == "WELCOME_GUARD":
        return 3
    return 0


class WelcomePlugin:
    name = "welcome"

    def __init__(self, cfg, outbound) -> None:
        self._cfg = cfg                    # AppConfig 引用(热更新)
        self._outbound = outbound
        self._bot_uid: int = 0             # 启动后由 BotApp 注入
        self._last_welcome: dict[int, float] = {}   # uid → monotonic(同人冷却)

    # ── 生命周期 ─────────────────────────────────────────

    async def on_start(self) -> None:
        logger.info("进房欢迎插件就绪(同人冷却 %ss)",
                    self._cfg.welcome.user_cooldown_seconds)

    async def on_stop(self) -> None:
        pass

    # ── 事件入口 ─────────────────────────────────────────

    async def on_event(self, event: Event) -> None:
        if not self._cfg.welcome.enabled:
            return
        if event.type not in ("enter", "enter_guard"):
            return

        uid, uname = _extract_enter_user(event.raw)
        if uid <= 0 or not uname:
            logger.debug("进房事件无法解析用户: %s", str(event.raw)[:150])
            return
        if self._bot_uid and uid == self._bot_uid:
            return   # 不欢迎自己

        # 同人冷却(防进出房刷屏;两个事件源同弹同人也只欢迎一次)
        cooldown = self._cfg.welcome.user_cooldown_seconds
        now_mono = time.monotonic()
        if cooldown > 0:
            last = self._last_welcome.get(uid, 0.0)
            if now_mono - last < cooldown:
                return
            self._last_welcome[uid] = now_mono
            if len(self._last_welcome) > _MAX_COOLDOWN_ENTRIES:
                cutoff = now_mono - cooldown * 2
                for k in [k for k, t in self._last_welcome.items() if t < cutoff]:
                    self._last_welcome.pop(k, None)

        # 选模板:V2 的准确等级优先;enter_guard 兜底按舰长
        wcfg = self._cfg.welcome
        level = _extract_privilege_type(event.raw)
        if level == 3:
            template = wcfg.template_captain
        elif level == 2:
            template = wcfg.template_commander
        elif level == 1:
            template = wcfg.template_governor
        else:
            template = wcfg.template_normal

        if not template:
            return   # 模板清空 = 该等级不欢迎
        text = template.replace("{uname}", uname)
        max_len = max(5, wcfg.max_len)
        if len(text) > max_len:
            text = text[:max_len]

        logger.info("[欢迎] %s(uid=%s, level=%s): %s", uname, uid, level, text)
        self._outbound.put(OutboundMessage(
            text=text, reply_uid=None, source="welcome"))   # 欢迎不 @,纯播报