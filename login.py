#!/usr/bin/env python3
"""ddBot 扫码登录 CLI。

用法:
    python login.py                    # 终端打印二维码
    python login.py --qr-image qr.png  # 同时把二维码保存为图片(终端显示不佳时用)

流程:打印/保存二维码 → B 站 App 扫码确认 → 凭据存 credential.json → 校验。
凭据失效后再跑一次即可。
"""

import argparse
import asyncio
import logging
import sys

from auth.credential import save_credential, validate_credential
from auth.login import QrLoginSession, run_login_until_done

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("ddbot.login")


_STATE_TEXT = {
    "scan": "等待扫码…(请用 B 站 App 扫描二维码)",
    "confirm": "已扫码,请在手机上确认登录…",
    "timeout": "二维码已过期,重新生成…",
}


async def main() -> int:
    parser = argparse.ArgumentParser(description="ddBot 扫码登录")
    parser.add_argument("--qr-image", default="",
                        help="二维码保存路径(如 qr.png);留空则只打印终端二维码")
    args = parser.parse_args()

    session = QrLoginSession()

    def save_qr_image() -> None:
        if args.qr_image:
            try:
                with open(args.qr_image, "wb") as f:
                    f.write(session.qr_png())
                print(f">> 二维码图片已保存: {args.qr_image}")
            except Exception as exc:  # noqa: BLE001
                logger.warning("保存二维码图片失败: %s", exc)

    def on_state(state: str) -> None:
        if state == "scan":
            save_qr_image()
        text = _STATE_TEXT.get(state)
        if text:
            print(f"\n>> {text}")

    print("=" * 50)
    print("ddBot 扫码登录")
    print("=" * 50)
    print("\n正在获取二维码…\n")

    credential = await run_login_until_done(session, on_state=on_state)
    if credential is None:
        print("\n登录超时,请重试:python login.py")
        return 1

    print("\n>> 登录成功!正在保存凭据…")
    # 存入 accounts/<uid>/(与 Web 扫码同一逻辑),否则多账号模式下
    # resolve_active_credential 优先读 accounts/,CLI 登录会"保存成功但不生效"
    uid = str(getattr(credential, "dedeuserid", "") or "")
    if uid.isdigit():
        from auth.credential import save_account
        save_account(credential, uid)
        print(f">> 已保存账号 {uid}")
    else:
        save_credential(credential)

    print(">> 正在校验凭据有效性…")
    valid = await validate_credential(credential)
    if valid is True:
        print(">> 凭据校验通过,可以启动机器人了:python main.py")
        print(">> (若 Web 页面里启用的是其他账号,请在管理后台切换或清除 account_uid)")
    elif valid is None:
        print("!! 暂时无法连接 B 站校验(网络问题),凭据已保存;若启动后提示登录失效再重扫")
    else:
        print("!! 凭据校验未通过,请重新运行 python login.py")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\n已取消")
        sys.exit(1)
