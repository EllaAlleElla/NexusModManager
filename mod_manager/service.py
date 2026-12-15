"""
Mod 管理器核心业务逻辑层（供 Web API / 桌面 GUI 调用）
覆盖全部用户需求：
1. 识别游戏版本号（读取 exe 文件版本信息 / 自定义文本或 JSON 版本字段）
2. 扫描导入已存在模组文件夹：保留玩家既有子文件夹结构，自动读取 manifest/ReadMe 识别尾号并验证页面是否存在；支持“一键识别所有尾号 -> 删除旧目录 -> 按尾号重新下载并从头整理”
3. 安装/导入压缩包与单文件：根据游戏设置（是否解压、是否提取嵌套、目标格式、命名偏好）归档，并在主/附属关系下尝试自动合并（支持一键撤销）
4. 启动自动检查更新：返回选单列表，更新时保存旧版本到管理器仓库，支持为不同游戏版本配置不同模组版本
5. 附属/翻译模组：标识为待处理、“在文件夹中打开”同时浏览器打开双页面、主模组更新后自动按默认规则处理附属、附属未更新时向玩家报备（去页面检查 / 无视 / 检查缺失字段并呼叫 AI 补全）
6. 文件夹与分类管理：新建、删除、调整、移动、重命名子文件夹
7. 本地自制模组标记：任何自动处理不碰它，仅管启用与隔离
8. 单向依赖与模组组管理（支持 A->B, C->B, B->C, C->D, D->无 及提示缺漏与连带启用）
9. 多游戏预设：包含模组列表、各模组指定版本（或默认最新）、Mod API、游戏本体版本、启动项覆盖；支持设为 Steam 启动项接管启动游戏
10. 本地下载文件夹监听器：在打开 Nexus 下载页面后自动捕获新下载的压缩包并归档对应模组
"""
from __future__ import annotations

import json
import os
import re
import hashlib
import time
import shutil
import subprocess
import tempfile
import threading
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .archive_ops import (
    ARCHIVE_EXTS,
    auto_merge_addon_into_parent,
    inspect_translation_missing_fields,
    prepare_mod_payload,
)
from .ai_agent import AIAgentEngine
from .models import (
    BUILTIN_GAME_TEMPLATES,
    AIPreset,
    GameConfig,
    ModDependency,
    ModEntry,
    ModGroup,
    ModPreset,
    ModPresetItem,
    ModVersionRecord,
    new_id,
    now_iso,
)
from .nexus_client import (
    NexusClient,
    compare_versions,
    extract_nexus_info_from_mod_path,
    parse_nexus_url,
    strip_json_comments,
)
from .storage import StateStore


def detect_windows_file_version(file_path: Path) -> str:
    """在 Windows 上读取 exe/dll 的 FileVersion 或 ProductVersion，非 PE 文件尝试匹配文本/JSON"""
    if not file_path.exists():
        return ""
    low = file_path.suffix.lower()
    if low in {".json", ".txt", ".cfg", ".ini"}:
        try:
            txt = file_path.read_text(encoding="utf-8", errors="replace")[:4000]
            if low == ".json":
                data = json.loads(strip_json_comments(txt))
                for k in ("version", "Version", "gameVersion", "GameVersion"):
                    if data.get(k):
                        return str(data[k])
            m = re.search(r"(\d+\.\d+(?:\.\d+){0,2})", txt)
            return m.group(1) if m else ""
        except Exception:
            return ""

    # PowerShell FileVersionInfo 兼容 Windows exe/dll
    try:
        ps = (
            f"(Get-Item -LiteralPath '{str(file_path).replace(chr(39), chr(39)*2)}').VersionInfo.ProductVersion"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=5,
        )
        ver = (proc.stdout or "").strip()
        if ver:
            return ver
    except Exception:
        pass
    return ""


class ModManagerService:
    def __init__(self, app_root: Path):
        self.store = StateStore(app_root)
        self.watcher = None
        self.steam_session_id = ""
        self.steam_command = []
        self.install_lock = threading.RLock()

    # ------------------------------------------------------------------
    # 全局设置 & AI 预设
    # ------------------------------------------------------------------
    def get_global_config(self) -> Dict[str, Any]:
        return self.store.global_config.to_dict()

    def update_global_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        gc = self.store.global_config
        for field_name in (
            "manager_data_dir",
            "backup_dir",
            "archive_repo_dir",
            "downloads_watch_dir",
            "nexus_api_key",
            "check_updates_on_startup",
            "active_ai_preset_id",
            "active_game_id",
            "seven_zip_path",
            "winrar_path",
            "bandizip_path",
        ):
            if field_name in patch:
                setattr(gc, field_name, patch[field_name])
        if "ai_presets" in patch and isinstance(patch["ai_presets"], list):
            gc.ai_presets = [AIPreset.from_dict(p) for p in patch["ai_presets"]]
        self.store.save_global_config()
        return gc.to_dict()

    def validate_nexus_key(self) -> Dict[str, Any]:
        nc = NexusClient(self.store.global_config.nexus_api_key)
        return nc.validate_user()

    # ------------------------------------------------------------------
    # 游戏配置 & 版本识别
    # ------------------------------------------------------------------
    def list_games_and_templates(self) -> Dict[str, Any]:
        games = [g.to_dict() for g in self.store.list_games()]
        return {
            "games": games,
            "active_game_id": self.store.global_config.active_game_id,
            "templates": BUILTIN_GAME_TEMPLATES,
        }

    def upsert_game(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not payload.get("id"):
            payload["id"] = new_id("game")
        game = GameConfig.from_dict(payload)
        if game.launch_mode not in {"auto", "steam", "exe", "custom"}:
            raise ValueError("未知的启动方式")
        if game.launch_mode == "steam" and not re.fullmatch(r"[1-9][0-9]{0,9}", game.steam_app_id.strip()):
            raise ValueError("通过 Steam 启动需要填写有效的数字 App ID")
        if game.launch_mode == "custom" and not game.custom_executable.strip():
            raise ValueError("请指定自定义启动程序")
        if game.launch_mode == "exe" and not game.executable_path.strip():
            raise ValueError("请指定游戏主程序")
        # 自动识别一次游戏版本
        ver_target = Path(game.version_detect_file) if game.version_detect_file else (
            Path(game.executable_path) if game.executable_path else None
        )
        if ver_target and ver_target.exists():
            detected = detect_windows_file_version(ver_target)
            if detected:
                game.detected_game_version = detected
        self.store.create_or_update_game(game)
        self.store.global_config.active_game_id = game.id
        self.store.save_global_config()
        return game.to_dict()

    def refresh_game_version(self, game_id: str) -> str:
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        target = Path(game.version_detect_file or game.executable_path)
        ver = detect_windows_file_version(target) if str(target).strip() else ""
        if ver:
            game.detected_game_version = ver
            self.store.save_game_bundle(
                game,
                bundle["mods"],
                bundle["dependencies"],
                bundle["groups"],
                bundle["presets"],
                bundle["operations"],
            )
        return game.detected_game_version

    def get_game_dashboard(self, game_id: str) -> Dict[str, Any]:
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        subfolders = self._collect_subfolders(game, mods)
        return {
            "game": game.to_dict(),
            "mods": [m.to_dict() for m in mods],
            "dependencies": [d.to_dict() for d in bundle["dependencies"]],
            "groups": [g.to_dict() for g in bundle["groups"]],
            "presets": [p.to_dict() for p in bundle["presets"]],
            "operations": [o.to_dict() for o in reversed(bundle["operations"][-60:])],
            "subfolders": subfolders,
            "steam_wrapper_hint": self._build_steam_launch_hint(game),
        }

    @staticmethod
    def _build_steam_launch_hint(game: GameConfig) -> str:
        app_root = Path(__file__).resolve().parent.parent
        launcher_py = app_root / "launch_game.py"
        bundled = app_root / "runtime/pythonw.exe"
        interpreter = f'"{bundled}" -E -s' if bundled.is_file() else "pythonw"
        return f'{interpreter} "{launcher_py}" --game-id {game.id} %command%'

    @staticmethod
    def _collect_subfolders(game: GameConfig, mods: List[ModEntry]) -> List[str]:
        folders: Set[str] = set()
        if game.mods_dir and Path(game.mods_dir).exists():
            root = Path(game.mods_dir)
            for p in root.rglob("*"):
                if p.is_dir():
                    rel = p.relative_to(root).as_posix()
                    # 不把模组自身内部子目录（如 i18n, assets）当成玩家分类文件夹，简单按前两层或含子模组父目录过滤
                    if len(Path(rel).parts) <= 2:
                        folders.add(rel)
        for m in mods:
            if m.user_folder_group:
                folders.add(m.user_folder_group)
        return sorted(folders)

    # ------------------------------------------------------------------
    # 扫描导入旧文件夹（保留层级、自动识别尾号、验证页面、支持一键重下从头整理）
    # ------------------------------------------------------------------
    def _discover_mod_candidates_in_dir(self, root: Path, current_rel: Path = Path(".")) -> List[Tuple[Path, str]]:
        """
        智能发现 mods 目录下的模组项，兼容玩家自己建的子文件夹分类（如 [NPC]分类/某模组）：
        - 若目录内含 manifest.json / info.json / meta.lsx，视为一个独立文件夹模组
        - 若目录是单文件 (.pak, .dll, .package, .ts4script, .zip 等)，视为独立文件模组
        - 否则如果是纯分类容器文件夹，继续向下一层扫描
        """
        results: List[Tuple[Path, str]] = []
        if not root.exists() or not root.is_dir():
            return results

        entries = sorted(root.iterdir(), key=lambda x: x.name.lower())
        for item in entries:
            if item.name.startswith(".") or item.name in {"__MACOSX", "disabled_by_manager"}:
                continue
            rel = (current_rel / item.name) if str(current_rel) != "." else Path(item.name)
            if item.is_file():
                if item.suffix.lower() in {".pak", ".dll", ".json", ".package", ".ts4script", ".zip", ".7z", ".rar"}:
                    folder_group = current_rel.as_posix() if str(current_rel) != "." else ""
                    results.append((item, folder_group))
            elif item.is_dir():
                has_manifest = any(
                    (item / fn).exists()
                    for fn in ("manifest.json", "info.json", "mod.json", "meta.lsx")
                )
                # 判断是否为包含大量散文件/dll/assets/i18n 的模组本体目录，还是玩家的分类目录
                children = [c for c in item.iterdir() if not c.name.startswith(".")]
                sub_has_manifest = any(
                    c.is_dir() and any((c / fn).exists() for fn in ("manifest.json", "info.json", "mod.json"))
                    for c in children
                )
                sub_is_pure_packages = all(
                    c.is_file() and c.suffix.lower() in {".pak", ".package", ".ts4script", ".dll"}
                    for c in children
                ) if children else False

                if has_manifest:
                    folder_group = current_rel.as_posix() if str(current_rel) != "." else ""
                    results.append((item, folder_group))
                elif sub_has_manifest or sub_is_pure_packages or (len(children) > 0 and all(c.is_dir() for c in children) and len(current_rel.parts) < 2):
                    # 玩家创建的分类文件夹，继续往下探测
                    results.extend(self._discover_mod_candidates_in_dir(item, rel))
                else:
                    folder_group = current_rel.as_posix() if str(current_rel) != "." else ""
                    results.append((item, folder_group))
        return results

    def scan_existing_mods_folder(self, game_id: str, verify_online: bool = True) -> Dict[str, Any]:
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        mods_dir = Path(game.mods_dir)
        if not game.mods_dir or not mods_dir.exists():
            raise FileNotFoundError(f"游戏 Mod 文件夹不存在: {game.mods_dir}")

        nc = NexusClient(self.store.global_config.nexus_api_key)
        existing_by_rel = {m.install_rel_path.replace("\\", "/"): m for m in mods if m.install_rel_path}

        discovered = self._discover_mod_candidates_in_dir(mods_dir)
        added = 0
        updated = 0
        verified_count = 0

        for path_obj, folder_group in discovered:
            rel_path = path_obj.relative_to(mods_dir).as_posix()
            extracted = extract_nexus_info_from_mod_path(path_obj, default_domain=game.nexus_domain)

            # 按命名偏好挑选显示名
            names_cache = {
                "local_filename": path_obj.name,
                "manifest_name": extracted.get("manifest_name", ""),
                "folder_level_1": path_obj.name if path_obj.is_dir() else folder_group.split("/")[0] if folder_group else path_obj.stem,
            }

            mod = existing_by_rel.get(rel_path)
            is_new = mod is None
            if mod is None:
                mod = ModEntry(
                    id=new_id("mod"),
                    game_id=game.id,
                    display_name=extracted.get("manifest_name") or path_obj.stem,
                    author=extracted.get("author", ""),
                    current_version=extracted.get("version", ""),
                    install_rel_path=rel_path,
                    user_folder_group=folder_group,
                    file_format="folder" if path_obj.is_dir() else path_obj.suffix.lstrip(".").lower(),
                    enabled=True,
                )
                mods.append(mod)
                added += 1
            else:
                updated += 1

            mod.user_folder_group = folder_group
            mod.names_cache.update({k: v for k, v in names_cache.items() if v})
            if extracted.get("author") and not mod.author:
                mod.author = extracted["author"]
            if extracted.get("version") and not mod.current_version:
                mod.current_version = extracted["version"]
            if extracted.get("manifest_raw"):
                mod.manifest_raw = extracted["manifest_raw"]
            if extracted.get("readme_excerpt"):
                mod.readme_excerpt = extracted["readme_excerpt"]

            if not mod.do_not_track and not mod.is_local_created:
                if extracted.get("nexus_mod_id") and not mod.nexus_mod_id:
                    mod.nexus_mod_id = extracted["nexus_mod_id"]
                    mod.nexus_domain = extracted.get("nexus_domain") or game.nexus_domain
                    mod.nexus_url = extracted.get("nexus_url") or f"https://www.nexusmods.com/{mod.nexus_domain}/mods/{mod.nexus_mod_id}"
                    mod.tracking_source = extracted.get("tracking_source", "scan")

                if verify_online and mod.nexus_mod_id and (mod.nexus_domain or game.nexus_domain):
                    domain = mod.nexus_domain or game.nexus_domain
                    vinfo = nc.verify_mod_page(domain, mod.nexus_mod_id)
                    mod.nexus_page_exists = bool(vinfo.get("exists"))
                    mod.nexus_verified = bool(vinfo.get("exists"))
                    if vinfo.get("exists"):
                        verified_count += 1
                        if vinfo.get("name"):
                            mod.names_cache["nexus_mod_name"] = vinfo["name"]
                        if vinfo.get("author") and not mod.author:
                            mod.author = vinfo["author"]
                        if vinfo.get("version"):
                            mod.latest_nexus_version = str(vinfo["version"])
                            if mod.current_version and compare_versions(mod.current_version, mod.latest_nexus_version) < 0:
                                mod.update_available = True
            # 若尚无版本历史记录，写入一条当前基线记录
            if mod.current_version and not mod.versions:
                mod.versions.append(
                    ModVersionRecord(
                        version=mod.current_version,
                        installed_at=now_iso(),
                        compatible_game_versions=[game.detected_game_version] if game.detected_game_version else [],
                        notes="初次扫描记录",
                    )
                )
            mod.updated_at = now_iso()

        self.store.save_game_bundle(
            game,
            mods,
            bundle["dependencies"],
            bundle["groups"],
            bundle["presets"],
            bundle["operations"],
        )
        return {
            "total_scanned": len(discovered),
            "added": added,
            "updated": updated,
            "verified_pages": verified_count,
        }

    def reset_and_redownload_from_ids(self, game_id: str, selected_mod_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        """
        “先识别所有模组的尾号，再删除重新下载后从头开始整理”核心流程：
        1. 对全量/选中具有 Nexus 尾号的模组做完整备份快照（支持一键撤销）
        2. 保留原文件，等待新包到达
        3. 尝试通过 Nexus API 直链自动下载安装；普通会员则自动逐个打开对应文件页等待监听目录捕获归档
        """
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        mods_dir = Path(game.mods_dir)

        targets = [
            m for m in mods
            if not m.is_local_created
            and not m.do_not_track
            and m.nexus_mod_id
            and (selected_mod_ids is None or m.id in selected_mod_ids)
        ]
        if not targets:
            return {"ok": False, "message": "没有包含有效 Nexus 尾号的可重建模组"}

        paths_to_snap = []
        mods_before = {}
        for m in targets:
            p = mods_dir / m.install_rel_path if m.enabled else Path(m.isolated_dir_path)
            if p.exists():
                paths_to_snap.append(p)
            mods_before[m.id] = m.to_dict()

        op = self.store.create_snapshot(
            game_id=game.id,
            op_type="batch_reimport",
            summary=f"识别尾号并备份重下 ({len(targets)} 个模组)",
            paths_to_backup=paths_to_snap,
            affected_mod_ids=[m.id for m in targets],
            metadata_before={"mods": mods_before},
        )
        bundle["operations"].append(op)

        # 仅在新包准备完成后替换旧文件。
        self.store.save_game_bundle(
            game,
            mods,
            bundle["dependencies"],
            bundle["groups"],
            bundle["presets"],
            bundle["operations"],
        )

        # 依次执行重新下载
        results = []
        for m in targets:
            res = self.trigger_mod_download_or_update(game.id, m.id, save_old_version=False)
            results.append({"mod_id": m.id, "name": m.display_name, **res})

        return {"ok": True, "operation_id": op.id, "results": results}

    # ------------------------------------------------------------------
    # 更新检查与更新执行（含保存旧版本、附属同步触发与未更新报备）
    # ------------------------------------------------------------------
    def check_updates_for_game(self, game_id: str) -> List[Dict[str, Any]]:
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        nc = NexusClient(self.store.global_config.nexus_api_key)

        updatable: List[Dict[str, Any]] = []
        for m in mods:
            if m.do_not_track or m.is_local_created or not m.nexus_mod_id:
                continue
            domain = m.nexus_domain or game.nexus_domain
            if not domain:
                continue
            vinfo = nc.verify_mod_page(domain, m.nexus_mod_id)
            m.nexus_page_exists = bool(vinfo.get("exists"))
            m.nexus_verified = bool(vinfo.get("exists"))
            if not vinfo.get("exists"):
                continue

            latest_ver = str(vinfo.get("version") or "")
            if latest_ver:
                m.latest_nexus_version = latest_ver
            if vinfo.get("name"):
                m.names_cache["nexus_mod_name"] = vinfo["name"]

            # 若有 API Key，进一步拿最新主文件 ID 与描述
            latest_file_id = ""
            latest_file_name = ""
            latest_file_desc = ""
            if nc.api_key:
                files_res = nc.get_mod_files(domain, m.nexus_mod_id)
                if files_res.get("ok") and files_res.get("files"):
                    top_file = files_res["files"][0]
                    latest_file_id = str(top_file.get("file_id", ""))
                    latest_file_name = str(top_file.get("name", ""))
                    latest_file_desc = str(top_file.get("description", ""))
                    if top_file.get("version"):
                        m.latest_nexus_version = str(top_file["version"])
                    if latest_file_name:
                        m.names_cache["nexus_file_name"] = latest_file_name
                    if latest_file_desc:
                        m.names_cache["nexus_file_desc"] = latest_file_desc

            m.latest_nexus_file_id = latest_file_id
            has_update = bool(
                m.latest_nexus_version
                and (not m.current_version or compare_versions(m.current_version, m.latest_nexus_version) < 0)
            )
            m.update_available = has_update
            if has_update:
                updatable.append({
                    "mod_id": m.id,
                    "display_name": m.display_name,
                    "current_version": m.current_version or "未知",
                    "latest_version": m.latest_nexus_version,
                    "latest_file_id": m.latest_nexus_file_id,
                    "nexus_url": m.nexus_url,
                    "is_addon": bool(m.is_addon_of_mod_id),
                })

        self.store.save_game_bundle(
            game,
            mods,
            bundle["dependencies"],
            bundle["groups"],
            bundle["presets"],
            bundle["operations"],
        )
        return updatable

    def trigger_mod_download_or_update(self, game_id, mod_id="", file_id="", save_old_version=True,
                                       nexus_id="", rule=None):
        bundle = self.store.load_game_bundle(game_id)
        game = bundle["game"]
        mod = next((m for m in bundle["mods"] if m.id == mod_id), None)
        if mod_id and not mod:
            raise ValueError("模组不存在")
        domain = (mod.nexus_domain if mod else "") or game.nexus_domain
        nid = str(mod.nexus_mod_id if mod else nexus_id).strip()
        if not re.fullmatch(r"[1-9][0-9]{0,8}", nid):
            raise ValueError("请填写有效的 Nexus 数字尾号")
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", domain):
            raise ValueError("请在游戏设置中填写 Nexus 游戏域名")
        if rule is None:
            rule = game.install_rules.get(nid, {})
        if not mod and not rule:
            hits = [m for m in bundle["mods"] if m.nexus_mod_id == nid and (m.nexus_domain or domain) == domain]
            if hits:
                raise ValueError("该尾号已经安装，请从模组列表选择对应条目更新。")
        if mod and mod.is_local_created:
            raise ValueError("本地创建的模组禁止自动覆盖")
        nc = NexusClient(self.store.global_config.nexus_api_key)
        fid = file_id or (mod.latest_nexus_file_id if mod else "")
        info = {}
        if nc.api_key:
            files = nc.get_mod_files(domain, nid).get("files") or []
            info = next((f for f in files if str(f.get("file_id")) == str(fid)), {}) if fid else next(
                (f for f in files if f.get("category_name") == "MAIN"), {})
            fid = str(info.get("file_id") or fid)
        task = dict(game_id=game_id, target_mod_id=mod_id, nexus_id=nid, rule=rule,
                    save_old_version=save_old_version, file_id_hint=fid,
                    new_version_hint=info.get("version") or (mod.latest_nexus_version if mod else ""))
        if nc.api_key and fid:
            links = nc.get_download_links(domain, nid, fid)
            if links.get("ok") and links.get("links"):
                downloaded = nc.download_file_to(links["links"][0]["URI"], self.store.game_archives_dir(game.id))
                return {"ok": True, "mode": "api_direct", **self.finish_download(downloaded, **task)}
        folder = game.downloads_watch_dir or self.store.global_config.downloads_watch_dir
        if not self.watcher:
            raise RuntimeError("下载监听未启动")
        token = self.watcher.register_pending(task, folder, info, game.name)
        try:
            url = nc.open_mod_download_page(domain, nid, fid)
        except Exception:
            self.watcher.cancel(token)
            raise
        return {"ok": True, "mode": "browser_opened", "opened_url": url, "watch_dir": folder,
                "message": f"请在浏览器下载到 {folder}。左侧下载监听显示进度，无法核实的文件需确认。"}

    def finish_download(self, path, rule, **task):
        with self.install_lock:
            if rule:
                from .special import deploy
                return deploy(self.store, task["game_id"], path, rule)
            return self.install_archive_to_mod(archive_path=path, **task)

    # ------------------------------------------------------------------
    # 从压缩包/文件安装新模组或升级指定模组（含保存旧版与自动合并附属）
    # ------------------------------------------------------------------
    def _archive_old_version(self, game: GameConfig, mod: ModEntry) -> Optional[Path]:
        if not mod.current_version:
            ver_tag = "prev_" + now_iso().replace(":", "-").replace(" ", "_")
        else:
            ver_tag = re.sub(r'[\\/:*?"<>|]', "_", mod.current_version)

        current_path = Path(game.mods_dir) / mod.install_rel_path if mod.enabled else Path(mod.isolated_dir_path)
        if not current_path.exists():
            return None

        old_root = self.store.game_old_versions_dir(game.id) / mod.id / ver_tag
        if old_root.exists():
            shutil.rmtree(old_root, ignore_errors=True)
        old_root.mkdir(parents=True, exist_ok=True)

        if current_path.is_dir():
            dest = old_root / current_path.name
            shutil.copytree(current_path, dest, dirs_exist_ok=True)
        else:
            dest = old_root / current_path.name
            shutil.copy2(current_path, dest)

        # 更新或追加 version record
        existing_rec = next((v for v in mod.versions if v.version == (mod.current_version or ver_tag)), None)
        if existing_rec:
            existing_rec.stored_path = str(dest)
        else:
            mod.versions.append(
                ModVersionRecord(
                    version=mod.current_version or ver_tag,
                    stored_path=str(dest),
                    installed_at=now_iso(),
                    compatible_game_versions=[game.detected_game_version] if game.detected_game_version else [],
                )
            )
        return dest

    def install_archive_to_mod(
        self,
        game_id: str,
        archive_path: Path,
        target_mod_id: str = "",
        subfolder_group: str = "",
        save_old_version: Optional[bool] = None,
        new_version_hint: str = "",
        file_id_hint: str = "",
        is_local_created: bool = False,
        nexus_id: str = "",
    ) -> Dict[str, Any]:
        archive_path = Path(archive_path)
        if not archive_path.exists():
            raise FileNotFoundError(f"找不到要安装的模组文件: {archive_path}")

        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        mods_dir = Path(game.mods_dir)
        mods_dir.mkdir(parents=True, exist_ok=True)

        if save_old_version is None:
            save_old_version = game.processing.keep_old_versions_on_update

        # 将原压缩包先备份进管理器档案库
        archive_repo = self.store.game_archives_dir(game.id)
        backed_archive = archive_repo / archive_path.name
        if archive_path.resolve() != backed_archive.resolve():
            shutil.copy2(archive_path, backed_archive)

        target_mod = next((m for m in mods if m.id == target_mod_id), None) if target_mod_id else None
        if target_mod_id and not target_mod:
            raise ValueError("目标模组已移除，请重新下载")
        if target_mod and target_mod.is_local_created:
            raise RuntimeError("该模组已标记为「本地创建」，禁止自动覆盖或修改。")

        with tempfile.TemporaryDirectory() as tmp_dir:
            prepared = prepare_mod_payload(archive_path, Path(tmp_dir), game, self.store.global_config)
            payload_path: Path = prepared["payload_path"]
            extracted = extract_nexus_info_from_mod_path(payload_path, default_domain=game.nexus_domain)
            # 也从压缩包文件名检查 Nexus 尾号
            fn_info = extract_nexus_info_from_mod_path(archive_path, default_domain=game.nexus_domain)
            if not extracted.get("nexus_mod_id") and fn_info.get("nexus_mod_id"):
                extracted["nexus_mod_id"] = fn_info["nexus_mod_id"]
                extracted["tracking_source"] = fn_info["tracking_source"]

            if nexus_id:
                if target_mod and target_mod.nexus_mod_id != nexus_id:
                    raise ValueError("目标模组的 Nexus 尾号已改变")
                extracted["nexus_mod_id"] = nexus_id
            # 如果是更新已有模组
            if target_mod:
                old_path = mods_dir / target_mod.install_rel_path if target_mod.enabled else Path(target_mod.isolated_dir_path)
                group = target_mod.user_folder_group or subfolder_group
                destination = (mods_dir / group / payload_path.name).resolve()
                if not destination.is_relative_to(mods_dir.resolve()) or destination == mods_dir.resolve():
                    raise ValueError("目标路径超出 Mods 目录")
                if destination.exists() and destination != old_path.resolve() and not target_mod.is_addon_of_mod_id:
                    raise ValueError("目标位置已有其他文件，已保留旧版本，请检查重名冲突")
                root = mods_dir if target_mod.enabled else self.store.game_isolated_dir(game.id)
                if not old_path.resolve().is_relative_to(root.resolve()) or old_path.resolve() == root.resolve():
                    raise ValueError("原模组路径为空或越界，已停止替换")
                op = self.store.create_snapshot(
                    game_id=game.id,
                    op_type="update_mod",
                    summary=f"更新模组 {target_mod.display_name} -> {new_version_hint or extracted.get('version') or '新版'}",
                    paths_to_backup=[old_path] if old_path.exists() else [],
                    affected_mod_ids=[target_mod.id],
                    metadata_before={"mods": {target_mod.id: target_mod.to_dict()}},
                )
                bundle["operations"].append(op)

                if save_old_version:
                    self._archive_old_version(game, target_mod)

                # 移除当前旧文件防止新旧版本同时运行
                if old_path.exists():
                    if old_path.is_dir():
                        shutil.rmtree(old_path, ignore_errors=True)
                    else:
                        old_path.unlink(missing_ok=True)

                # 决定目标路径（保留原本所在子文件夹位置）
                group_rel = target_mod.user_folder_group or subfolder_group
                dest_parent = (mods_dir / group_rel) if group_rel else mods_dir
                dest_parent.mkdir(parents=True, exist_ok=True)

                # 若是附属模组且绑定了主模组，尝试自动合并到主模组而非单独散放，同时保留载荷备份
                if target_mod.is_addon_of_mod_id and not target_mod.disable_auto_merge:
                    parent_mod = next((m for m in mods if m.id == target_mod.is_addon_of_mod_id), None)
                    if parent_mod:
                        iso_addon_dir = self.store.game_isolated_dir(game.id) / f"addon_src_{target_mod.id}"
                        if iso_addon_dir.exists():
                            shutil.rmtree(iso_addon_dir, ignore_errors=True)
                        if payload_path.is_dir():
                            shutil.copytree(payload_path, iso_addon_dir)
                        else:
                            iso_addon_dir.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(payload_path, iso_addon_dir / payload_path.name)
                        target_mod.isolated_dir_path = str(iso_addon_dir)

                        new_ver = new_version_hint or extracted.get("version") or target_mod.latest_nexus_version or target_mod.current_version
                        target_mod.current_version = new_ver
                        target_mod.update_available = False
                        target_mod.versions.append(
                            ModVersionRecord(
                                version=new_ver or "updated",
                                file_id=file_id_hint,
                                stored_path=str(iso_addon_dir),
                                source_archive=str(backed_archive),
                                installed_at=now_iso(),
                            )
                        )
                        self.store.save_game_bundle(
                            game, mods, bundle["dependencies"], bundle["groups"], bundle["presets"], bundle["operations"]
                        )
                        merge_res = self.run_addon_auto_merge(game.id, target_mod.id)
                        return {"mod": target_mod.to_dict(), "merge_result": merge_res, "operation_id": op.id}

                # 常规模组放置到原位置
                dest_path = dest_parent / payload_path.name
                if payload_path.is_dir():
                    shutil.copytree(payload_path, dest_path, dirs_exist_ok=True)
                else:
                    shutil.copy2(payload_path, dest_path)

                target_mod.install_rel_path = dest_path.relative_to(mods_dir).as_posix()
                target_mod.enabled = True
                target_mod.file_format = prepared["file_format"]
                new_ver = new_version_hint or extracted.get("version") or target_mod.latest_nexus_version or target_mod.current_version
                target_mod.current_version = new_ver
                target_mod.update_available = False
                target_mod.names_cache.update({k: v for k, v in prepared["candidate_names"].items() if v})
                if extracted.get("manifest_name"):
                    target_mod.names_cache["manifest_name"] = extracted["manifest_name"]
                if extracted.get("manifest_raw"):
                    target_mod.manifest_raw = extracted["manifest_raw"]
                target_mod.versions.append(
                    ModVersionRecord(
                        version=new_ver or "updated",
                        file_id=file_id_hint,
                        stored_path=str(dest_path),
                        source_archive=str(backed_archive),
                        installed_at=now_iso(),
                        compatible_game_versions=[game.detected_game_version] if game.detected_game_version else [],
                    )
                )
                target_mod.updated_at = now_iso()

                # 主模组更新后，检查其所有附属模组：
                # 若附属也已就绪则自动按规则重合并，若附属未更新则向玩家报备！
                addon_alerts = self._handle_addons_after_parent_update(game, mods, target_mod, bundle["operations"])

                self.store.save_game_bundle(
                    game, mods, bundle["dependencies"], bundle["groups"], bundle["presets"], bundle["operations"]
                )
                return {"mod": target_mod.to_dict(), "addon_alerts": addon_alerts, "operation_id": op.id}

            # 全新安装一个模组
            dest_parent = (mods_dir / subfolder_group) if subfolder_group else mods_dir
            dest_parent.mkdir(parents=True, exist_ok=True)
            dest_path = dest_parent / payload_path.name
            if dest_path.exists():
                dest_path = dest_parent / f"{payload_path.stem}_{new_id()[:4]}{payload_path.suffix}"

            op = self.store.create_snapshot(
                game_id=game.id,
                op_type="install_mod",
                summary=f"安装新模组 {extracted.get('manifest_name') or payload_path.stem}",
                paths_to_backup=[dest_path],
                affected_mod_ids=[],
                metadata_before={},
            )
            bundle["operations"].append(op)

            if payload_path.is_dir():
                shutil.copytree(payload_path, dest_path, dirs_exist_ok=True)
            else:
                shutil.copy2(payload_path, dest_path)

            names_cache = dict(prepared["candidate_names"])
            if extracted.get("manifest_name"):
                names_cache["manifest_name"] = extracted["manifest_name"]

            new_mod = ModEntry(
                id=new_id("mod"),
                game_id=game.id,
                display_name=extracted.get("manifest_name") or payload_path.stem,
                author=extracted.get("author", ""),
                current_version=new_version_hint or extracted.get("version", ""),
                nexus_mod_id=extracted.get("nexus_mod_id", ""),
                nexus_domain=extracted.get("nexus_domain") or game.nexus_domain,
                nexus_url=extracted.get("nexus_url", ""),
                tracking_source=extracted.get("tracking_source", "install"),
                names_cache=names_cache,
                install_rel_path=dest_path.relative_to(mods_dir).as_posix(),
                user_folder_group=subfolder_group,
                file_format=prepared["file_format"],
                enabled=True,
                is_local_created=is_local_created,
                manifest_raw=extracted.get("manifest_raw", {}),
                readme_excerpt=extracted.get("readme_excerpt", ""),
                updated_at=now_iso(),
            )
            if new_mod.nexus_mod_id and new_mod.nexus_domain:
                vinfo = NexusClient(self.store.global_config.nexus_api_key).verify_mod_page(
                    new_mod.nexus_domain, new_mod.nexus_mod_id
                )
                new_mod.nexus_page_exists = bool(vinfo.get("exists"))
                new_mod.nexus_verified = bool(vinfo.get("exists"))
                if vinfo.get("name"):
                    new_mod.names_cache["nexus_mod_name"] = vinfo["name"]
                if vinfo.get("author") and not new_mod.author:
                    new_mod.author = vinfo["author"]

            new_mod.versions.append(
                ModVersionRecord(
                    version=new_mod.current_version or "1.0.0",
                    file_id=file_id_hint,
                    stored_path=str(dest_path),
                    source_archive=str(backed_archive),
                    installed_at=now_iso(),
                    compatible_game_versions=[game.detected_game_version] if game.detected_game_version else [],
                )
            )
            # 应用游戏的命名偏好展示名
            new_mod.display_name = self.resolve_preferred_display_name(game, new_mod)

            mods.append(new_mod)
            op.affected_mod_ids = [new_mod.id]
            op.metadata_before = {"mods": {new_mod.id: None}}
            self.store.save_game_bundle(
                game, mods, bundle["dependencies"], bundle["groups"], bundle["presets"], bundle["operations"]
            )
            return {"mod": new_mod.to_dict(), "operation_id": op.id}

    def _handle_addons_after_parent_update(
        self,
        game: GameConfig,
        mods: List[ModEntry],
        parent_mod: ModEntry,
        operations: List[Any],
    ) -> List[Dict[str, Any]]:
        alerts: List[Dict[str, Any]] = []
        addons = [m for m in mods if m.is_addon_of_mod_id == parent_mod.id]
        for addon in addons:
            # 判断附属模组是否有更新：若附属自己处于可更新状态，或它的 last_parent_version 与主模组新版本不一致且尚未更新
            if addon.update_available or (addon.nexus_mod_id and addon.addon_last_parent_version and addon.addon_last_parent_version != parent_mod.current_version):
                addon.addon_status = "parent_updated_addon_stale"
                alerts.append({
                    "addon_id": addon.id,
                    "addon_name": addon.display_name,
                    "parent_name": parent_mod.display_name,
                    "status": "parent_updated_addon_stale",
                    "message": f"主模组《{parent_mod.display_name}》已更新到 {parent_mod.current_version}，但附属/翻译模组《{addon.display_name}》尚未更新。",
                })
                continue

            # 尝试按设置的自动处理流程重新合并一次
            if not addon.disable_auto_merge:
                src_path = Path(addon.isolated_dir_path) if addon.isolated_dir_path and Path(addon.isolated_dir_path).exists() else (Path(game.mods_dir) / addon.install_rel_path)
                parent_path = Path(game.mods_dir) / parent_mod.install_rel_path
                if src_path.exists() and parent_path.exists():
                    op = self.store.create_snapshot(
                        game_id=game.id,
                        op_type="auto_merge",
                        summary=f"主模组更新后自动合并附属《{addon.display_name}》到《{parent_mod.display_name}》",
                        paths_to_backup=[parent_path],
                        affected_mod_ids=[parent_mod.id, addon.id],
                        metadata_before={"mods": {addon.id: addon.to_dict()}},
                    )
                    res = auto_merge_addon_into_parent(parent_path, src_path, game.processing.auto_merge_addon_rules)
                    if res["success"]:
                        operations.append(op)
                        addon.addon_status = "auto_merged"
                        addon.addon_last_parent_version = parent_mod.current_version
                        alerts.append({
                            "addon_id": addon.id,
                            "addon_name": addon.display_name,
                            "status": "auto_merged",
                            "message": res["reason"],
                        })
                    else:
                        addon.addon_status = "manual_required"
                        alerts.append({
                            "addon_id": addon.id,
                            "addon_name": addon.display_name,
                            "status": "manual_required",
                            "message": res["reason"],
                        })
        return alerts

    # ------------------------------------------------------------------
    # 附属 / 翻译模组绑定、双页面打开、自动合并、缺失检查 + AI 补全
    # ------------------------------------------------------------------
    def set_addon_relation(
        self,
        game_id: str,
        addon_mod_id: str,
        parent_mod_id: str,
        relation_type: str = "translation",
        disable_auto_merge: bool = False,
    ) -> Dict[str, Any]:
        bundle = self.store.load_game_bundle(game_id)
        mods: List[ModEntry] = bundle["mods"]
        addon = next((m for m in mods if m.id == addon_mod_id), None)
        if not addon:
            raise ValueError("附属模组不存在")

        if parent_mod_id:
            parent = next((m for m in mods if m.id == parent_mod_id), None)
            if not parent:
                raise ValueError("主模组不存在")
            addon.is_addon_of_mod_id = parent.id
            addon.addon_relation_type = relation_type
            addon.addon_status = "pending"
            addon.disable_auto_merge = disable_auto_merge
            addon.addon_last_parent_version = parent.current_version
        else:
            addon.is_addon_of_mod_id = ""
            addon.addon_relation_type = ""
            addon.addon_status = ""
            addon.disable_auto_merge = False

        self.store.save_game_bundle(
            bundle["game"], mods, bundle["dependencies"], bundle["groups"], bundle["presets"], bundle["operations"]
        )
        return addon.to_dict()

    def run_addon_auto_merge(self, game_id: str, addon_mod_id: str) -> Dict[str, Any]:
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        addon = next((m for m in mods if m.id == addon_mod_id), None)
        if not addon or not addon.is_addon_of_mod_id:
            return {"success": False, "reason": "未指定附属与主模组关系"}
        if addon.disable_auto_merge:
            return {"success": False, "reason": "该模组已设置为「以后不再自动处理」"}

        parent = next((m for m in mods if m.id == addon.is_addon_of_mod_id), None)
        if not parent:
            return {"success": False, "reason": "找不到对应的主模组"}

        mods_dir = Path(game.mods_dir)
        parent_path = mods_dir / parent.install_rel_path if parent.enabled else Path(parent.isolated_dir_path)
        addon_src = Path(addon.isolated_dir_path) if addon.isolated_dir_path and Path(addon.isolated_dir_path).exists() else (mods_dir / addon.install_rel_path)

        # 合并前先将附属原本文件备份进 isolated 区域，同时记录 OperationRecord 用于一键撤销
        iso_backup = self.store.game_isolated_dir(game.id) / f"addon_src_{addon.id}"
        if addon_src.exists() and addon_src.resolve() != iso_backup.resolve():
            if iso_backup.exists():
                shutil.rmtree(iso_backup, ignore_errors=True)
            if addon_src.is_dir():
                shutil.copytree(addon_src, iso_backup)
            else:
                iso_backup.mkdir(parents=True, exist_ok=True)
                shutil.copy2(addon_src, iso_backup / addon_src.name)
            addon.isolated_dir_path = str(iso_backup)

        op = self.store.create_snapshot(
            game_id=game.id,
            op_type="auto_merge",
            summary=f"自动合并附属《{addon.display_name}》至主模组《{parent.display_name}》",
            paths_to_backup=[parent_path, addon_src] if addon_src.exists() else [parent_path],
            affected_mod_ids=[parent.id, addon.id],
            metadata_before={"mods": {addon.id: addon.to_dict(), parent.id: parent.to_dict()}},
        )

        res = auto_merge_addon_into_parent(parent_path, iso_backup if iso_backup.exists() else addon_src, game.processing.auto_merge_addon_rules)
        if res["success"]:
            addon.addon_status = "auto_merged"
            addon.addon_last_parent_version = parent.current_version
            # 若附属原本作为独立文件夹放在 mods_dir 里且已成功合并进主模组，移走 mods_dir 里的残余避免重复加载
            addon_in_mods = mods_dir / addon.install_rel_path if addon.install_rel_path else None
            if addon_in_mods and addon_in_mods.exists() and addon_in_mods.resolve() != parent_path.resolve():
                if addon_in_mods.is_dir():
                    shutil.rmtree(addon_in_mods, ignore_errors=True)
                else:
                    addon_in_mods.unlink(missing_ok=True)
            bundle["operations"].append(op)
        else:
            addon.addon_status = "manual_required"

        self.store.save_game_bundle(
            game, mods, bundle["dependencies"], bundle["groups"], bundle["presets"], bundle["operations"]
        )
        return {**res, "operation_id": op.id if res["success"] else ""}

    def open_mod_in_explorer(self, game_id: str, mod_id: str) -> Dict[str, Any]:
        """在文件夹中打开；若是已标为附属/翻译关系的模组，自动同时在浏览器打开双方的对应 Nexus 网页！"""
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        mod = next((m for m in mods if m.id == mod_id), None)
        if not mod:
            raise FileNotFoundError("模组不存在")

        target = Path(game.mods_dir) / mod.install_rel_path if mod.enabled else Path(mod.isolated_dir_path)
        if not target.exists():
            target = Path(game.mods_dir)
        if target.exists():
            if target.is_file():
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                os.startfile(str(target))

        opened_urls: List[str] = []
        if mod.is_addon_of_mod_id:
            parent = next((m for m in mods if m.id == mod.is_addon_of_mod_id), None)
            if parent and parent.nexus_url:
                webbrowser.open(parent.nexus_url)
                opened_urls.append(parent.nexus_url)
            if mod.nexus_url:
                webbrowser.open(mod.nexus_url)
                opened_urls.append(mod.nexus_url)

        return {"opened_path": str(target), "opened_urls": opened_urls}

    def ai_autofill_addon_translation(self, game_id: str, addon_mod_id: str) -> Dict[str, Any]:
        """
        “尝试自行补全”实现：
        1. 检查主模组目录下基准语言文件（default.json / en.json）与汉化文件（zh.json）之间有没有缺失字段
        2. 备份现有目标汉化文件形成可撤销快照
        3. Call AI for help 翻译缺失字段，并合并写回 target_file
        """
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        addon = next((m for m in mods if m.id == addon_mod_id), None)
        if not addon:
            return {"ok": False, "error": "模组不存在"}

        parent = next((m for m in mods if m.id == addon.is_addon_of_mod_id), None) or addon
        parent_path = Path(game.mods_dir) / parent.install_rel_path if parent.enabled else Path(parent.isolated_dir_path)

        diff = inspect_translation_missing_fields(parent_path)
        if not diff.get("found"):
            return {"ok": False, "error": diff.get("reason", "未检测到语言文件")}

        missing = diff.get("missing_entries", {})
        if not missing:
            addon.addon_status = "auto_merged"
            addon.addon_last_parent_version = parent.current_version
            self.store.save_game_bundle(
                game, mods, bundle["dependencies"], bundle["groups"], bundle["presets"], bundle["operations"]
            )
            return {"ok": True, "missing_count": 0, "message": "检查完毕，当前汉化没有缺失任何字段！"}

        preset = self.store.get_active_ai_preset()
        if not preset:
            return {"ok": False, "error": "请先在全局设置中配置并启用一个 AI API 预设"}

        target_file = Path(diff["target_file"])
        existing_data = {}
        if target_file.exists():
            try:
                existing_data = json.loads(strip_json_comments(target_file.read_text(encoding="utf-8-sig", errors="replace")))
            except Exception:
                existing_data = {}

        engine = AIAgentEngine(preset, self.store, game.id)
        ai_res = engine.autofill_missing_translations(
            missing_entries=missing,
            existing_sample=existing_data,
            mod_name=parent.display_name,
        )
        if not ai_res.get("ok"):
            return ai_res

        translations = ai_res.get("translations", {})
        op = self.store.create_snapshot(
            game_id=game.id,
            op_type="i18n_autofill",
            summary=f"AI 补全《{parent.display_name}》缺失汉化字段 ({len(translations)} 条)",
            paths_to_backup=[target_file],
            affected_mod_ids=[parent.id, addon.id],
            metadata_before={"mods": {addon.id: addon.to_dict()}},
        )
        bundle["operations"].append(op)

        merged_dict = dict(existing_data)
        for k, v in translations.items():
            merged_dict[k] = v

        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_text(json.dumps(merged_dict, ensure_ascii=False, indent=2), encoding="utf-8")

        addon.addon_status = "auto_merged"
        addon.addon_last_parent_version = parent.current_version
        self.store.save_game_bundle(
            game, mods, bundle["dependencies"], bundle["groups"], bundle["presets"], bundle["operations"]
        )
        return {
            "ok": True,
            "missing_count": len(missing),
            "filled_count": len(translations),
            "target_file": str(target_file),
            "operation_id": op.id,
        }

    # ------------------------------------------------------------------
    # 模组属性编辑、尾号手动标注、命名偏好切换、本地自制标记
    # ------------------------------------------------------------------
    def update_mod_metadata(self, game_id: str, mod_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        mod = next((m for m in mods if m.id == mod_id), None)
        if not mod:
            raise ValueError("模组不存在")

        if "nexus_url" in patch and patch["nexus_url"]:
            dom, mid = parse_nexus_url(patch["nexus_url"])
            if dom:
                mod.nexus_domain = dom
            if mid:
                mod.nexus_mod_id = mid
            mod.nexus_url = patch["nexus_url"]
            mod.tracking_source = "url"

        for k in (
            "display_name",
            "author",
            "current_version",
            "nexus_mod_id",
            "nexus_domain",
            "do_not_track",
            "is_local_created",
            "disable_auto_merge",
            "addon_status",
            "notes",
            "compatible_game_versions",
        ):
            if k in patch:
                setattr(mod, k, patch[k])

        if mod.nexus_mod_id and (mod.nexus_domain or game.nexus_domain):
            domain = mod.nexus_domain or game.nexus_domain
            mod.nexus_domain = domain
            mod.nexus_url = f"https://www.nexusmods.com/{domain}/mods/{mod.nexus_mod_id}"
            if patch.get("verify_now"):
                vinfo = NexusClient(self.store.global_config.nexus_api_key).verify_mod_page(domain, mod.nexus_mod_id)
                mod.nexus_page_exists = bool(vinfo.get("exists"))
                mod.nexus_verified = bool(vinfo.get("exists"))
                if vinfo.get("name"):
                    mod.names_cache["nexus_mod_name"] = vinfo["name"]

        mod.updated_at = now_iso()
        self.store.save_game_bundle(
            game, mods, bundle["dependencies"], bundle["groups"], bundle["presets"], bundle["operations"]
        )
        return mod.to_dict()

    @staticmethod
    def resolve_preferred_display_name(game: GameConfig, mod: ModEntry) -> str:
        pref = game.processing.naming_preference
        c = mod.names_cache or {}
        base = ""
        if pref == "nexus_mod_name":
            base = c.get("nexus_mod_name") or c.get("manifest_name") or mod.display_name
        elif pref == "nexus_file_name":
            base = c.get("nexus_file_name") or c.get("nexus_mod_name") or mod.display_name
        elif pref == "nexus_file_desc":
            base = c.get("nexus_file_desc") or c.get("nexus_file_name") or mod.display_name
        elif pref == "local_filename":
            base = c.get("local_filename") or mod.display_name
        elif pref == "manifest_name":
            base = c.get("manifest_name") or mod.display_name
        elif pref == "github_repo":
            base = c.get("github_repo") or mod.display_name
        elif pref == "github_release":
            base = c.get("github_release") or mod.display_name
        elif pref == "folder_level_name":
            lvl_key = f"folder_level_{game.processing.naming_folder_level}"
            base = c.get(lvl_key) or c.get("folder_level_1") or mod.display_name
        else:
            base = mod.display_name

        base = (base or mod.display_name or "未命名模组").strip()
        parts = [base]
        if game.processing.include_author_in_name and mod.author and mod.author not in base:
            parts.append(f"[{mod.author}]")
        if game.processing.include_version_in_name and mod.current_version and mod.current_version not in base:
            parts.append(f"v{mod.current_version}")
        return " ".join(parts)

    def apply_naming_preference_to_all(self, game_id: str) -> int:
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        count = 0
        for m in mods:
            if m.is_local_created:
                continue
            new_name = self.resolve_preferred_display_name(game, m)
            if new_name != m.display_name:
                m.display_name = new_name
                count += 1
        self.store.save_game_bundle(
            game, mods, bundle["dependencies"], bundle["groups"], bundle["presets"], bundle["operations"]
        )
        return count

    # ------------------------------------------------------------------
    # 启用 / 隔离模组、切换历史版本、子文件夹创建/重命名/移动/删除
    # ------------------------------------------------------------------
    def toggle_mod_enabled(self, game_id: str, mod_id: str, enable: bool, cascade_deps: bool = True) -> Dict[str, Any]:
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        deps: List[ModDependency] = bundle["dependencies"]
        mod = next((m for m in mods if m.id == mod_id), None)
        if not mod:
            raise ValueError("模组不存在")

        changed_ids: List[str] = []
        mods_dir = Path(game.mods_dir)
        iso_root = self.store.game_isolated_dir(game.id)

        def _set_one(target_m: ModEntry, want_enable: bool) -> None:
            if target_m.enabled == want_enable:
                return
            if want_enable:
                src = Path(target_m.isolated_dir_path)
                rel = target_m.install_rel_path or src.name
                dst = mods_dir / rel
                if src.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if dst.exists():
                        shutil.rmtree(dst, ignore_errors=True) if dst.is_dir() else dst.unlink(missing_ok=True)
                    shutil.move(str(src), str(dst))
                target_m.enabled = True
                target_m.isolated_dir_path = ""
                changed_ids.append(target_m.id)
            else:
                src = mods_dir / target_m.install_rel_path
                dst = iso_root / target_m.id / src.name
                if src.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if dst.exists():
                        shutil.rmtree(dst, ignore_errors=True) if dst.is_dir() else dst.unlink(missing_ok=True)
                    shutil.move(str(src), str(dst))
                    target_m.isolated_dir_path = str(dst)
                target_m.enabled = False
                changed_ids.append(target_m.id)

        _set_one(mod, enable)

        # 启用时，递归检查所有单向依赖（兼容循环依赖如 B<->C），连带启用必需项
        if enable and cascade_deps:
            visited: Set[str] = {mod.id}
            queue = [mod.id]
            mod_map = {m.id: m for m in mods}
            while queue:
                cur = queue.pop(0)
                for d in deps:
                    if d.source_mod_id == cur and d.target_mod_id not in visited:
                        visited.add(d.target_mod_id)
                        dep_mod = mod_map.get(d.target_mod_id)
                        if dep_mod:
                            _set_one(dep_mod, True)
                            queue.append(dep_mod.id)

        self.store.save_game_bundle(
            game, mods, deps, bundle["groups"], bundle["presets"], bundle["operations"]
        )
        return {"changed_ids": changed_ids, "enabled": mod.enabled}

    def switch_mod_version(self, game_id: str, mod_id: str, target_version: str) -> Dict[str, Any]:
        """切换同一模组到已存档的指定历史版本，并保障旧版本不与当前版本共存"""
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        mod = next((m for m in mods if m.id == mod_id), None)
        if not mod:
            raise ValueError("模组不存在")

        ver_rec = next((v for v in mod.versions if v.version == target_version), None)
        if not ver_rec or not ver_rec.stored_path or not Path(ver_rec.stored_path).exists():
            raise FileNotFoundError(f"未找到版本 {target_version} 的本地存档文件")

        mods_dir = Path(game.mods_dir)
        cur_path = mods_dir / mod.install_rel_path if mod.enabled else Path(mod.isolated_dir_path)

        op = self.store.create_snapshot(
            game_id=game.id,
            op_type="switch_version",
            summary=f"切换《{mod.display_name}》版本至 {target_version}",
            paths_to_backup=[cur_path] if cur_path.exists() else [],
            affected_mod_ids=[mod.id],
            metadata_before={"mods": {mod.id: mod.to_dict()}},
        )
        bundle["operations"].append(op)

        # 先把当前版本归档，免得切换后丢失当前版
        self._archive_old_version(game, mod)

        if cur_path.exists():
            shutil.rmtree(cur_path, ignore_errors=True) if cur_path.is_dir() else cur_path.unlink(missing_ok=True)

        stored = Path(ver_rec.stored_path)
        group_dir = (mods_dir / mod.user_folder_group) if mod.user_folder_group else mods_dir
        group_dir.mkdir(parents=True, exist_ok=True)
        dest = group_dir / stored.name
        if stored.is_dir():
            shutil.copytree(stored, dest, dirs_exist_ok=True)
        else:
            shutil.copy2(stored, dest)

        mod.install_rel_path = dest.relative_to(mods_dir).as_posix()
        mod.enabled = True
        mod.current_version = target_version
        mod.updated_at = now_iso()

        self.store.save_game_bundle(
            game, mods, bundle["dependencies"], bundle["groups"], bundle["presets"], bundle["operations"]
        )
        return mod.to_dict()

    def manage_subfolder(
        self,
        game_id: str,
        action: str,
        folder_path: str,
        new_name_or_dest: str = "",
        mod_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """文件夹操作：create / rename / delete / move_mods"""
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        mods_dir = Path(game.mods_dir).resolve()

        def safe_sub(rel: str) -> Path:
            p = (mods_dir / rel.strip("/\\")).resolve()
            if not p.is_relative_to(mods_dir):
                raise ValueError("非法子文件夹路径")
            return p

        if action == "create":
            target = safe_sub(folder_path)
            target.mkdir(parents=True, exist_ok=True)

        elif action == "rename":
            src = safe_sub(folder_path)
            dst = safe_sub(new_name_or_dest)
            if src.exists() and src != mods_dir:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                old_prefix = src.relative_to(mods_dir).as_posix()
                new_prefix = dst.relative_to(mods_dir).as_posix()
                for m in mods:
                    if m.user_folder_group == old_prefix or m.user_folder_group.startswith(old_prefix + "/"):
                        m.user_folder_group = new_prefix + m.user_folder_group[len(old_prefix):]
                    if m.install_rel_path == old_prefix or m.install_rel_path.startswith(old_prefix + "/"):
                        m.install_rel_path = new_prefix + m.install_rel_path[len(old_prefix):]

        elif action == "delete":
            target = safe_sub(folder_path)
            if target.exists() and target != mods_dir:
                op = self.store.create_snapshot(
                    game_id=game.id,
                    op_type="move_folder",
                    summary=f"删除子文件夹 {folder_path}",
                    paths_to_backup=[target],
                    affected_mod_ids=[],
                )
                bundle["operations"].append(op)
                shutil.rmtree(target, ignore_errors=True)
                prefix = target.relative_to(mods_dir).as_posix()
                for m in mods:
                    if m.user_folder_group == prefix:
                        m.user_folder_group = ""

        elif action == "move_mods":
            dest_group = new_name_or_dest.strip("/\\")
            dest_dir = safe_sub(dest_group) if dest_group else mods_dir
            dest_dir.mkdir(parents=True, exist_ok=True)
            for m in mods:
                if m.id in (mod_ids or []):
                    if m.enabled and m.install_rel_path:
                        old_p = safe_sub(m.install_rel_path)
                        new_p = dest_dir / old_p.name
                        if old_p.exists() and old_p != new_p:
                            shutil.move(str(old_p), str(new_p))
                        m.install_rel_path = new_p.relative_to(mods_dir).as_posix()
                    m.user_folder_group = dest_group

        self.store.save_game_bundle(
            game, mods, bundle["dependencies"], bundle["groups"], bundle["presets"], bundle["operations"]
        )
        return {"subfolders": self._collect_subfolders(game, mods)}

    # ------------------------------------------------------------------
    # 依赖关系、模组组、游戏预设与启动接管
    # ------------------------------------------------------------------
    def save_dependencies_and_groups(
        self,
        game_id: str,
        dependencies: Optional[List[Dict[str, Any]]] = None,
        groups: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        bundle = self.store.load_game_bundle(game_id)
        deps = [ModDependency.from_dict({**d, "game_id": game_id}) for d in dependencies] if dependencies is not None else bundle["dependencies"]
        grps = [ModGroup.from_dict({**g, "game_id": game_id}) for g in groups] if groups is not None else bundle["groups"]
        self.store.save_game_bundle(
            bundle["game"], bundle["mods"], deps, grps, bundle["presets"], bundle["operations"]
        )
        return {
            "dependencies": [d.to_dict() for d in deps],
            "groups": [g.to_dict() for g in grps],
        }

    def save_preset(self, game_id: str, preset_data: Dict[str, Any]) -> Dict[str, Any]:
        bundle = self.store.load_game_bundle(game_id)
        presets: List[ModPreset] = bundle["presets"]
        if not preset_data.get("id"):
            preset_data["id"] = new_id("preset")
        preset_data["game_id"] = game_id
        preset_data["updated_at"] = now_iso()
        new_p = ModPreset.from_dict(preset_data)

        idx = next((i for i, p in enumerate(presets) if p.id == new_p.id), None)
        if idx is not None:
            presets[idx] = new_p
        else:
            presets.append(new_p)

        self.store.save_game_bundle(
            bundle["game"], bundle["mods"], bundle["dependencies"], bundle["groups"], presets, bundle["operations"]
        )
        return new_p.to_dict()

    def apply_preset(self, game_id: str, preset_id: str) -> Dict[str, Any]:
        """应用指定模组预设：批量启停模组、切换各模组指定版本、并同步预设中的 ModAPI/启动项配置"""
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        presets: List[ModPreset] = bundle["presets"]
        preset = next((p for p in presets if p.id == preset_id), None)
        if not preset:
            raise ValueError("预设不存在")

        item_map = {item.mod_id: item for item in preset.items}
        logs: List[str] = []

        for m in mods:
            spec = item_map.get(m.id)
            want_enabled = bool(spec.enabled) if spec else False
            if spec and want_enabled and spec.pinned_version and spec.pinned_version != "latest":
                if m.current_version != spec.pinned_version:
                    try:
                        self.switch_mod_version(game.id, m.id, spec.pinned_version)
                        logs.append(f"将《{m.display_name}》切换至版本 {spec.pinned_version}")
                    except Exception as e:
                        logs.append(f"《{m.display_name}》切换版本 {spec.pinned_version} 跳过: {e}")

            self.toggle_mod_enabled(game.id, m.id, want_enabled, cascade_deps=False)

        # 重载更新后刷新游戏级参数
        bundle = self.store.load_game_bundle(game_id)
        game = bundle["game"]
        if preset.mod_api_type:
            game.mod_api_type = preset.mod_api_type
        if preset.mod_api_version:
            game.mod_api_version = preset.mod_api_version
        if preset.launch_args_override:
            game.launch_args = preset.launch_args_override
        self.store.save_game_bundle(
            game, bundle["mods"], bundle["dependencies"], bundle["groups"], bundle["presets"], bundle["operations"]
        )
        return {"ok": True, "preset": preset.name, "logs": logs}

    def launch_game(self, game_id: str, *, via_steam: bool = False) -> Dict[str, Any]:
        bundle = self.store.load_game_bundle(game_id)
        game: GameConfig = bundle["game"]
        if via_steam and self.steam_session_id == game_id:
            raise ValueError("本次已由 Steam 接管。请清空该游戏的 Steam 启动选项，再独立打开管理器。")
        mode = "steam" if via_steam else game.launch_mode
        exe = game.executable_path.strip().strip('"')
        if mode == "auto":
            mode = "steam" if self.steam_session_id == game_id or not Path(exe).is_file() else "exe"
        if mode == "steam":
            if self.steam_session_id == game_id:
                if not self.steam_command:
                    raise ValueError("Steam 未传入原始命令，请检查启动项末尾的 %command%")
                self.run_steam_command(self.steam_command)
                return {"ok": True, "launched": "Steam 原始命令"}
            app_id = game.steam_app_id.strip()
            if not re.fullmatch(r"[1-9][0-9]{0,9}", app_id):
                raise ValueError("请在当前游戏独立设置中填写 Steam App ID")
            url = f"steam://rungameid/{app_id}"
            marker = self._steam_marker(game_id)
            marker.touch()
            try:
                os.startfile(url)
            except OSError:
                marker.unlink(missing_ok=True)
                raise
            return {"ok": True, "launched": url}
        if mode not in ("exe", "custom"):
            raise ValueError("未知的启动方式")
        if mode == "custom":
            exe = game.custom_executable.strip().strip('"')
        args = (game.custom_args if mode == "custom" else game.launch_args).strip()
        if not exe or not Path(exe).is_file():
            raise ValueError("启动程序不存在，请检查当前游戏独立设置中的路径")
        program = Path(exe).resolve()
        if mode == "custom" and program.suffix.lower() != ".exe":
            raise ValueError("自定义启动程序请选择 .exe 文件")
        # Windows 原样传递参数中的引号，程序路径单独指定。
        command = subprocess.list2cmdline([str(program)]) + (" " + args if args else "")
        subprocess.Popen(command, executable=str(program), cwd=str(program.parent), shell=False)
        return {"ok": True, "launched": str(program)}

    def _steam_marker(self, game_id):
        key = hashlib.sha256(game_id.encode()).hexdigest()
        return Path(self.store.global_config.manager_data_dir) / (".steam-launch-" + key)

    def consume_steam_request(self, game_id):
        marker = self._steam_marker(game_id)
        try:
            age = time.time() - marker.stat().st_mtime
            marker.unlink()
            return 0 <= age <= 90
        except FileNotFoundError:
            return False

    @staticmethod
    def run_steam_command(command):
        if not command or not Path(command[0]).is_file():
            raise ValueError("Steam 原始游戏程序不存在")
        return subprocess.Popen(command, cwd=str(Path(command[0]).resolve().parent))

    def undo_operations(self, game_id: str, operation_ids: List[str]) -> List[str]:
        return self.store.undo_operations(game_id, operation_ids)

    def run_ai_workflow(self, game_id: str, user_query: str, history: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
        preset = self.store.get_active_ai_preset()
        if not preset:
            return {"ok": False, "reply": "请先在全局设置中创建并启用一个 AI API 预设"}
        engine = AIAgentEngine(preset, self.store, game_id)
        return engine.run_agent(user_query, history=history)
