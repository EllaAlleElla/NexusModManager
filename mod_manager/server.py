"""
本地 Web UI HTTP 服务（基于 Python 标准库 http.server，零额外 Web 框架依赖，开机即用）
同时集成 Windows 原生目录/文件选择器（via tkinter），方便不懂技术的玩家点击按钮浏览路径。
"""
from __future__ import annotations

import json
import mimetypes
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from .service import ModManagerService
from .watcher import DownloadWatcher


_dialog_lock = threading.Lock()


def _pick_path(title: str, kind: str) -> str:
    # Tk 必须由同一线程创建和清理，避免 HTTP 工作线程退出时 Tcl 崩溃。
    with _dialog_lock:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("picker.py")), kind, title],
            capture_output=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "选择窗口意外退出，请手动填写路径。")
    return result.stdout


def pick_folder_dialog(title: str = "选择文件夹") -> str:
    return _pick_path(title, "folder")


def pick_file_dialog(title: str = "选择文件") -> str:
    return _pick_path(title, "file")


class ModHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, server_address, RequestHandlerClass, service: ModManagerService, watcher: DownloadWatcher, web_dir: Path):
        self.last_seen = time.monotonic()
        self.active_requests = 0
        self.activity_lock = threading.Lock()
        self.service = service
        self.watcher = watcher
        self.web_dir = web_dir
        super().__init__(server_address, RequestHandlerClass)


class ModRequestHandler(BaseHTTPRequestHandler):
    server: ModHTTPServer

    def handle(self):
        with self.server.activity_lock:
            self.server.active_requests += 1
        try:
            super().handle()
        finally:
            with self.server.activity_lock:
                self.server.active_requests -= 1
                self.server.last_seen = time.monotonic()

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if path == "/api/bootstrap":
                gc = self.server.service.get_global_config()
                games_info = self.server.service.list_games_and_templates()
                active_id = gc.get("active_game_id") or (games_info["games"][0]["id"] if games_info["games"] else "")
                dashboard = self.server.service.get_game_dashboard(active_id) if active_id else None
                self._send_json({
                    "steam_session_id": self.server.service.steam_session_id,
                    "global_config": gc,
                    **games_info,
                    "dashboard": dashboard,
                    "watcher_events": self.server.watcher.recent_events[-20:],
                })
                return

            if path == "/api/games/dashboard":
                gid = qs.get("game_id", [""])[0]
                self._send_json(self.server.service.get_game_dashboard(gid))
                return

            if path == "/api/watcher/events":
                self._send_json(self.server.watcher.status())
                return

            if path == "/api/pick-folder":
                selected = pick_folder_dialog(qs.get("title", ["选择文件夹"])[0])
                self._send_json({"path": selected})
                return

            if path == "/api/pick-files":
                self._send_json({"paths": json.loads(_pick_path("选择一个或多个文件", "files"))})
                return

            if path == "/api/pick-file":
                selected = pick_file_dialog(qs.get("title", ["选择文件"])[0])
                self._send_json({"path": selected})
                return

            # 静态前端资源
            rel = "index.html" if path in {"/", ""} else path.lstrip("/")
            static_file = (self.server.web_dir / rel).resolve()
            if not static_file.is_relative_to(self.server.web_dir.resolve()) or not static_file.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            mime, _ = mimetypes.guess_type(str(static_file))
            content = static_file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, status=500)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
            svc = self.server.service

            if path == "/api/global-config":
                res = svc.update_global_config(body)
                self._send_json({"ok": True, "global_config": res})
                return

            if path == "/api/nexus/validate-key":
                self._send_json(svc.validate_nexus_key())
                return

            if path == "/api/games/upsert":
                directory = (body.get("mods_dir") or "").strip()
                if not directory or (Path(directory).exists() and not Path(directory).is_dir()):
                    self._send_json({"ok": False, "error": "请选择或填写有效的 Mod 文件夹路径。"}, 400)
                    return
                body["mods_dir"] = directory
                watch = body.get("downloads_watch_dir", "").strip()
                if watch and not Path(watch).is_dir():
                    raise ValueError("游戏的下载监听文件夹不存在")
                body["downloads_watch_dir"] = watch
                game = svc.upsert_game(body)
                self._send_json({"ok": True, "game": game, "dashboard": svc.get_game_dashboard(game["id"])})
                return

            if path == "/api/games/delete":
                svc.store.delete_game(body["game_id"])
                self._send_json({"ok": True})
                return

            if path == "/api/games/refresh-version":
                ver = svc.refresh_game_version(body["game_id"])
                self._send_json({"ok": True, "version": ver})
                return

            if path == "/api/mods/scan":
                res = svc.scan_existing_mods_folder(body["game_id"], verify_online=body.get("verify_online", True))
                self._send_json({"ok": True, **res, "dashboard": svc.get_game_dashboard(body["game_id"])})
                return

            if path == "/api/mods/reset-redownload":
                gid = body["game_id"]
                selected_ids = body.get("mod_ids")
                res = svc.reset_and_redownload_from_ids(gid, selected_ids)
                self._send_json({**res, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/mods/check-updates":
                items = svc.check_updates_for_game(body["game_id"])
                self._send_json({"ok": True, "updatable": items, "dashboard": svc.get_game_dashboard(body["game_id"])})
                return

            if path == "/api/mods/check-all-games-updates":
                all_updates = []
                for g in svc.store.list_games():
                    items = svc.check_updates_for_game(g.id)
                    for it in items:
                        all_updates.append({"game_id": g.id, "game_name": g.name, **it})
                self._send_json({"ok": True, "updatable": all_updates})
                return

            if path == "/api/mods/update-selected":
                gid = body["game_id"]
                mod_ids = body.get("mod_ids", [])
                save_old = body.get("save_old_version", True)
                results = []
                for mid in mod_ids:
                    try:
                        r = svc.trigger_mod_download_or_update(gid, mid, save_old_version=save_old)
                    except Exception as exc:
                        r = {"ok": False, "error": str(exc)}
                    results.append({"mod_id": mid, **r})
                self._send_json({"ok": True, "results": results, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/watcher/action":
                token = body["token"]
                if body.get("cancel"):
                    self.server.watcher.cancel(token)
                    self._send_json({"ok": True})
                else:
                    result = self.server.watcher.complete(token, body.get("file", ""), body.get("expected", ""))
                    self._send_json({"ok": True, **result})
                return

            if path == "/api/mods/register":
                from .special import validate
                nid = str(body.get("nexus_id", "")).strip()
                if not nid.isascii() or not nid.isdigit() or nid.startswith("0") or len(nid) > 9:
                    raise ValueError("请输入有效的 Nexus 数字尾号")
                with svc.install_lock:
                    game = svc.store.load_game_bundle(body["game_id"])["game"]
                    if body.get("remove"):
                        game.registered_nexus_ids = [i for i in game.registered_nexus_ids if i != nid]
                    else:
                        rule = body.get("rule")
                        if rule:
                            validate(rule, check_files=False)
                            game.install_rules[nid] = rule
                        else:
                            game.install_rules.pop(nid, None)
                        if nid not in game.registered_nexus_ids:
                            game.registered_nexus_ids.append(nid)
                    svc.store.create_or_update_game(game)
                self._send_json({"ok": True, "game": game.to_dict()})
                return

            if path == "/api/mods/acquire":
                from .special import validate
                gid = body["game_id"]
                nid = str(body.get("nexus_id", "")).strip()
                rule = body.get("rule") or {}
                if rule:
                    validate(rule)
                if nid and (not nid.isascii() or not nid.isdigit() or nid.startswith("0") or len(nid) > 9):
                    raise ValueError("请输入有效的 Nexus 数字尾号")
                if body.get("save_only") and not body.get("remember"):
                    raise ValueError("请启用规则保存")
                if body.get("remember"):
                    if not nid:
                        raise ValueError("保存规则需要填写尾号")
                    game = svc.store.load_game_bundle(gid)["game"]
                    if rule:
                        game.install_rules[nid] = rule
                    else:
                        game.install_rules.pop(nid, None)
                    svc.store.create_or_update_game(game)
                if body.get("save_only"):
                    result = {"message": "已保存安装方式"}
                elif body.get("files"):
                    if rule.get("mode") != "copy" or not isinstance(body["files"], list):
                        raise ValueError("多选散文件请使用复制到指定目录")
                    result = svc.finish_download(body["files"], rule, game_id=gid, nexus_id=nid)
                elif body.get("file"):
                    if Path(body["file"]).is_dir() and rule.get("mode") != "copy":
                        raise ValueError("文件夹请使用复制到指定目录")
                    result = svc.finish_download(Path(body["file"]), rule, game_id=gid, nexus_id=nid)
                else:
                    result = svc.trigger_mod_download_or_update(gid, nexus_id=nid, rule=rule)
                self._send_json({"ok": True, **result, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/mods/install-local":
                gid = body["game_id"]
                res = svc.install_archive_to_mod(
                    game_id=gid,
                    archive_path=Path(body["file_path"]),
                    target_mod_id=body.get("target_mod_id", ""),
                    subfolder_group=body.get("subfolder_group", ""),
                    is_local_created=bool(body.get("is_local_created", False)),
                )
                self._send_json({"ok": True, **res, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/mods/update-meta":
                gid = body["game_id"]
                mod = svc.update_mod_metadata(gid, body["mod_id"], body["patch"])
                self._send_json({"ok": True, "mod": mod, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/mods/toggle":
                gid = body["game_id"]
                res = svc.toggle_mod_enabled(gid, body["mod_id"], bool(body["enable"]), cascade_deps=body.get("cascade_deps", True))
                self._send_json({"ok": True, **res, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/mods/switch-version":
                gid = body["game_id"]
                mod = svc.switch_mod_version(gid, body["mod_id"], body["version"])
                self._send_json({"ok": True, "mod": mod, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/mods/open-explorer":
                res = svc.open_mod_in_explorer(body["game_id"], body["mod_id"])
                self._send_json({"ok": True, **res})
                return

            if path == "/api/mods/apply-naming":
                gid = body["game_id"]
                cnt = svc.apply_naming_preference_to_all(gid)
                self._send_json({"ok": True, "updated_count": cnt, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/addons/set-relation":
                gid = body["game_id"]
                mod = svc.set_addon_relation(
                    gid,
                    body["addon_mod_id"],
                    body.get("parent_mod_id", ""),
                    body.get("relation_type", "translation"),
                    bool(body.get("disable_auto_merge", False)),
                )
                self._send_json({"ok": True, "mod": mod, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/addons/auto-merge":
                gid = body["game_id"]
                res = svc.run_addon_auto_merge(gid, body["addon_mod_id"])
                self._send_json({**res, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/addons/ai-autofill":
                gid = body["game_id"]
                res = svc.ai_autofill_addon_translation(gid, body["addon_mod_id"])
                self._send_json({**res, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/folders/manage":
                gid = body["game_id"]
                res = svc.manage_subfolder(
                    gid,
                    body["action"],
                    body.get("folder_path", ""),
                    body.get("new_name_or_dest", ""),
                    body.get("mod_ids"),
                )
                self._send_json({"ok": True, **res, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/relations/save":
                gid = body["game_id"]
                res = svc.save_dependencies_and_groups(gid, body.get("dependencies"), body.get("groups"))
                self._send_json({"ok": True, **res, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/presets/save":
                gid = body["game_id"]
                p = svc.save_preset(gid, body["preset"])
                self._send_json({"ok": True, "preset": p, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/presets/apply":
                gid = body["game_id"]
                res = svc.apply_preset(gid, body["preset_id"])
                self._send_json({**res, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/operations/undo":
                gid = body["game_id"]
                logs = svc.undo_operations(gid, body.get("operation_ids", []))
                self._send_json({"ok": True, "logs": logs, "dashboard": svc.get_game_dashboard(gid)})
                return

            if path == "/api/game/launch":
                res = svc.launch_game(body["game_id"], via_steam=body.get("via_steam") is True)
                self._send_json(res)
                return

            if path == "/api/ai/run":
                res = svc.run_ai_workflow(body.get("game_id", ""), body["query"], body.get("history"))
                self._send_json(res)
                return

            self.send_error(HTTPStatus.NOT_FOUND)
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, status=500)


def start_server(app_root: Path, port: int = 18945) -> ModHTTPServer:
    svc = ModManagerService(app_root)
    watcher = DownloadWatcher(svc)
    web_dir = app_root / "web"
    server = ModHTTPServer(("127.0.0.1", port), ModRequestHandler, svc, watcher, web_dir)
    watcher.start()
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server
