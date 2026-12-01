#!/usr/bin/env python3
"""ddBot Windows exe 打包脚本(PyInstaller)。

用法:
    .venv/Scripts/python.exe scripts/build_exe.py

产物:dist/ddBot.exe(单文件,双击即运行)
- 首次运行自动在 exe 旁生成默认 config.yaml
- 已有 config.yaml / accounts/ 的目录,配置与登录态原样复用
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CMD = [
    sys.executable, "-m", "PyInstaller",
    "--name", "ddBot",
    "--onefile",
    "--noconsole",          # 托盘版:双击无命令行窗口(看日志用同目录 ddbot.log)
    "--noconfirm",
    "--clean",
    # bilibili_api 的 API 定义是包内数据文件(api/*.json),必须整体收集
    "--collect-all", "bilibili_api",
    # uvicorn 的 loops/protocols 是运行时动态选择的,常规分析扫不全
    "--collect-all", "uvicorn",
    # Web 前端单页(onefile 下解压到 _MEIPASS/web/static)
    "--add-data", f"{ROOT / 'web' / 'static'};web/static",
    "--hidden-import", "qrcode",
    "--hidden-import", "websockets",
    # 托盘(pystray 的 Windows 后端是动态导入的)
    "--hidden-import", "pystray._win32",
    str(ROOT / "tray_app.py"),
]


def main() -> int:
    print("=" * 50)
    print("ddBot 打包(PyInstaller onefile)")
    print("=" * 50)
    print(" ".join(CMD[2:]))
    print()
    result = subprocess.run(CMD, cwd=str(ROOT))
    if result.returncode != 0:
        print("\n[!] 打包失败,见上方输出")
        return result.returncode
    exe = ROOT / "dist" / "ddBot.exe"
    size = exe.stat().st_size / 1024 / 1024 if exe.exists() else 0
    print(f"\n[OK] 打包完成: {exe} ({size:.1f} MB)")
    print("部署:把 ddBot.exe 拷到任意目录,双击运行;")
    print("     已有的 config.yaml / accounts/ 拷到同目录即可复用全部配置和登录态。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
