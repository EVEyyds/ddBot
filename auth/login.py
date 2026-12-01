"""扫码登录核心逻辑 — CLI(login.py)与 Web(/api/login/*)共用。

不再走 bilibili-api 的 QrCodeLogin 状态机(其 WEB 分支从 poll 响应的
url 查询串里解析 cookie,2026-12 实测解析结果为空,库已冻结无人修),
直接对接 B 站原始接口:

1. GET /x/passport-login/web/qrcode/generate → {qrcode_key, url}
2. 渲染 url 为二维码(图片字节自己生成,终端串用 qrcode 库)
3. GET /x/passport-login/web/qrcode/poll?qrcode_key=… 轮询
   - 86101 未扫 / 86090 已扫未确认 / 86038 过期 / 0 成功
4. 成功后 cookie 来源(两路兜底):
   a. 响应 url 的查询串(官方 crossDomain 跳转链接,通常带全套 cookie)
   b. 查询串缺字段时,GET 该 url 跟随重定向,从 Set-Cookie 收割
5. 构造 bilibili_api.Credential 并保存
"""

from __future__ import annotations

import asyncio
import logging
import urllib.parse
from typing import Callable, Optional

import aiohttp

logger = logging.getLogger("ddbot.auth")

GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
SOURCE = "main-fe-header"

#: 轮询间隔(秒)
POLL_INTERVAL = 1.0

#: 状态常量(与 auth.login 对外口径一致)
SCAN, CONFIRM, TIMEOUT, DONE = "scan", "confirm", "timeout", "done"

#: B 站 passport 接口有风控:无浏览器头的裸请求直接 412(实测)。
#: 与 bilibili-api 默认 UA 保持一致。
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
    ),
    "Referer": "https://www.bilibili.com/",
}


def render_qr_png(content: str) -> bytes:
    """把登录 url 渲染成 PNG 字节。qrcode 库只在需要时导入。"""
    import io

    import qrcode
    img = qrcode.make(content)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class QrLoginSession:
    """一次扫码登录会话。

    用法(CLI):
        session = QrLoginSession()
        await session.start()
        open("qr.png", "wb").write(session.qr_png())
        while True:
            state = await session.poll()
            if state == DONE: credential = session.take_credential()
    """

    def __init__(self) -> None:
        self._qrcode_key: str = ""
        self._qr_content: str = ""      # 二维码指向的登录 url
        self._credential = None         # bilibili_api.Credential,成功后赋值
        self._last_raw: Optional[dict] = None  # 最近一次 poll 原始响应(调试用)

    async def start(self, http: Optional[aiohttp.ClientSession] = None) -> None:
        """生成新二维码(过期后可再次调用重新生成)。"""
        own = http is None
        session = http or aiohttp.ClientSession()
        try:
            async with session.get(
                GENERATE_URL, params={"source": SOURCE}, headers=_HEADERS
            ) as resp:
                data = (await resp.json())["data"]
        finally:
            if own:
                await session.close()
        self._qrcode_key = data["qrcode_key"]
        self._qr_content = data["url"]
        self._credential = None
        logger.info("扫码二维码已生成")

    # ── 渲染 ──────────────────────────────────────────────

    def qr_png(self) -> bytes:
        """二维码 PNG 字节(图片展示用)。"""
        return render_qr_png(self._qr_content)

    def qr_url(self) -> str:
        """二维码指向的登录 url。"""
        return self._qr_content

    # ── 轮询 ──────────────────────────────────────────────

    async def poll(self, http: Optional[aiohttp.ClientSession] = None) -> str:
        """查询一次登录状态,返回 SCAN/CONFIRM/TIMEOUT/DONE 之一。

        DONE 时凭据已就绪,可 take_credential()。
        """
        own = http is None
        session = http or aiohttp.ClientSession()
        try:
            async with session.get(
                POLL_URL,
                params={"qrcode_key": self._qrcode_key, "source": SOURCE},
                headers=_HEADERS,
            ) as resp:
                raw = await resp.json()
        finally:
            if own:
                await session.close()

        self._last_raw = raw
        # 两层结构:顶层 code 是请求状态,登录状态在 data.code 里
        # (86101 未扫 / 86090 已扫未确认 / 86038 过期 / 0 成功)
        if raw.get("code") not in (None, 0):
            logger.warning("poll 请求异常: code=%s %s", raw.get("code"), str(raw)[:150])
            return SCAN
        data = raw.get("data") or {}
        code = data.get("code")
        if code == 86101:
            return SCAN
        if code == 86090:
            return CONFIRM
        if code == 86038:
            return TIMEOUT
        if code == 0:
            self._credential = await self._extract_credential(data)
            return DONE
        # 未知 code:按未扫处理并记日志,别让奇怪的响应打断轮询
        logger.warning("poll 返回未知 code=%s: %s", code, str(raw)[:200])
        return SCAN

    # ── 凭据提取 ──────────────────────────────────────────

    async def _extract_credential(self, data: dict):
        """从成功响应里提取 cookie,构造 Credential。

        主路:解析 data.url 查询串;兜底:GET url 收割 Set-Cookie。
        """
        from bilibili_api import Credential

        values: dict[str, str] = {}
        url = data.get("url", "")
        logger.info("登录成功响应字段: %s", sorted(data.keys()))
        logger.info("登录跳转 url: %s", url[:200])
        if "?" in url:
            for pair in url.split("?", 1)[1].split("&"):
                key, _, value = pair.partition("=")
                values[key.upper()] = urllib.parse.unquote(value)

        if not values.get("SESSDATA"):
            # 查询串没带 cookie(B 站改过格式)→ 逐跳跟随重定向收 Set-Cookie
            got = await _harvest_cookies_via_redirect(url)
            logger.info("跳转收割到 cookie 字段: %s", sorted(got.keys()))
            for key, value in got.items():
                values.setdefault(key.upper(), value)

        logger.info(
            "登录 cookie 提取:SESSDATA=%s bili_jct=%s DedeUserID=%s(ac_time_value 取自 refresh_token)",
            "有" if values.get("SESSDATA") else "无",
            "有" if values.get("BILI_JCT") else "无",
            "有" if values.get("DEDEUSERID") else "无",
        )
        if not values.get("SESSDATA"):
            # 完整转储原始响应,便于排查响应结构变化
            try:
                from pathlib import Path
                Path("qrcode_fail_debug.json").write_text(
                    str(data), encoding="utf-8")
                logger.info("原始响应已写入 qrcode_fail_debug.json")
            except OSError:
                pass
            raise RuntimeError(
                "扫码成功但未能提取登录 cookie,响应结构可能又变了;"
                "原始响应见 qrcode_fail_debug.json")

        return Credential(
            sessdata=values.get("SESSDATA", ""),
            bili_jct=values.get("BILI_JCT", ""),
            buvid3=values.get("BUVID3", ""),
            dedeuserid=values.get("DEDEUSERID", ""),
            ac_time_value=data.get("refresh_token", "") or None,
        )

    def raw_last_response(self) -> Optional[dict]:
        """最近一次 poll 的原始响应(问题排查用)。"""
        return self._last_raw

    def take_credential(self):
        """取走登录凭据(poll 返回 DONE 之后调用)。"""
        assert self._credential is not None, "登录尚未完成"
        credential = self._credential
        self._credential = None
        return credential


async def _harvest_cookies_via_redirect(url: str) -> dict[str, str]:
    """逐跳 GET 跳转 url(手动跟随),收集每一跳的 Set-Cookie。

    crossDomain 跳转链会途经 bilibili.com / biligame.com 等多个域,
    cookie 分布在每一跳的响应头里,必须手动跟才能全收。
    """
    got: dict[str, str] = {}
    if not url:
        return got
    try:
        current = url
        async with aiohttp.ClientSession() as session:
            for _ in range(10):  # 最多 10 跳,防循环
                async with session.get(
                    current, allow_redirects=False, headers=_HEADERS
                ) as resp:
                    for raw_cookie in resp.headers.getall("Set-Cookie", []):
                        first = raw_cookie.split(";", 1)[0]
                        key, _, value = first.partition("=")
                        if key.strip() and value:
                            got[key.strip()] = value.strip()
                    location = resp.headers.get("Location")
                    if location and resp.status in (301, 302, 303, 307, 308):
                        current = urllib.parse.urljoin(current, location)
                        continue
                    break
    except Exception as exc:  # noqa: BLE001 — 兜底路径,失败不影响主流程
        logger.warning("跟随跳转收割 cookie 失败: %s", exc)
    return got


async def run_login_until_done(
    session: QrLoginSession,
    on_state: Callable[[str], None] = lambda s: None,
    max_minutes: float = 10.0,
) -> Optional[object]:
    """阻塞式登录:轮询直到成功或超过 max_minutes。

    二维码过期自动重新生成。返回 None 表示超时放弃。
    on_state 会在每次状态变化时被调用(scan/confirm/timeout/done)。
    """
    async with aiohttp.ClientSession() as http:
        await session.start(http)
        on_state(SCAN)
        last: str = SCAN
        deadline = asyncio.get_event_loop().time() + max_minutes * 60
        while asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(POLL_INTERVAL)
            state = await session.poll(http)
            if state != last:
                on_state(state)
                last = state
            if state == DONE:
                return session.take_credential()
            if state == TIMEOUT:
                await session.start(http)
                on_state(SCAN)
                last = SCAN
    return None
