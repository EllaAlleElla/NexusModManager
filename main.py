"""
Steam 启动项接管器 & 管理器主入口
支持两种运行模式：
1. 普通启动：`python main.py` -> 启动本地 Mod 管理器界面（优先以 Edge/Chrome App 独立窗口打开，无需手动记网址）
2. Steam 启动项模式：`pythonw launch_game.py --game-id <ID> %command%`
   将管理器设置为 Steam 启动项后，点击 Steam“开始游戏”会先弹出 Mod 管理器让玩家切换预设/管理模组；
   玩家在管理器里点击「启动游戏」后运行原游戏启动项，或关闭管理器窗口时按需放行原命令。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import time
import webbrowser
from pathlib import Path

from mod_manager.server import start_server


def open_desktop_window_or_browser(url: str) -> OptionalProc:
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    roots = [Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
             Path(os.environ.get("ProgramFiles", r"C:\Program Files")), local]
    for relative in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
        for root in roots:
            browser_exe = root / relative
            if browser_exe.is_file():
                # 单独的用户目录避免已有浏览器进程接管窗口并沿用其扩展。
                profile = local / "UnifiedSteamModManager" / "WebUI" / browser_exe.stem
                return subprocess.Popen([
                    str(browser_exe), f"--user-data-dir={profile}", "--disable-extensions",
                    "--disable-features=Translate,msEdgeTranslate",
                    "--no-first-run", "--no-default-browser-check", "--disable-background-mode",
                    f"--app={url}", "--window-size=1420,900",
                ])
    print("未找到 Edge 或 Chrome，默认浏览器可能会加载扩展。")
    webbrowser.open(url)
    return None


OptionalProc = subprocess.Popen | None


def run_window(server, url: str, no_browser: bool = False) -> None:
    try:
        if not no_browser:
            open_desktop_window_or_browser(url)
        # 浏览器可能复用已有进程。用页面的定期请求判断窗口是否仍在使用。
        while True:
            with server.activity_lock:
                if not no_browser and not server.active_requests and time.monotonic() - server.last_seen >= 180:
                    break
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        server.watcher.stop()
        server.shutdown()
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Steam & Nexus Mod Manager")
    parser.add_argument("--port", type=int, default=18945)
    parser.add_argument("--game-id", type=str, default="", help="指定默认打开的游戏配置 ID")
    parser.add_argument("--steam-mode", action="store_true", help="由 Steam 启动项拉起时的标志")
    parser.add_argument("--no-browser", action="store_true")
    args, unknown = parser.parse_known_args()

    app_root = Path(__file__).resolve().parent
    server = start_server(app_root, port=args.port)
    if args.game_id:
        server.service.store.global_config.active_game_id = args.game_id
        server.service.store.save_global_config()

    url = f"http://127.0.0.1:{server.server_port}/"
    if args.steam_mode:
        server.service.steam_session_id = args.game_id
        server.service.steam_command = unknown
        url += "?steam=1"

    print(f"Mod 管理器已运行: {url}")
    print("请保持此窗口打开。按 Ctrl+C 停止服务。")
    run_window(server, url, args.no_browser)


if __name__ == "__main__":
    main()
