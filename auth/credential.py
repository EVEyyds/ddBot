"""凭据存取与有效性校验。

credential.json 保存扫码登录得到的全部凭据字段。
- 文件被重新写入(mtime 变化)→ 下次 load 自动用新凭据(热替换,支持
  「凭据失效不退出,重扫后自动恢复」)
- validate 返回三态:True 有效 / False 无效 / None 网络问不到(不下结论)
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Optional

from bilibili_api import Credential

logger = logging.getLogger("ddbot.auth")

CREDENTIAL_FILE = "credential.json"

#: Credential 的全部可持久化字段
_FIELDS = ("sessdata", "bili_jct", "buvid3", "buvid4", "dedeuserid", "ac_time_value")


def credential_path(path: str | Path = CREDENTIAL_FILE) -> Path:
    return Path(path)


def load_credential(path: str | Path = CREDENTIAL_FILE) -> Optional[Credential]:
    """读取凭据。文件不存在/损坏/缺关键字段 → None(不抛异常)。"""
    p = credential_path(path)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("credential.json 读取失败: %s", exc)
        return None
    if not isinstance(data, dict):
        return None
    kwargs = {k: data.get(k) for k in _FIELDS}
    if not kwargs.get("sessdata") or not kwargs.get("bili_jct"):
        # 这两个字段是发弹幕的最低要求,缺了等于没登录
        return None
    return Credential(**kwargs)


def save_credential(credential: Credential, path: str | Path = CREDENTIAL_FILE) -> None:
    """保存凭据(原子写)。扫码成功后调用;文件 mtime 变化即触发热替换。"""
    data = {k: getattr(credential, k, None) or "" for k in _FIELDS}
    p = credential_path(path)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    logger.info("凭据已保存到 %s", p)


def file_mtime(path: str | Path = CREDENTIAL_FILE) -> Optional[float]:
    """凭据文件修改时间;不存在返回 None。热替换轮询用。"""
    p = credential_path(path)
    try:
        return p.stat().st_mtime
    except OSError:
        return None


async def validate_credential(credential: Credential) -> Optional[bool]:
    """校验凭据是否有效。

    三态:True 有效 / False 无效(字段为空、过期或被踢) / None 网络问题问不到。
    None 时调用方不应要求重新扫码——Ayabot 的教训:网络不通时硬说
    「请重新扫码」会让用户白扫一次,扫完还是连不上。
    """
    # 字段为空直接判无效,不发起请求(库的 check_valid 对空凭据不可信)
    if not credential.sessdata or not credential.bili_jct:
        return False
    try:
        return bool(await credential.check_valid())
    except Exception as exc:  # noqa: BLE001 — 网络异常/接口变更都归为"问不到"
        logger.warning("凭据校验请求失败(按网络问题处理): %s", exc)
        return None


# ── 多账号管理 ────────────────────────────────────────────────
# 存储布局:accounts/<uid>/credential.json 每账号一份;
# 根目录 credential.json 是旧版单账号布局,只读兼容(不再新写)。

ACCOUNTS_DIR = "accounts"

#: 校验结果缓存 {uid: (ts, valid, uname)} —— 5 分钟内不重复问 B 站
_validation_cache: dict[str, tuple[float, Optional[bool], str]] = {}
_CACHE_TTL = 300.0


def accounts_root(path: str | Path = ACCOUNTS_DIR) -> Path:
    return Path(path)


def save_account(credential: Credential, uid: str,
                 root: str | Path = ACCOUNTS_DIR) -> Path:
    """保存某账号凭据到 accounts/<uid>/credential.json(原子写)。"""
    uid = str(uid).strip()
    if not uid.isdigit():
        raise ValueError(f"账号 uid 必须是纯数字: {uid!r}")
    data = {k: getattr(credential, k, None) or "" for k in _FIELDS}
    d = accounts_root(root) / uid
    d.mkdir(parents=True, exist_ok=True)
    p = d / "credential.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    _validation_cache.pop(uid, None)   # 新凭据,清掉旧校验缓存
    logger.info("账号 %s 凭据已保存", uid)
    return p


def load_account(uid: str, root: str | Path = ACCOUNTS_DIR) -> Optional[Credential]:
    return load_credential(accounts_root(root) / str(uid) / "credential.json")


def delete_account(uid: str, root: str | Path = ACCOUNTS_DIR) -> bool:
    import shutil
    d = accounts_root(root) / str(uid)
    if not d.exists():
        return False
    shutil.rmtree(d, ignore_errors=True)
    _validation_cache.pop(str(uid), None)
    logger.info("账号 %s 已删除", uid)
    return True


def list_account_uids(root: str | Path = ACCOUNTS_DIR) -> list[str]:
    r = accounts_root(root)
    if not r.exists():
        return []
    out = []
    for d in sorted(r.iterdir()):
        if d.is_dir() and d.name.isdigit() and load_account(d.name, root) is not None:
            out.append(d.name)
    return out


def resolve_active_credential(cfg, config_path: str = "config.yaml") -> tuple[Optional[Credential], str]:
    """按配置解析当前应使用的凭据。

    优先级:cfg.bot.account_uid 指定的账号 → 根目录 credential.json(旧版兼容)
    → 第一个账号目录。返回 (凭据或 None, 实际使用的 uid,空串=无)。
    解析到账号而配置未指定时,会回写配置(config_path)统一管理。
    """
    if getattr(cfg.bot, "account_uid", ""):
        cred = load_account(cfg.bot.account_uid)
        if cred is not None:
            return cred, cfg.bot.account_uid
        logger.warning("配置的账号 %s 无有效凭据,回退到可用账号", cfg.bot.account_uid)
    legacy = load_credential()
    if legacy is not None:
        # 旧版布局的凭据迁入 accounts/<uid>/,统一管理
        uid = str(getattr(legacy, "dedeuserid", "") or "")
        if uid.isdigit():
            try:
                save_account(legacy, uid)
            except Exception as exc:  # noqa: BLE001
                logger.warning("旧凭据迁移失败(继续用根目录文件): %r", exc)
        _remember_active(cfg, uid, config_path)
        return legacy, uid
    uids = list_account_uids()
    if uids:
        _remember_active(cfg, uids[0], config_path)
        return load_account(uids[0]), uids[0]
    return None, ""


def _remember_active(cfg, uid: str, config_path: str) -> None:
    """配置未指定账号时,把解析结果回写配置,保证 Web 显示与实际一致。"""
    if uid and not getattr(cfg.bot, "account_uid", ""):
        try:
            cfg.bot.account_uid = uid
            from config import save_config
            save_config(cfg, config_path)
            logger.info("已将当前使用账号 %s 写入配置", uid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("回写 active 账号失败(不影响运行): %r", exc)


async def get_account_info(uid: str, root: str | Path = ACCOUNTS_DIR) -> dict:
    """某账号的状态信息(带缓存):valid 三态 + uname。"""
    now = time.time()
    cached = _validation_cache.get(uid)
    if cached and now - cached[0] < _CACHE_TTL:
        return {"uid": uid, "valid": cached[1], "uname": cached[2],
                "checked_at": cached[0]}
    cred = load_account(uid, root)
    if cred is None:
        return {"uid": uid, "valid": False, "uname": "", "checked_at": now}
    valid = await validate_credential(cred)
    uname = ""
    if valid:
        try:
            from bilibili_api import user
            u = user.User(uid, credential=cred)
            info = await u.get_user_info()
            uname = str(info.get("name", ""))[:30]
        except Exception as exc:  # noqa: BLE001 — 拿不到昵称不影响状态判断
            logger.debug("获取账号 %s 昵称失败: %r", uid, exc)
    _validation_cache[uid] = (now, valid, uname)
    return {"uid": uid, "valid": valid, "uname": uname, "checked_at": now}
