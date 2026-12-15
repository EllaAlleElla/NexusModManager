"""
数据模型定义与默认配置工厂
涵盖全局设置、游戏独立配置、模组条目、依赖边、预设、撤销操作记录及 AI API 预设。
"""
from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


def new_id(prefix: str = "") -> str:
    uid = uuid.uuid4().hex[:12]
    return f"{prefix}_{uid}" if prefix else uid


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ============================================================================
# 1. 全局设置与 AI API 预设
# ============================================================================

@dataclass
class AIPreset:
    id: str
    name: str
    provider: str = "anthropic"  # "anthropic" | "openai_compatible"
    base_url: str = ""           # Anthropic 为空则用官方默认；OpenAI兼容格式填如 https://api.openai.com/v1
    api_key: str = ""
    model: str = "claude-opus-5-5"
    effort: str = "high"         # low | medium | high | xhigh | max
    max_tokens: int = 16000
    enable_thinking: bool = True
    temperature: float = 0.2     # 仅用于 openai_compatible 预设
    system_prompt_extra: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AIPreset":
        defaults = {
            "id": new_id("ai"),
            "name": "默认 AI 预设",
            "provider": "anthropic",
            "base_url": "",
            "api_key": "",
            "model": "claude-opus-5-5",
            "effort": "high",
            "max_tokens": 16000,
            "enable_thinking": True,
            "temperature": 0.2,
            "system_prompt_extra": "",
        }
        merged = {**defaults, **{k: v for k, v in data.items() if k in defaults}}
        return cls(**merged)


@dataclass
class GlobalConfig:
    manager_data_dir: str
    backup_dir: str
    archive_repo_dir: str
    downloads_watch_dir: str
    nexus_api_key: str = ""
    check_updates_on_startup: bool = True
    active_ai_preset_id: str = ""
    ai_presets: List[AIPreset] = field(default_factory=list)
    active_game_id: str = ""
    seven_zip_path: str = ""
    winrar_path: str = ""
    bandizip_path: str = ""

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["ai_presets"] = [p.to_dict() for p in self.ai_presets]
        return d

    @classmethod
    def create_default(cls, base_dir: Path) -> "GlobalConfig":
        data_dir = (base_dir / "manager_data").resolve()
        user_downloads = Path.home() / "Downloads"
        seven_zip = r"C:\Program Files\7-Zip\7z.exe"
        if not os.path.exists(seven_zip):
            seven_zip = ""
        winrar = r"C:\Program Files\WinRAR\WinRAR.exe"
        if not os.path.exists(winrar):
            winrar = ""
        bandizip = r"C:\Program Files\Bandizip\Bandizip.exe"
        if not os.path.exists(bandizip):
            bandizip = ""

        default_ai = AIPreset(
            id="ai_anthropic_default",
            name="Claude 官方默认 (claude-opus-5-5)",
            provider="anthropic",
            base_url="",
            api_key="",
            model="claude-opus-5-5",
            effort="high",
            max_tokens=16000,
            enable_thinking=True,
        )
        openai_example = AIPreset(
            id="ai_openai_compat_template",
            name="OpenAI 官方",
            provider="openai_compatible",
            base_url="https://api.openai.com/v1",
            api_key="",
            model="gpt-4o",
            max_tokens=8192,
            temperature=0.2,
        )
        return cls(
            manager_data_dir=str(data_dir),
            backup_dir=str((data_dir / "backups").resolve()),
            archive_repo_dir=str((data_dir / "archives").resolve()),
            downloads_watch_dir=str(user_downloads) if user_downloads.exists() else str((data_dir / "downloads").resolve()),
            nexus_api_key="",
            check_updates_on_startup=True,
            active_ai_preset_id=default_ai.id,
            ai_presets=[default_ai, openai_example],
            active_game_id="",
            seven_zip_path=seven_zip,
            winrar_path=winrar,
            bandizip_path=bandizip,
        )

    @classmethod
    def from_dict(cls, data: Dict[str, Any], base_dir: Path) -> "GlobalConfig":
        default_cfg = cls.create_default(base_dir)
        presets_raw = data.get("ai_presets")
        presets = [AIPreset.from_dict(p) for p in presets_raw] if isinstance(presets_raw, list) else default_cfg.ai_presets
        return cls(
            manager_data_dir=data.get("manager_data_dir", default_cfg.manager_data_dir),
            backup_dir=data.get("backup_dir", default_cfg.backup_dir),
            archive_repo_dir=data.get("archive_repo_dir", default_cfg.archive_repo_dir),
            downloads_watch_dir=data.get("downloads_watch_dir", default_cfg.downloads_watch_dir),
            nexus_api_key=data.get("nexus_api_key", ""),
            check_updates_on_startup=bool(data.get("check_updates_on_startup", True)),
            active_ai_preset_id=data.get("active_ai_preset_id", presets[0].id if presets else ""),
            ai_presets=presets,
            active_game_id=data.get("active_game_id", ""),
            seven_zip_path=data.get("seven_zip_path", default_cfg.seven_zip_path),
            winrar_path=data.get("winrar_path", default_cfg.winrar_path),
            bandizip_path=data.get("bandizip_path", default_cfg.bandizip_path),
        )


# ============================================================================
# 2. 游戏独立配置与处理规则
# ============================================================================

@dataclass
class GameProcessingDefaults:
    extract_archive: bool = True                  # 是否解压压缩包
    extract_nested: bool = True                   # 存在嵌套压缩包/单层嵌套文件夹时是否提取最终有效文件
    extractor_tool: str = "auto"                  # "auto" | "builtin" | "7z" | "winrar" | "bandizip"
    target_format: str = "auto"                   # "auto" | "folder" | "pak" | "dll" | "json" | "zip" | "package" | "plugins_folder" | "custom"
    custom_target_extensions: List[str] = field(default_factory=list)
    naming_preference: str = "nexus_mod_name"     # "nexus_mod_name" | "nexus_file_name" | "nexus_file_desc" | "local_filename" | "github_repo" | "github_release" | "folder_level_name" | "manifest_name"
    naming_folder_level: int = 1                  # 当选择“不同层级的文件夹名”时取第几层
    include_version_in_name: bool = True          # 展示或重命名时是否附带版本号
    include_author_in_name: bool = True           # 是否附带作者名
    preserve_user_subfolders: bool = True         # 保留玩家原本在 mods 文件夹内创建的子文件夹分类
    auto_merge_addon_rules: List[str] = field(
        default_factory=lambda: [
            "same_name_folder_innermost",
            "i18n_single_json",
            "same_structure_replace",
        ]
    )
    keep_old_versions_on_update: bool = True      # 更新时自动将旧版本保存在管理器自身文件夹以免共存冲突

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GameProcessingDefaults":
        base = cls()
        d = base.to_dict()
        for k, v in data.items():
            if k in d:
                d[k] = v
        return cls(**d)


@dataclass
class GameConfig:
    id: str
    name: str
    nexus_domain: str = ""                        # 例如 stardewvalley, baldursgate3, potioncraft, sims4
    steam_app_id: str = ""
    game_install_dir: str = ""
    mods_dir: str = ""
    downloads_watch_dir: str = ""
    registered_nexus_ids: List[str] = field(default_factory=list)
    install_rules: Dict[str, Dict[str, str]] = field(default_factory=dict)
    executable_path: str = ""
    launch_mode: str = "auto"
    custom_executable: str = ""
    custom_args: str = ""
    launch_args: str = ""                         # 游戏原本启动项 / 自定义启动参数
    version_detect_file: str = ""                 # 可选：exe/dll/文本文件用于识别游戏本体版本
    detected_game_version: str = ""
    mod_api_type: str = "none"                    # "none" | "smapi" | "bepinex" | "bg3se" | "script_hook" | "custom"
    mod_api_version: str = ""
    mod_api_path: str = ""
    processing: GameProcessingDefaults = field(default_factory=GameProcessingDefaults)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["processing"] = self.processing.to_dict()
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GameConfig":
        base = cls(id=data.get("id", new_id("game")), name=data.get("name", "未命名游戏"))
        d = base.to_dict()
        for k, v in data.items():
            if k in d and k != "processing":
                d[k] = v
        proc = GameProcessingDefaults.from_dict(data.get("processing", {}))
        d["processing"] = proc
        return cls(**d)


# ============================================================================
# 3. 模组、版本库、依赖、附属关系、预设与操作撤销
# ============================================================================

@dataclass
class ModVersionRecord:
    version: str
    file_id: str = ""
    stored_path: str = ""         # 保存在管理器隔离仓/旧版本库中的路径
    source_archive: str = ""      # 原始下载压缩包备份路径
    installed_at: str = ""
    compatible_game_versions: List[str] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ModVersionRecord":
        base = cls(version=str(data.get("version", "1.0.0")))
        d = base.to_dict()
        for k, v in data.items():
            if k in d:
                d[k] = v
        return cls(**d)


@dataclass
class ModEntry:
    id: str
    game_id: str
    display_name: str
    author: str = ""
    current_version: str = ""
    # 来源与追踪
    nexus_mod_id: str = ""          # 尾号
    nexus_domain: str = ""
    nexus_url: str = ""
    nexus_verified: bool = False
    nexus_page_exists: Optional[bool] = None
    latest_nexus_version: str = ""
    latest_nexus_file_id: str = ""
    update_available: bool = False
    do_not_track: bool = False
    tracking_source: str = ""       # "manifest.json" | "readme" | "manual" | "url" | "filename"
    # 各渠道名称缓存（用于不同命名偏好展示）
    names_cache: Dict[str, str] = field(default_factory=dict)
    # 路径与分类
    install_rel_path: str = ""      # 相对于游戏 mods_dir 的路径，保留玩家子文件夹结构
    user_folder_group: str = ""     # 玩家自定义子文件夹分组路径
    file_format: str = ""           # folder / pak / dll / json / package 等
    enabled: bool = True
    isolated_dir_path: str = ""     # 禁用/隔离时在管理器内的保管路径
    is_local_created: bool = False  # 本地创建标记：任何自动处理都不去动它，只管启用或隔离
    # 附属 / 翻译关系
    is_addon_of_mod_id: str = ""    # 主模组 ID
    addon_relation_type: str = ""   # "translation" | "patch" | "addon" | ""
    addon_status: str = ""          # "" | "pending" | "auto_merged" | "manual_required" | "parent_updated_addon_stale" | "ignored"
    disable_auto_merge: bool = False
    addon_last_parent_version: str = ""
    # 组与版本记录
    group_ids: List[str] = field(default_factory=list)
    versions: List[ModVersionRecord] = field(default_factory=list)
    compatible_game_versions: List[str] = field(default_factory=list)
    manifest_raw: Dict[str, Any] = field(default_factory=dict)
    readme_excerpt: str = ""
    notes: str = ""
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["versions"] = [v.to_dict() for v in self.versions]
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ModEntry":
        base = cls(
            id=data.get("id", new_id("mod")),
            game_id=data.get("game_id", ""),
            display_name=data.get("display_name", "未命名模组"),
        )
        d = base.to_dict()
        for k, v in data.items():
            if k in d and k != "versions":
                d[k] = v
        d["versions"] = [ModVersionRecord.from_dict(x) for x in data.get("versions", [])]
        return cls(**d)


@dataclass
class ModDependency:
    """单向依赖：source_mod_id 依赖 target_mod_id（允许 A->B, C->B, B->C, C->D, D->无）"""
    id: str
    game_id: str
    source_mod_id: str
    target_mod_id: str
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ModDependency":
        return cls(
            id=data.get("id", new_id("dep")),
            game_id=data.get("game_id", ""),
            source_mod_id=data.get("source_mod_id", ""),
            target_mod_id=data.get("target_mod_id", ""),
            note=data.get("note", ""),
        )


@dataclass
class ModGroup:
    id: str
    game_id: str
    name: str
    description: str = ""
    mod_ids: List[str] = field(default_factory=list)
    require_all_together: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ModGroup":
        return cls(
            id=data.get("id", new_id("grp")),
            game_id=data.get("game_id", ""),
            name=data.get("name", "未命名模组组"),
            description=data.get("description", ""),
            mod_ids=list(data.get("mod_ids", [])),
            require_all_together=bool(data.get("require_all_together", True)),
        )


@dataclass
class ModPresetItem:
    mod_id: str
    enabled: bool = True
    pinned_version: str = "latest"  # "latest" 或具体版本号

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ModPresetItem":
        return cls(
            mod_id=data.get("mod_id", ""),
            enabled=bool(data.get("enabled", True)),
            pinned_version=str(data.get("pinned_version", "latest")),
        )


@dataclass
class ModPreset:
    id: str
    game_id: str
    name: str
    description: str = ""
    target_game_version: str = ""
    mod_api_type: str = ""
    mod_api_version: str = ""
    launch_args_override: str = ""
    items: List[ModPresetItem] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["items"] = [i.to_dict() for i in self.items]
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ModPreset":
        items = [ModPresetItem.from_dict(x) for x in data.get("items", [])]
        return cls(
            id=data.get("id", new_id("preset")),
            game_id=data.get("game_id", ""),
            name=data.get("name", "默认预设"),
            description=data.get("description", ""),
            target_game_version=data.get("target_game_version", ""),
            mod_api_type=data.get("mod_api_type", ""),
            mod_api_version=data.get("mod_api_version", ""),
            launch_args_override=data.get("launch_args_override", ""),
            items=items,
            created_at=data.get("created_at", now_iso()),
            updated_at=data.get("updated_at", now_iso()),
        )


@dataclass
class OperationRecord:
    """支持一键撤销单个或多个自动操作的快照记录"""
    id: str
    game_id: str
    op_type: str             # "auto_merge" | "update_mod" | "install_mod" | "move_folder" | "apply_preset" | "i18n_autofill" | "batch_reimport"
    summary: str
    created_at: str
    backup_snapshot_dir: str  # 操作前受影响文件的完整备份目录
    affected_mod_ids: List[str] = field(default_factory=list)
    target_paths: List[str] = field(default_factory=list)
    metadata_before: Dict[str, Any] = field(default_factory=dict)
    undone: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "OperationRecord":
        return cls(
            id=data.get("id", new_id("op")),
            game_id=data.get("game_id", ""),
            op_type=data.get("op_type", "auto_merge"),
            summary=data.get("summary", ""),
            created_at=data.get("created_at", now_iso()),
            backup_snapshot_dir=data.get("backup_snapshot_dir", ""),
            affected_mod_ids=list(data.get("affected_mod_ids", [])),
            target_paths=list(data.get("target_paths", [])),
            metadata_before=dict(data.get("metadata_before", {})),
            undone=bool(data.get("undone", False)),
        )


# 内置常见游戏模板，方便玩家快速新增（涵盖星露谷、博德3、针影裁梦、模拟人生、药剂工艺等）
BUILTIN_GAME_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "stardewvalley": {
        "name": "星露谷物语 (Stardew Valley)",
        "nexus_domain": "stardewvalley",
        "steam_app_id": "413150",
        "mod_api_type": "smapi",
        "processing": {
            "extract_archive": True,
            "extract_nested": True,
            "target_format": "folder",
            "naming_preference": "manifest_name",
            "preserve_user_subfolders": True,
        },
    },
    "baldursgate3": {
        "name": "博德之门3 (Baldur's Gate 3)",
        "nexus_domain": "baldursgate3",
        "steam_app_id": "1086940",
        "mod_api_type": "bg3se",
        "processing": {
            "extract_archive": True,
            "extract_nested": True,
            "target_format": "pak",
            "custom_target_extensions": [".pak", ".json", ".lsx"],
            "naming_preference": "nexus_mod_name",
            "preserve_user_subfolders": True,
        },
    },
    "sims4": {
        "name": "模拟人生4 (The Sims 4)",
        "nexus_domain": "thesims4",
        "steam_app_id": "1222670",
        "mod_api_type": "none",
        "processing": {
            "extract_archive": True,
            "extract_nested": True,
            "target_format": "package",
            "custom_target_extensions": [".package", ".ts4script"],
            "naming_preference": "local_filename",
            "preserve_user_subfolders": True,
        },
    },
    "potioncraft": {
        "name": "药剂工艺 (Potion Craft)",
        "nexus_domain": "potioncraftalchemistsimulator",
        "steam_app_id": "1210320",
        "mod_api_type": "bepinex",
        "processing": {
            "extract_archive": True,
            "extract_nested": True,
            "target_format": "dll",
            "custom_target_extensions": [".dll", ".json"],
            "naming_preference": "nexus_mod_name",
            "preserve_user_subfolders": True,
        },
    },
    "custom_steam": {
        "name": "自定义 Steam 游戏（含针影裁梦等）",
        "nexus_domain": "",
        "steam_app_id": "",
        "mod_api_type": "bepinex",
        "processing": {
            "extract_archive": True,
            "extract_nested": True,
            "target_format": "auto",
            "naming_preference": "nexus_mod_name",
            "preserve_user_subfolders": True,
        },
    },
}
