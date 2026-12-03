"""Web 管理后台 API。

安全模型:默认只监听 127.0.0.1(本机,免密);config.web.host 改成非本机
地址时必须设置 password,此后所有 /api/* 请求都要带 X-Token 头
(值为 sha256(password) 前 16 位,页面登录一次存 localStorage)。

路由一览:
  GET  /                    单页前端
  GET  /api/status          运行状态
  GET  /api/config          读配置(api_key 打码)
  POST /api/config          保存配置(热生效;room_id 变更自动重启 bot)
  GET  /api/logs?after=N    增量日志
  GET  /api/danmaku/dates   有弹幕记录的日期
  GET  /api/danmaku         弹幕记录(倒序分页)
  POST /api/login/start     生成扫码登录二维码(base64 PNG)
  GET  /api/login/poll      轮询扫码状态
  POST /api/bot/restart     手动重启 bot 管线
  POST /api/auth            密码换 token
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import time
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from auth.credential import save_credential, validate_credential
from auth.login import DONE, QrLoginSession, POLL_INTERVAL
from config import (config_from_dict, save_config, PKConfig, WelcomeConfig,
                    GiftStatsConfig)
from state import logs, status

logger = logging.getLogger("ddbot.web")

app = FastAPI(title="ddBot")

#: main.py 装配时注入
bot_app = None            # bot_app.BotApp
#: 配置保存完成后的回调(托盘版用它即时刷新菜单;由 tray_app 注入)
on_config_saved = None

#: api_key 打码占位:GET 返回它,POST 收到它表示"保持原值不变"
_KEY_MASK = "___KEEP___"

#: 扫码登录会话(同一时间只有一个)
_qr_session: Optional[QrLoginSession] = None
_qr_task: Optional[asyncio.Task] = None
_qr_result: dict = {}     # {"state": ..., "png": base64 或 None, "error": ...}


def _token_for(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()[:16]


def _check_auth(x_token: Optional[str]) -> None:
    """配置了密码(或监听非本机)时校验 token。"""
    cfg = bot_app.cfg
    if cfg is None:
        return
    host = (cfg.web.host or "").strip()
    needs_auth = bool(cfg.web.password) or host not in ("127.0.0.1", "localhost", "")
    if not needs_auth:
        return
    if not cfg.web.password:
        raise HTTPException(401, "监听非本机地址必须配置 web.password")
    if x_token != _token_for(cfg.web.password):
        raise HTTPException(401, "未登录或密码错误")


# ── 页面 ─────────────────────────────────────────────────────

def _static_dir() -> Path:
    """前端静态目录,兼容源码运行与 PyInstaller onefile。

    onefile 模式下资源被解压到 sys._MEIPASS 临时目录,
    打包脚本用 --add-data "web/static;web/static" 放到同构路径下。
    """
    import sys
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / "web" / "static"


@app.get("/")
async def index():
    return FileResponse(_static_dir() / "index.html")


# ── 状态 ─────────────────────────────────────────────────────

@app.get("/api/status")
async def api_status(x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    cfg = bot_app.cfg
    ep = cfg.llm.active_endpoint() if cfg else None
    return {
        **status.snapshot(),
        "running": bot_app.running,
        "bot_name": cfg.bot.bot_name if cfg else "",
        "trigger": cfg.bot.bot_name if cfg else "",
        "dry_run": cfg.outbound.dry_run if cfg else True,
        "llm_active": cfg.llm.active if cfg else "",
        "llm_model": ep.model if ep else "",
        "program_restart_required": bot_app.program_restart_required,
    }


# ── 配置 ─────────────────────────────────────────────────────

@app.get("/api/config")
async def api_config_get(x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    data = asdict(bot_app.cfg)
    for ep in data.get("llm", {}).get("apis", {}).values():
        if ep.get("api_key"):
            ep["api_key"] = _KEY_MASK
    # 内置默认提示词附加段:前端预填进输入框,用户在默认基础上改
    from llm.base import DEFAULT_PROMPT_SUFFIX
    data["llm_prompt_default"] = DEFAULT_PROMPT_SUFFIX
    return data


@app.get("/api/defaults")
async def api_defaults(x_token: Optional[str] = Header(default=None)):
    """内置默认模板(恢复默认按钮用)——从 dataclass 默认值生成,不读用户配置。"""
    _check_auth(x_token)
    return {
        "pk": asdict(PKConfig()),
        "welcome": asdict(WelcomeConfig()),
        "gift_stats": asdict(GiftStatsConfig()),
    }


@app.post("/api/config")
async def api_config_post(request: Request,
                          x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    body = await request.json()
    old = bot_app.cfg

    # api_key 打码还原:收到占位符表示保持原值
    apis = body.get("llm", {}).get("apis", {})
    for name, ep in apis.items():
        if ep.get("api_key") == _KEY_MASK:
            old_ep = old.llm.apis.get(name)
            ep["api_key"] = old_ep.api_key if old_ep else ""

    try:
        new_cfg = config_from_dict(body)
    except Exception as exc:  # noqa: BLE001 — 校验错误转 400
        raise HTTPException(400, str(exc))

    # web 段变更 → 改完要重启整个程序(uvicorn 端口改不了正在跑的)
    web_changed = (new_cfg.web.host != old.web.host
                   or new_cfg.web.port != old.web.port
                   or new_cfg.web.password != old.web.password)
    room_changed = new_cfg.bot.room_id != old.bot.room_id

    save_config(new_cfg, bot_app.config_path)
    bot_app.cfg = new_cfg
    bot_app.program_restart_required = web_changed

    result = {"saved": True, "web_changed": web_changed}
    if room_changed and bot_app.running:
        # 房间号变了,平滑重启 bot 管线(新配置已生效)
        try:
            await bot_app.restart()
            result["bot_restarted"] = True
        except Exception as exc:  # noqa: BLE001
            result["bot_restarted"] = False
            result["error"] = f"bot 重启失败: {exc}"
            logger.error("配置保存后 bot 重启失败: %r", exc)
    # 事件驱动:通知托盘即时刷新菜单(房间号变化后 1 秒内可见)
    if on_config_saved is not None:
        try:
            on_config_saved()
        except Exception as exc:  # noqa: BLE001
            logger.warning("配置保存回调(托盘刷新)异常: %r", exc)
    return result


# ── 日志 ─────────────────────────────────────────────────────

@app.get("/api/logs")
async def api_logs(after: int = 0, x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    items, latest = logs.after(after)
    return {"items": items, "latest": latest}


# ── 弹幕记录 ─────────────────────────────────────────────────

@app.get("/api/danmaku/dates")
async def api_danmaku_dates(x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    if bot_app.store is None:
        return []
    return [{"date": d, "count": n} for d, n in bot_app.store.list_dates()]


@app.get("/api/danmaku")
async def api_danmaku(date: str = "", limit: int = 100, before_id: int = 0,
                      x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    if bot_app.store is None:
        return {"items": []}
    rows = bot_app.store.query(date=date, limit=min(limit, 500),
                               before_id=before_id)
    return {"items": rows}


# ── B 站账号管理 ─────────────────────────────────────────────

@app.get("/api/accounts")
async def api_accounts(x_token: Optional[str] = Header(default=None)):
    """账号列表(含有效性检测,5 分钟缓存)。"""
    _check_auth(x_token)
    from auth.credential import get_account_info, list_account_uids
    uids = list_account_uids()
    active = bot_app.cfg.bot.account_uid if bot_app.cfg else ""
    infos = await asyncio.gather(*(get_account_info(u) for u in uids))
    items = []
    for info in infos:
        item = dict(info)
        item["active"] = (info["uid"] == active)
        items.append(item)
    return {"items": items, "active": active}


@app.post("/api/accounts/select")
async def api_accounts_select(request: Request,
                              x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    body = await request.json()
    uid = str(body.get("uid", "")).strip()
    from auth.credential import load_account
    if load_account(uid) is None:
        raise HTTPException(404, f"账号 {uid} 不存在")
    bot_app.cfg.bot.account_uid = uid
    save_config(bot_app.cfg, bot_app.config_path)
    restarted = False
    error = ""
    if bot_app.running:
        try:
            await bot_app.restart()
            restarted = True
        except Exception as exc:  # noqa: BLE001
            error = f"切换后 bot 重启失败: {exc}"
            logger.error(error)
    return {"selected": uid, "restarted": restarted, "error": error}


@app.delete("/api/accounts/{uid}")
async def api_accounts_delete(uid: str,
                              x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    from auth.credential import delete_account
    if not delete_account(uid):
        raise HTTPException(404, f"账号 {uid} 不存在")
    was_active = (bot_app.cfg.bot.account_uid == uid)
    if was_active:
        bot_app.cfg.bot.account_uid = ""   # 回退到自动解析
        save_config(bot_app.cfg, bot_app.config_path)
        if bot_app.running:
            try:
                await bot_app.restart()   # 必须换凭据,重启解析下一个可用账号
            except Exception as exc:  # noqa: BLE001
                logger.error("删除账号后 bot 重启失败: %r", exc)
    return {"deleted": uid, "was_active": was_active}


# ── 礼物统计 ─────────────────────────────────────────────────

@app.get("/api/gift/summary")
async def api_gift_summary(scope: str = "today",
                           x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    if bot_app.store is None:
        return {"yuan": 0, "num": 0, "events": 0, "blindbox_profit": 0,
                "blindbox_cost": 0, "blindbox_value": 0}
    return bot_app.store.gift_summary(scope)


@app.get("/api/gift/top")
async def api_gift_top(scope: str = "today", limit: int = 20,
                       x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    if bot_app.store is None:
        return []
    return bot_app.store.gift_top(scope, min(limit, 100))


@app.get("/api/gift/records")
async def api_gift_records(limit: int = 50, before_id: int = 0,
                           x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    if bot_app.store is None:
        return {"items": []}
    return {"items": bot_app.store.gift_records(min(limit, 200), before_id)}


# ── 扫码登录 ─────────────────────────────────────────────────

@app.post("/api/login/start")
async def api_login_start(x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    global _qr_session, _qr_task

    async def _run() -> None:
        global _qr_session
        try:
            session = QrLoginSession()
            _qr_session = session
            await session.start()
            _qr_result.update({
                "state": "scan",
                "png": base64.b64encode(session.qr_png()).decode("ascii"),
                "error": "",
            })
            http = None
            from aiohttp import ClientSession
            async with ClientSession() as http:
                last = ""
                while True:
                    await asyncio.sleep(POLL_INTERVAL)
                    state = await session.poll(http)
                    if state != last:
                        _qr_result["state"] = state
                        last = state
                    if state == DONE:
                        credential = session.take_credential()
                        # 存入 accounts/<uid>/,多账号统一管理
                        uid = str(getattr(credential, "dedeuserid", "") or "")
                        valid = await validate_credential(credential)
                        if uid.isdigit():
                            from auth.credential import save_account
                            save_account(credential, uid)
                            # 首次登录或原账号失效时,自动启用新账号
                            if not bot_app.cfg.bot.account_uid:
                                bot_app.cfg.bot.account_uid = uid
                                save_config(bot_app.cfg, bot_app.config_path)
                        else:
                            save_credential(credential)   # 兜底:旧布局
                        _qr_result.update({
                            "state": "done",
                            "valid": valid,
                            "uid": uid,
                            "png": None,
                        })
                        status.needs_login = False
                        # 凭据更新,bot 平滑重启以加载新凭据
                        if bot_app.running:
                            try:
                                await bot_app.restart()
                            except Exception as exc:  # noqa: BLE001
                                logger.error("扫码后 bot 重启失败: %r", exc)
                        break
                    if state == "timeout":
                        await session.start()
                        _qr_result["png"] = base64.b64encode(
                            session.qr_png()).decode("ascii")
                        _qr_result["state"] = "scan"
                        last = ""
        except Exception as exc:  # noqa: BLE001
            logger.error("扫码登录异常: %r", exc)
            _qr_result.update({"state": "error", "error": str(exc), "png": None})

    if _qr_task is not None and not _qr_task.done():
        raise HTTPException(409, "已有扫码会话进行中")
    _qr_result.clear()
    _qr_result.update({"state": "starting", "png": None, "error": ""})
    _qr_task = asyncio.create_task(_run())
    return {"started": True}


@app.get("/api/login/poll")
async def api_login_poll(x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    return dict(_qr_result)


@app.post("/api/login/cancel")
async def api_login_cancel(x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    global _qr_task
    if _qr_task is not None and not _qr_task.done():
        _qr_task.cancel()
    _qr_task = None
    _qr_result.clear()
    _qr_result.update({"state": "idle", "png": None, "error": ""})
    return {"cancelled": True}


# ── 手动重启 ─────────────────────────────────────────────────

@app.post("/api/bot/restart")
async def api_bot_restart(x_token: Optional[str] = Header(default=None)):
    _check_auth(x_token)
    try:
        await bot_app.restart()
        return {"restarted": True}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"重启失败: {exc}")


# ── 密码换 token ─────────────────────────────────────────────

@app.post("/api/auth")
async def api_auth(request: Request):
    cfg = bot_app.cfg
    body = await request.json()
    password = str(body.get("password", ""))
    if not cfg or not cfg.web.password or password != cfg.web.password:
        raise HTTPException(401, "密码错误")
    return {"token": _token_for(password)}
