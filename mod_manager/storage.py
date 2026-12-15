"""
持久化状态存储与快照/回滚管理
管理 global_config.json 与按游戏划分的 state.json（游戏设置、模组列表、依赖、组、预设、操作快照）。
"""
from __future__ import annotations

import json
import os
import shutil
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from .models import (
    AIPreset,
    GameConfig,
    GlobalConfig,
    ModDependency,
    ModEntry,
    ModGroup,
    ModPreset,
    OperationRecord,
    new_id,
    now_iso,
)


class StateStore:
    def __init__(self, app_root: Path):
        self.app_root = app_root.resolve()
        self.global_config_path = self.app_root / "global_config.json"
        self._lock = threading.RLock()
        self.global_config = self._load_or_init_global()
        self.ensure_manager_dirs()

    def _load_or_init_global(self) -> GlobalConfig:
        if self.global_config_path.exists():
            try:
                raw = json.loads(self.global_config_path.read_text(encoding="utf-8"))
                cfg = GlobalConfig.from_dict(raw, self.app_root)
                return cfg
            except Exception:
                pass
        cfg = GlobalConfig.create_default(self.app_root)
        self._write_json(self.global_config_path, cfg.to_dict())
        return cfg

    def ensure_manager_dirs(self) -> None:
        for p in [
            self.global_config.manager_data_dir,
            self.global_config.backup_dir,
            self.global_config.archive_repo_dir,
            self.global_config.downloads_watch_dir,
            str(Path(self.global_config.manager_data_dir) / "games"),
            str(Path(self.global_config.manager_data_dir) / "isolated"),
            str(Path(self.global_config.manager_data_dir) / "old_versions"),
            str(Path(self.global_config.manager_data_dir) / "snapshots"),
        ]:
            if p:
                Path(p).mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _write_json(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def save_global_config(self) -> None:
        with self._lock:
            self.ensure_manager_dirs()
            self._write_json(self.global_config_path, self.global_config.to_dict())

    def get_active_ai_preset(self) -> Optional[AIPreset]:
        for p in self.global_config.ai_presets:
            if p.id == self.global_config.active_ai_preset_id:
                return p
        return self.global_config.ai_presets[0] if self.global_config.ai_presets else None

    # ------------------------------------------------------------------
    # 按游戏独立存储的目录与文件
    # ------------------------------------------------------------------
    def _games_root(self) -> Path:
        return Path(self.global_config.manager_data_dir) / "games"

    def _game_file(self, game_id: str) -> Path:
        return self._games_root() / f"{game_id}.json"

    def game_isolated_dir(self, game_id: str) -> Path:
        p = Path(self.global_config.manager_data_dir) / "isolated" / game_id
        p.mkdir(parents=True, exist_ok=True)
        return p

    def game_old_versions_dir(self, game_id: str) -> Path:
        p = Path(self.global_config.manager_data_dir) / "old_versions" / game_id
        p.mkdir(parents=True, exist_ok=True)
        return p

    def game_archives_dir(self, game_id: str) -> Path:
        p = Path(self.global_config.archive_repo_dir) / game_id
        p.mkdir(parents=True, exist_ok=True)
        return p

    def list_games(self) -> List[GameConfig]:
        with self._lock:
            root = self._games_root()
            root.mkdir(parents=True, exist_ok=True)
            games: List[GameConfig] = []
            for fp in sorted(root.glob("*.json")):
                try:
                    raw = json.loads(fp.read_text(encoding="utf-8"))
                    games.append(GameConfig.from_dict(raw.get("game", {})))
                except Exception:
                    continue
            return games

    def load_game_bundle(self, game_id: str) -> Dict[str, Any]:
        with self._lock:
            fp = self._game_file(game_id)
            if not fp.exists():
                raise FileNotFoundError(f"未找到游戏配置: {game_id}")
            raw = json.loads(fp.read_text(encoding="utf-8"))
            return {
                "game": GameConfig.from_dict(raw.get("game", {})),
                "mods": [ModEntry.from_dict(m) for m in raw.get("mods", [])],
                "dependencies": [ModDependency.from_dict(d) for d in raw.get("dependencies", [])],
                "groups": [ModGroup.from_dict(g) for g in raw.get("groups", [])],
                "presets": [ModPreset.from_dict(p) for p in raw.get("presets", [])],
                "operations": [OperationRecord.from_dict(o) for o in raw.get("operations", [])],
            }

    def save_game_bundle(
        self,
        game: GameConfig,
        mods: List[ModEntry],
        dependencies: List[ModDependency],
        groups: List[ModGroup],
        presets: List[ModPreset],
        operations: List[OperationRecord],
    ) -> None:
        with self._lock:
            payload = {
                "game": game.to_dict(),
                "mods": [m.to_dict() for m in mods],
                "dependencies": [d.to_dict() for d in dependencies],
                "groups": [g.to_dict() for g in groups],
                "presets": [p.to_dict() for p in presets],
                "operations": [o.to_dict() for o in operations],
            }
            self._write_json(self._game_file(game.id), payload)

    def create_or_update_game(self, game: GameConfig) -> GameConfig:
        with self._lock:
            fp = self._game_file(game.id)
            if fp.exists():
                bundle = self.load_game_bundle(game.id)
                self.save_game_bundle(
                    game,
                    bundle["mods"],
                    bundle["dependencies"],
                    bundle["groups"],
                    bundle["presets"],
                    bundle["operations"],
                )
            else:
                self.save_game_bundle(game, [], [], [], [], [])
            if not self.global_config.active_game_id:
                self.global_config.active_game_id = game.id
                self.save_global_config()
            return game

    def delete_game(self, game_id: str) -> None:
        with self._lock:
            fp = self._game_file(game_id)
            if fp.exists():
                fp.unlink()
            if self.global_config.active_game_id == game_id:
                rem = self.list_games()
                self.global_config.active_game_id = rem[0].id if rem else ""
                self.save_global_config()

    # ------------------------------------------------------------------
    # 快照与一键撤销系统
    # ------------------------------------------------------------------
    def create_snapshot(
        self,
        game_id: str,
        op_type: str,
        summary: str,
        paths_to_backup: List[Path],
        affected_mod_ids: Optional[List[str]] = None,
        metadata_before: Optional[Dict[str, Any]] = None,
    ) -> OperationRecord:
        op_id = new_id("op")
        snap_root = Path(self.global_config.manager_data_dir) / "snapshots" / game_id / op_id
        snap_root.mkdir(parents=True, exist_ok=True)
        manifest_items: List[Dict[str, Any]] = []

        for idx, p in enumerate(paths_to_backup):
            p = Path(p)
            item_dir = snap_root / f"item_{idx}"
            existed = p.exists()
            entry = {
                "original_path": str(p.resolve()),
                "existed": existed,
                "is_dir": p.is_dir() if existed else False,
                "backup_rel": f"item_{idx}",
            }
            if existed:
                if p.is_dir():
                    shutil.copytree(p, item_dir, dirs_exist_ok=True)
                else:
                    item_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, item_dir / p.name)
            manifest_items.append(entry)

        (snap_root / "_manifest.json").write_text(
            json.dumps(manifest_items, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        record = OperationRecord(
            id=op_id,
            game_id=game_id,
            op_type=op_type,
            summary=summary,
            created_at=now_iso(),
            backup_snapshot_dir=str(snap_root),
            affected_mod_ids=list(affected_mod_ids or []),
            target_paths=[str(Path(p).resolve()) for p in paths_to_backup],
            metadata_before=dict(metadata_before or {}),
            undone=False,
        )
        return record

    def undo_operations(self, game_id: str, operation_ids: List[str]) -> List[str]:
        """按逆序撤销指定的一个或多个操作"""
        with self._lock:
            bundle = self.load_game_bundle(game_id)
            ops: List[OperationRecord] = bundle["operations"]
            mods: List[ModEntry] = bundle["mods"]
            target_set = set(operation_ids)
            logs: List[str] = []

            # 从新到旧撤销，确保文件回退一致性
            for op in reversed(ops):
                if op.id not in target_set or op.undone:
                    continue
                snap_root = Path(op.backup_snapshot_dir)
                manifest_path = snap_root / "_manifest.json"
                if manifest_path.exists():
                    items = json.loads(manifest_path.read_text(encoding="utf-8"))
                    for entry in items:
                        orig = Path(entry["original_path"])
                        backup_item = snap_root / entry["backup_rel"]
                        if orig.exists():
                            if orig.is_dir():
                                shutil.rmtree(orig, ignore_errors=True)
                            else:
                                orig.unlink(missing_ok=True)
                        if entry.get("existed"):
                            if entry.get("is_dir"):
                                shutil.copytree(backup_item, orig, dirs_exist_ok=True)
                            else:
                                orig.parent.mkdir(parents=True, exist_ok=True)
                                files = list(backup_item.iterdir())
                                if files:
                                    shutil.copy2(files[0], orig)

                # 若快照保存了修改前的 mod 元数据，也一并恢复
                mods_snapshot = op.metadata_before.get("mods")
                if isinstance(mods_snapshot, dict):
                    mod_map = {m.id: m for m in mods}
                    for mid, mdict in mods_snapshot.items():
                        if mdict is None:
                            mods = [m for m in mods if m.id != mid]
                        else:
                            restored = ModEntry.from_dict(mdict)
                            if mid in mod_map:
                                idx = mods.index(mod_map[mid])
                                mods[idx] = restored
                            else:
                                mods.append(restored)

                op.undone = True
                logs.append(f"已撤销 [{op.created_at}] {op.summary}")

            bundle["mods"] = mods
            self.save_game_bundle(
                bundle["game"],
                bundle["mods"],
                bundle["dependencies"],
                bundle["groups"],
                bundle["presets"],
                ops,
            )
            return logs
