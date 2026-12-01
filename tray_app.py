"""ddBot 托盘版入口(打包 exe 用)。

双击运行:无控制台窗口,机器人与 Web 后台在后台线程跑,
任务栏右下角托盘图标,右键菜单:
  - 打开管理后台(左键单击图标同样生效)——自动按实际端口开浏览器
  - 退出

依赖:pystray、pillow(仅托盘版需要;开发时用 `python main.py` 即可,无需安装)。
"""

import sys
import threading
import webbrowser


def _make_icon_image():
    """程序化生成托盘图标(圆角蓝底 + dd 字样),不依赖外部图片文件。"""
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([2, 2, 62, 62], radius=14, fill=(37, 99, 235, 255))
    try:
        font = ImageFont.load_default(size=26)
    except TypeError:   # 老版 Pillow 不支持 size 参数
        font = ImageFont.load_default()
    d.text((32, 32), "dd", fill=(255, 255, 255, 255), anchor="mm", font=font)
    return img


class _AppState:
    """托盘线程与服务器线程之间的共享状态。"""

    def __init__(self) -> None:
        self.port = None
        self.server = None
        self.bot = None
        self.thread = None
        self.failed = ""

    @property
    def room_label(self) -> str:
        """当前监听的房间号(Web 改房间后自动跟随)。"""
        try:
            rid = self.bot.cfg.bot.room_id
        except AttributeError:
            rid = None
        return f"监听房间号: {rid if rid else '未配置'}"


state = _AppState()


def _server_thread() -> None:
    """后台线程:跑完整的机器人 + Web 服务(asyncio 事件循环属于本线程)。"""
    import asyncio

    try:
        from main import prepare
    except Exception as exc:  # noqa: BLE001 — 打包缺模块等,图标上无法看日志
        state.failed = f"程序初始化失败: {exc!r}\n请查看同目录下的 ddbot.log"
        return

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        result: dict = {}
        bot, server, port = loop.run_until_complete(prepare(result))
        state.port = port
        state.server = server
        state.bot = bot
        # 启动完成,自动打开一次管理页面(仅托盘版;控制台模式不弹浏览器)
        try:
            import os
            os.startfile(f"http://127.0.0.1:{port}")   # noqa: S606
        except Exception:  # noqa: BLE001 — 打不开就靠用户点托盘
            pass
        loop.run_until_complete(server.serve())
    except Exception as exc:  # noqa: BLE001 — 如端口耗尽
        # 异常必须落日志:托盘无控制台,这里吞掉就永远查不到原因
        import logging
        import traceback
        logging.getLogger("ddbot.tray").error(
            "启动异常: %r\n%s", exc, traceback.format_exc())
        state.failed = f"启动失败: {exc!r}\n请查看同目录下的 ddbot.log"
        return
    finally:
        # 正常退出路径:serve() 因 should_exit 返回后,收尾 bot
        try:
            if state.bot is not None:
                loop.run_until_complete(state.bot.stop())
        except Exception:  # noqa: BLE001
            pass


def _open_panel(icon=None, item=None) -> None:
    port = state.port or 19800
    url = f"http://127.0.0.1:{port}"
    opened = False
    try:
        # Windows 下 os.startfile 最可靠;webbrowser 在 noconsole 环境常静默失败
        import os
        os.startfile(url)   # noqa: S606
        opened = True
    except Exception:  # noqa: BLE001
        try:
            opened = webbrowser.open(url)
        except Exception:  # noqa: BLE001
            opened = False
    if not opened and icon is not None:
        try:
            icon.notify(f"请手动访问 {url}", "ddBot 管理后台")
        except Exception:  # noqa: BLE001
            pass


def _exit_app(icon, item) -> None:
    server = state.server
    if server is not None:
        server.should_exit = True   # 让 serve() 返回,后台线程自行收尾
    if state.thread is not None:
        state.thread.join(timeout=15)
    icon.stop()


def main() -> int:
    try:
        import pystray
    except ImportError:
        print("托盘版需要 pystray/pillow: pip install pystray pillow")
        return 1

    state.thread = threading.Thread(target=_server_thread, daemon=True,
                                    name="ddbot-server")
    state.thread.start()

    def _build_menu() -> pystray.Menu:
        """每次构建新 Menu 对象,房间号作为静态字符串直接写死。
        pystray/Win32 的动态文字+update_menu() 存在"不点击一次就不重算"
        的怪癖,整体重建是最可靠的方式。"""
        return pystray.Menu(
            pystray.MenuItem(state.room_label, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("打开管理后台", _open_panel, default=True),
            pystray.MenuItem("退出", _exit_app),
        )

    def _rebuild_menu_now() -> None:
        """立即重建菜单(Web 保存配置后的事件驱动刷新)。"""
        import logging
        logging.getLogger("ddbot.tray").info("托盘菜单重建: %s", state.room_label)
        try:
            icon.menu = _build_menu()
            icon.update_menu()
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("ddbot.tray").warning("托盘菜单重建失败: %r", exc)

    icon = pystray.Icon("ddBot", _make_icon_image(), "ddBot — B站直播间AI弹幕机器人",
                        _build_menu())

    # 事件驱动:Web 保存配置 → 立即重建菜单(挂到 web.server 的回调上)
    # 监视兜底:每 1 秒对比标签,任何来源的变化(如手动改配置文件)都重建
    def _menu_sync():
        import time
        last = state.room_label
        while icon.visible:
            time.sleep(1)
            cur = state.room_label
            if cur != last:
                last = cur
                _rebuild_menu_now()

    threading.Thread(target=_menu_sync, daemon=True,
                     name="ddbot-menu-sync").start()
    try:
        import web.server as web_server
        web_server.on_config_saved = _rebuild_menu_now
    except Exception:  # noqa: BLE001 — 不影响托盘运行
        pass
    icon.run()
    # 托盘退出后,若后台线程仍卡住(极端情况),强制结束
    if state.thread is not None and state.thread.is_alive():
        import os
        os._exit(0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
