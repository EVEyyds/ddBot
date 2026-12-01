#!/usr/bin/env python3
"""ddBot 入口 — 同时启动机器人与 Web 管理后台(单进程单事件循环)。

装配:配置 → BotApp(弹幕连接/插件/发送队列) → Web(FastAPI/uvicorn)
默认 outbound.dry_run=true:AI 回复只写日志不真的发弹幕。
"""

import asyncio
import logging
import sys

import uvicorn

# ── 崩溃修复(faulthandler 取证:段错误发生在 curl_cffi 的 ws_recv)────────
# bilibili-api 按 curl_cffi→aiohttp→httpx 自动选网络后端;本机装了 curl_cffi
# (akshare/yfinance/yt-dlp 依赖它,不能卸),其 WebSocket 实现
# 在 Python 3.13 + Windows 上随机段错误。强制切到 aiohttp。
# venv 里本无 curl_cffi,此切换是双保险。
from bilibili_api.utils.network import select_client  # noqa: E402
select_client("aiohttp")

import config as config_mod
from bot_app import BotApp
from state import logs


class _RingHandler(logging.Handler):
    """把日志同时写入内存环形缓冲(Web 页面通过 /api/logs 增量拉取)。"""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            logs.append(record, self.format(record))
        except Exception:  # noqa: BLE001
            pass


def setup_logging() -> None:
    # 硬崩溃(C 扩展段错误)连异常钩子都走不到,faulthandler 至少留下各线程
    # 当时的调用栈 —— 参考 Ayabot crashlog 的做法
    try:
        fh = open("faulthandler.log", "a", buffering=1, encoding="utf-8")
        import faulthandler
        faulthandler.enable(fh)
    except OSError:
        pass
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    try:
        f = logging.FileHandler("ddbot.log", encoding="utf-8")
        f.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        handlers.append(f)
    except OSError:
        pass
    ring = _RingHandler()
    ring.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    handlers.append(ring)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


def _pick_free_port(host: str, preferred: int) -> int:
    """端口被占时从 preferred+1 起自动顺延,最多找 100 个。

    返回可用端口;找不到抛 RuntimeError。
    """
    import socket

    def _free(p: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host or "127.0.0.1", p))
                return True
            except OSError:
                return False

    if _free(preferred):
        return preferred
    for p in range(preferred + 1, preferred + 101):
        if _free(p):
            logger = logging.getLogger("ddbot.main")
            logger.warning("端口 %s 被占用,自动改用 %s", preferred, p)
            print(f">> 端口 {preferred} 被占用,自动改用 {p}")
            return p
    raise RuntimeError(
        f"{preferred}~{preferred + 100} 范围内没有可用端口,请手动清理或改 web.port")


async def prepare(result: dict | None = None):
    """装配一切(日志/引导/配置/bot/Web server),供控制台与托盘两种入口共用。

    返回 (bot, server, port);result 字典可选,托盘线程用它取实际端口等信息。
    bot 启动失败不会抛出(Web 照常起);仅端口耗尽等致命错误才抛。
    """
    setup_logging()
    logger = logging.getLogger("ddbot.main")

    # 首次运行:exe/脚本旁边没有 config.yaml 时,释放默认配置
    import os
    if not os.path.exists("config.yaml"):
        from default_config import DEFAULT_CONFIG_YAML
        with open("config.yaml", "w", encoding="utf-8") as f:
            f.write(DEFAULT_CONFIG_YAML)
        logger.info("首次运行,已生成默认配置 config.yaml,请填入直播间号和 API")

    cfg = config_mod.load_config()

    bot = BotApp()
    bot.cfg = cfg

    # Web 与 bot 共用同一个 BotApp 实例(改配置、重启 bot 都走它)
    import web.server as web_server
    web_server.bot_app = bot

    if cfg.bot.room_id <= 0:
        logger.warning("尚未配置直播间号(bot.room_id),bot 暂不启动;请在 Web 页面填写并保存")
    else:
        from auth.credential import resolve_active_credential
        _cred, _uid = resolve_active_credential(cfg, "config.yaml")
        if _cred is None:
            logger.warning("未找到任何 B 站账号凭据,bot 暂不启动;请扫码登录(Web 页面或 python login.py)")
            from state import status
            status.needs_login = True
        else:
            try:
                await bot.start()
            except Exception as exc:  # noqa: BLE001 — 凭据失效等:bot 不启动,Web 照常起
                logger.error("bot 启动失败(Web 管理页面仍可用): %s", exc)
                from state import status
                status.needs_login = True

    port = _pick_free_port(cfg.web.host, cfg.web.port)
    from state import status as _status
    _status.web_port = port
    # 无控制台环境(双击托盘 exe)下 sys.stdout 是 None,uvicorn 的日志
    # 格式器会调 sys.stdout.isatty() 直接炸掉 → 禁用 uvicorn 自带日志配置
    # (我们自己的日志链路不受影响);有控制台时传 uvicorn 默认 dict
    import sys
    from uvicorn.config import LOGGING_CONFIG
    server_cfg = uvicorn.Config(
        web_server.app, host=cfg.web.host, port=port, log_level="warning",
        log_config=None if sys.stdout is None else LOGGING_CONFIG)
    server = uvicorn.Server(server_cfg)
    logger.info("Web 管理后台: http://%s:%s", cfg.web.host, port)
    if result is not None:
        result.update(bot=bot, server=server, port=port, cfg=cfg)
    return bot, server, port


async def main() -> int:
    bot, server, port = await prepare()
    print(f">> Web 管理后台: http://127.0.0.1:{port}  (Ctrl+C 退出)")
    try:
        await server.serve()
    finally:
        await bot.stop()
    return 0


if __name__ == "__main__":
    try:
        _code = asyncio.run(main())
        logging.getLogger("ddbot.main").info("main() 返回,退出码 %s", _code)
        sys.exit(_code)
    except KeyboardInterrupt:
        logging.getLogger("ddbot.main").info("收到 KeyboardInterrupt,退出")
        pass