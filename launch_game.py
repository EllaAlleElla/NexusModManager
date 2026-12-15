"""
Steam 启动项专用接管脚本：
在 Steam 游戏属性 -> 启动选项中填写管理器给出的命令行（末尾含 %command%）。
Steam 启动时会先拉起 Mod 管理器，玩家在管理器里启停模组、切换预设并点击“启动游戏”，
或选择“管理完成后直接拉起原游戏命令”。
"""
from __future__ import annotations

import argparse
import errno
from pathlib import Path

from mod_manager.server import start_server
from main import run_window
from mod_manager.service import ModManagerService


def main() -> None:
    parser = argparse.ArgumentParser(description="Steam Mod Manager Launch Wrapper")
    parser.add_argument("--game-id", required=True)
    parser.add_argument("--port", type=int, default=18945)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    remainder = args.command

    app_root = Path(__file__).resolve().parent
    # 从管理器请求 Steam 后，直接放行本次 %command%，不再打开管理窗口。
    service = ModManagerService(app_root)
    if remainder and service.consume_steam_request(args.game_id):
        service.run_steam_command(remainder).wait()
        return
    try:
        server = start_server(app_root, port=args.port)
    except OSError as exc:
        if exc.errno not in (errno.EADDRINUSE, 10048):
            raise
        server = start_server(app_root, port=0)
    svc = server.service
    svc.steam_session_id = args.game_id
    svc.steam_command = remainder
    svc.store.global_config.active_game_id = args.game_id
    svc.store.save_global_config()

    url = f"http://127.0.0.1:{server.server_port}/?steam=1&game_id={args.game_id}"
    run_window(server, url)


if __name__ == "__main__":
    main()
