"""
压缩包解压、嵌套结构提取、多游戏格式适配、自动合并附属/翻译模组、以及缺失字段检测。
支持：
- 内置 zipfile、外部 7-Zip / WinRAR / Bandizip 调用
- 嵌套压缩包及无意义外层套娃文件夹自动展开
- 按游戏设定抽取最终目标格式（folder, pak, dll, json, package, ts4script, 自定义后缀等）
- 玩家子文件夹结构保留与迁移
- 附属/翻译模组三大默认自动处理流程：
  1) 同名文件夹合并（多个同名文件夹则合并最里层一级）
  2) 主模组存在 i18n 目录且附属为单 json（如 zh.json / zh-CN.json）时放入 i18n 目录
  3) 结构基本相同或附属内部为主模组同名文件时，对应内容替换
- 主模组更新后，对 i18n / json 字段进行缺漏检查，返回缺失键值以呼叫 AI 自动补全
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .models import GameConfig, GameProcessingDefaults, GlobalConfig
from .nexus_client import strip_json_comments

ARCHIVE_EXTS = {".zip", ".7z", ".rar", ".tar", ".gz"}


def detect_archive_tool(global_cfg: GlobalConfig, preferred: str = "auto") -> str:
    if preferred != "auto":
        return preferred
    if global_cfg.seven_zip_path and Path(global_cfg.seven_zip_path).exists():
        return "7z"
    if global_cfg.bandizip_path and Path(global_cfg.bandizip_path).exists():
        return "bandizip"
    if global_cfg.winrar_path and Path(global_cfg.winrar_path).exists():
        return "winrar"
    return "builtin"


def extract_archive(
    archive_path: Path,
    dest_dir: Path,
    global_cfg: GlobalConfig,
    tool_pref: str = "auto",
) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    tool = detect_archive_tool(global_cfg, tool_pref)
    ext = archive_path.suffix.lower()

    if tool == "builtin" and ext == ".zip":
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                # 防止 zip slip 路径穿越
                target_path = (dest_dir / member.filename).resolve()
                if not target_path.is_relative_to(dest_dir.resolve()):
                    continue
                zf.extract(member, dest_dir)
        return dest_dir

    # 使用外部解压器
    exe = ""
    if tool == "7z" and global_cfg.seven_zip_path and Path(global_cfg.seven_zip_path).exists():
        exe = global_cfg.seven_zip_path
        cmd = [exe, "x", str(archive_path), f"-o{dest_dir}", "-y"]
    elif tool == "bandizip" and global_cfg.bandizip_path and Path(global_cfg.bandizip_path).exists():
        exe = global_cfg.bandizip_path
        cmd = [exe, "x", "-y", f"-o:{dest_dir}", str(archive_path)]
    elif tool == "winrar" and global_cfg.winrar_path and Path(global_cfg.winrar_path).exists():
        exe = global_cfg.winrar_path
        cmd = [exe, "x", "-y", str(archive_path), str(dest_dir) + os.sep]
    elif ext == ".zip":
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                target_path = (dest_dir / member.filename).resolve()
                if target_path.is_relative_to(dest_dir.resolve()):
                    zf.extract(member, dest_dir)
        return dest_dir
    else:
        raise RuntimeError(
            f"无法解压 {archive_path.name}：请先在全局设置中指定 7-Zip / WinRAR / Bandizip 路径"
        )

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"解压失败 ({tool}): {proc.stderr or proc.stdout}")
    return dest_dir


def unwrap_nested_archives_and_folders(
    root_dir: Path,
    global_cfg: GlobalConfig,
    tool_pref: str = "auto",
    max_depth: int = 3,
) -> Tuple[Path, List[str]]:
    """
    展开嵌套压缩包，并识别单层无意义套娃目录（排除本身就含 manifest.json 的根目录）。
    返回：(最合理的载荷根目录, 经过的各层文件夹名称记录)
    """
    folder_levels: List[str] = []
    # 先解嵌套压缩包
    for _ in range(max_depth):
        nested = [p for p in root_dir.rglob("*") if p.is_file() and p.suffix.lower() in ARCHIVE_EXTS]
        if not nested:
            break
        for arc in nested:
            sub_out = arc.parent / f"__extracted_{arc.stem}"
            extract_archive(arc, sub_out, global_cfg, tool_pref)
            arc.unlink(missing_ok=True)

    current = root_dir
    for _ in range(max_depth + 2):
        entries = [e for e in current.iterdir() if e.name not in {"__MACOSX", ".DS_Store", "thumbs.db"}]
        if len(entries) == 1 and entries[0].is_dir():
            # 如果内层目录是已知标准模组容器（如 BepInEx/plugins 或 manifest 所在层），仍记录层级
            only_dir = entries[0]
            folder_levels.append(only_dir.name)
            # 若当前这层名本身是插件/模组根特征且里面还有更深一层，需要谨慎判断
            # 若 only_dir 内部直接包含 manifest.json 或 .pak/.dll/.package 等，说明 only_dir 就是模组文件夹本体，
            # 是否继续下钻取决于再下一层是什么。如果 current 本身已经有 manifest.json，停止下钻
            if (current / "manifest.json").exists():
                break
            # 如果 only_dir 名字叫 BepInEx 或 Data 或 Mods，且内部仅含 plugins/xxx，则记录并下钻到具体包或保留
            current = only_dir
        else:
            break

    return current, folder_levels


def prepare_mod_payload(
    source_path: Path,
    work_dir: Path,
    game_cfg: GameConfig,
    global_cfg: GlobalConfig,
) -> Dict[str, Any]:
    """
    根据游戏独立设置处理下载的模组压缩包或文件夹：
    - 是否解压
    - 是否提取嵌套
    - 目标输出格式过滤（pak / dll / json / package / folder / auto / custom）
    返回处理后的临时根目录、候选名称表及文件格式信息。
    """
    proc: GameProcessingDefaults = game_cfg.processing
    work_dir.mkdir(parents=True, exist_ok=True)
    candidate_names: Dict[str, str] = {"local_filename": source_path.stem}
    folder_levels: List[str] = []

    if source_path.is_file() and source_path.suffix.lower() in ARCHIVE_EXTS:
        if not proc.extract_archive:
            # 不解压，直接保留原压缩包
            dest = work_dir / source_path.name
            shutil.copy2(source_path, dest)
            return {
                "payload_path": dest,
                "is_dir": False,
                "file_format": source_path.suffix.lstrip(".").lower(),
                "folder_levels": [],
                "candidate_names": candidate_names,
            }
        raw_out = work_dir / "_raw_extract"
        extract_archive(source_path, raw_out, global_cfg, proc.extractor_tool)
        if proc.extract_nested:
            payload_root, folder_levels = unwrap_nested_archives_and_folders(raw_out, global_cfg, proc.extractor_tool)
        else:
            payload_root = raw_out
    elif source_path.is_dir():
        payload_root = work_dir / source_path.name
        shutil.copytree(source_path, payload_root, dirs_exist_ok=True)
        if proc.extract_nested:
            payload_root, folder_levels = unwrap_nested_archives_and_folders(payload_root, global_cfg, proc.extractor_tool)
    else:
        dest = work_dir / source_path.name
        shutil.copy2(source_path, dest)
        return {
            "payload_path": dest,
            "is_dir": False,
            "file_format": source_path.suffix.lstrip(".").lower(),
            "folder_levels": [],
            "candidate_names": candidate_names,
        }

    for idx, lvl in enumerate(folder_levels, 1):
        candidate_names[f"folder_level_{idx}"] = lvl

    # 按目标格式抽取/整理
    fmt = (proc.target_format or "auto").lower()
    target_exts: List[str] = []
    if fmt == "pak":
        target_exts = [".pak"]
    elif fmt == "dll":
        target_exts = [".dll"]
    elif fmt == "json":
        target_exts = [".json"]
    elif fmt == "package":
        target_exts = [".package", ".ts4script"]
    elif fmt == "custom":
        target_exts = [e.lower() if e.startswith(".") else f".{e.lower()}" for e in proc.custom_target_extensions]

    final_dir = work_dir / "_prepared"
    final_dir.mkdir(parents=True, exist_ok=True)

    if target_exts:
        matched = [p for p in payload_root.rglob("*") if p.is_file() and p.suffix.lower() in target_exts]
        if len(matched) == 1 and fmt in {"pak", "dll", "json", "package"}:
            out_file = final_dir / matched[0].name
            shutil.copy2(matched[0], out_file)
            return {
                "payload_path": out_file,
                "is_dir": False,
                "file_format": matched[0].suffix.lstrip(".").lower(),
                "folder_levels": folder_levels,
                "candidate_names": candidate_names,
            }
        elif matched:
            for f in matched:
                rel = f.relative_to(payload_root)
                target = final_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, target)
            return {
                "payload_path": final_dir,
                "is_dir": True,
                "file_format": fmt,
                "folder_levels": folder_levels,
                "candidate_names": candidate_names,
            }

    # 默认 folder / plugins_folder / auto：保留整个提取后的载荷目录
    # 若 payload_root 下只有一个文件夹且该文件夹正是模组本体，保留其目录名
    items = [e for e in payload_root.iterdir() if e.name not in {"__MACOSX", ".DS_Store"}]
    if len(items) == 1 and items[0].is_dir():
        mod_dir = final_dir / items[0].name
        shutil.copytree(items[0], mod_dir, dirs_exist_ok=True)
        return {
            "payload_path": mod_dir,
            "is_dir": True,
            "file_format": "folder",
            "folder_levels": folder_levels,
            "candidate_names": candidate_names,
        }
    elif len(items) == 1 and items[0].is_file():
        out_f = final_dir / items[0].name
        shutil.copy2(items[0], out_f)
        return {
            "payload_path": out_f,
            "is_dir": False,
            "file_format": items[0].suffix.lstrip(".").lower() or "file",
            "folder_levels": folder_levels,
            "candidate_names": candidate_names,
        }
    else:
        named_dir = final_dir / (folder_levels[-1] if folder_levels else source_path.stem)
        shutil.copytree(payload_root, named_dir, dirs_exist_ok=True)
        return {
            "payload_path": named_dir,
            "is_dir": True,
            "file_format": "folder",
            "folder_levels": folder_levels,
            "candidate_names": candidate_names,
        }


# ============================================================================
# 附属 / 翻译模组自动合并引擎
# ============================================================================

def _find_all_dirs_named(root: Path, name_lower: str) -> List[Path]:
    hits: List[Path] = []
    if root.is_dir() and root.name.lower() == name_lower:
        hits.append(root)
    for p in root.rglob("*"):
        if p.is_dir() and p.name.lower() == name_lower:
            hits.append(p)
    # 按深度降序排列，最里层排第 0 位
    hits.sort(key=lambda x: len(x.parts), reverse=True)
    return hits


def _copy_merge_tree(src_dir: Path, dst_dir: Path, merged_files: List[str]) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    for item in src_dir.rglob("*"):
        if item.is_file():
            rel = item.relative_to(src_dir)
            target = dst_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            merged_files.append(str(target))


def auto_merge_addon_into_parent(
    parent_path: Path,
    addon_source_dir: Path,
    rules: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    按照玩家设置的默认操作流程尝试自动合并附属/汉化模组到主模组：
    1. same_name_folder_innermost:
       查找附属模组文件夹中是否存在和主模组同名的文件夹，若主模组或附属存在多个同名文件夹则合并最里层的一级
    2. i18n_single_json:
       若主模组存在 i18n 文件夹且附属模组载荷为单 json 文件（如 zh.json / zh-CN.json / default.json 等），放入 i18n 文件夹
    3. same_structure_replace:
       若主模组和附属模组文件结构基本相同，或附属模组内为主模组同名文件，则全部替换对应内容
    无法对应时返回 success=False, reason=...，以便转为手动操作。
    """
    if rules is None:
        rules = ["same_name_folder_innermost", "i18n_single_json", "same_structure_replace"]

    if not parent_path.exists():
        return {"success": False, "strategy": "", "merged_files": [], "reason": f"主模组路径不存在: {parent_path}"}

    if not addon_source_dir.exists():
        return {"success": False, "strategy": "", "merged_files": [], "reason": f"附属模组路径不存在: {addon_source_dir}"}

    # 收集附属所有文件
    if addon_source_dir.is_file():
        addon_files = [addon_source_dir]
    else:
        addon_files = [p for p in addon_source_dir.rglob("*") if p.is_file() and p.name not in {".DS_Store", "thumbs.db"}]

    if not addon_files:
        return {"success": False, "strategy": "", "merged_files": [], "reason": "附属模组中没有任何可合并文件"}

    merged_files: List[str] = []

    # 单文件主模组情况（如单 .pak / .dll）
    if parent_path.is_file():
        same_named = [f for f in addon_files if f.name.lower() == parent_path.name.lower()]
        if same_named and "same_structure_replace" in rules:
            shutil.copy2(same_named[0], parent_path)
            merged_files.append(str(parent_path))
            return {"success": True, "strategy": "same_structure_replace_single_file", "merged_files": merged_files, "reason": "已替换主模组同名文件"}
        return {"success": False, "strategy": "", "merged_files": [], "reason": "主模组为单文件且附属中无同名文件，需手动处理"}

    parent_name_lower = parent_path.name.lower()

    # 规则 1：同名文件夹匹配（多个同名则合并最里层一级）
    if "same_name_folder_innermost" in rules and addon_source_dir.is_dir():
        addon_same_dirs = _find_all_dirs_named(addon_source_dir, parent_name_lower)
        parent_same_dirs = _find_all_dirs_named(parent_path, parent_name_lower)
        if addon_same_dirs:
            innermost_addon = addon_same_dirs[0]  # 已按深度降序，[0]为最里层
            innermost_parent = parent_same_dirs[0] if parent_same_dirs else parent_path
            _copy_merge_tree(innermost_addon, innermost_parent, merged_files)
            return {
                "success": True,
                "strategy": "same_name_folder_innermost",
                "merged_files": merged_files,
                "reason": f"已将附属最里层同名目录 {innermost_addon.name} 合并至 {innermost_parent}",
            }

    # 规则 2：主模组存在 i18n 文件夹，且附属为单 json 文件（或仅含单个 json 如 zh.json）
    if "i18n_single_json" in rules:
        i18n_dirs = _find_all_dirs_named(parent_path, "i18n")
        json_files = [f for f in addon_files if f.suffix.lower() == ".json"]
        non_doc_files = [
            f for f in addon_files
            if not ("readme" in f.name.lower() or f.suffix.lower() in {".txt", ".md"})
        ]
        if i18n_dirs and len(non_doc_files) == 1 and len(json_files) == 1:
            target_i18n = i18n_dirs[0]
            dest = target_i18n / json_files[0].name
            shutil.copy2(json_files[0], dest)
            merged_files.append(str(dest))
            return {
                "success": True,
                "strategy": "i18n_single_json",
                "merged_files": merged_files,
                "reason": f"已将单文件 {json_files[0].name} 放入主模组 i18n 目录 ({target_i18n})",
            }

    # 规则 3：文件结构基本相同 / 同名文件覆盖
    if "same_structure_replace" in rules:
        parent_rel_map: Dict[str, Path] = {}
        parent_name_map: Dict[str, List[Path]] = {}
        for pf in parent_path.rglob("*"):
            if pf.is_file():
                rel_key = pf.relative_to(parent_path).as_posix().lower()
                parent_rel_map[rel_key] = pf
                parent_name_map.setdefault(pf.name.lower(), []).append(pf)

        # 计算附属相对路径与主模组重合度
        if addon_source_dir.is_dir():
            # 先剥去单层外包装目录再比较
            probe_root = addon_source_dir
            entries = [e for e in probe_root.iterdir() if e.name not in {"__MACOSX", ".DS_Store"}]
            if len(entries) == 1 and entries[0].is_dir():
                probe_root = entries[0]

            probe_files = [f for f in probe_root.rglob("*") if f.is_file()]
            rel_matches = []
            for af in probe_files:
                rk = af.relative_to(probe_root).as_posix().lower()
                if rk in parent_rel_map:
                    rel_matches.append((af, parent_rel_map[rk]))

            if rel_matches and len(rel_matches) >= max(1, len(probe_files) // 2):
                for af, target_pf in rel_matches:
                    shutil.copy2(af, target_pf)
                    merged_files.append(str(target_pf))
                # 若结构高度一致，附属里新增的文件（除readme外）也按相对路径放入
                for af in probe_files:
                    rk = af.relative_to(probe_root).as_posix().lower()
                    if rk not in parent_rel_map and "readme" not in af.name.lower():
                        extra_dst = parent_path / af.relative_to(probe_root)
                        extra_dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(af, extra_dst)
                        merged_files.append(str(extra_dst))
                return {
                    "success": True,
                    "strategy": "same_structure_replace",
                    "merged_files": merged_files,
                    "reason": f"结构匹配（重合 {len(rel_matches)} 个文件），已替换对应文件",
                }

        # 检查是否所有非说明文件都能在主模组内找到唯一同名目标文件
        payload_non_readme = [
            f for f in addon_files
            if "readme" not in f.name.lower() and not f.name.lower().endswith((".md", ".url"))
        ]
        name_match_pairs: List[Tuple[Path, Path]] = []
        ambiguous = False
        for af in payload_non_readme:
            hits = parent_name_map.get(af.name.lower(), [])
            if len(hits) == 1:
                name_match_pairs.append((af, hits[0]))
            elif len(hits) > 1:
                ambiguous = True
                break

        if payload_non_readme and not ambiguous and len(name_match_pairs) == len(payload_non_readme):
            for af, target_pf in name_match_pairs:
                shutil.copy2(af, target_pf)
                merged_files.append(str(target_pf))
            return {
                "success": True,
                "strategy": "same_filename_replace",
                "merged_files": merged_files,
                "reason": f"按主模组唯一同名文件匹配，替换了 {len(name_match_pairs)} 个文件",
            }

    return {
        "success": False,
        "strategy": "",
        "merged_files": [],
        "reason": "未命中默认自动合并规则（无同名目录、非单json+i18n、或结构/文件名存在歧义），已转为手动处理",
    }


# ============================================================================
# 翻译/附属缺失字段检查（主模组更新后比对缺漏词条，供 AI 自动补全）
# ============================================================================

def inspect_translation_missing_fields(parent_dir: Path, target_lang_hint: str = "zh") -> Dict[str, Any]:
    """
    扫描主模组目录下的 i18n/*.json 或语言文件，找出基准文件（default.json / en.json）与目标汉化文件（zh.json 等）
    之间缺失的键，以及多余的键。
    """
    if not parent_dir.exists() or parent_dir.is_file():
        return {"found": False, "reason": "主模组不是目录或不存在"}

    i18n_dirs = _find_all_dirs_named(parent_dir, "i18n")
    search_dir = i18n_dirs[0] if i18n_dirs else parent_dir

    json_files = sorted(search_dir.glob("*.json"))
    if not json_files:
        return {"found": False, "reason": f"未在 {search_dir} 中找到 json 语言文件"}

    base_file: Optional[Path] = None
    target_file: Optional[Path] = None

    for jf in json_files:
        stem = jf.stem.lower()
        if stem in {"default", "en", "en-us", "english"}:
            if base_file is None or stem == "default":
                base_file = jf
        if target_lang_hint.lower() in stem or stem in {"zh", "zh-cn", "zh_cn", "chinese", "chs"}:
            target_file = jf

    if not base_file:
        return {"found": False, "reason": "未找到基准英文/默认文件 (default.json / en.json)"}

    base_data = json.loads(strip_json_comments(base_file.read_text(encoding="utf-8-sig", errors="replace")))
    if target_file and target_file.exists():
        target_data = json.loads(strip_json_comments(target_file.read_text(encoding="utf-8-sig", errors="replace")))
    else:
        target_file = search_dir / "zh.json"
        target_data = {}

    if not isinstance(base_data, dict) or not isinstance(target_data, dict):
        return {"found": False, "reason": "语言文件顶层不是 JSON 键值对对象"}

    missing_keys = {k: v for k, v in base_data.items() if k not in target_data}
    obsolete_keys = [k for k in target_data.keys() if k not in base_data]

    return {
        "found": True,
        "i18n_dir": str(search_dir),
        "base_file": str(base_file),
        "target_file": str(target_file),
        "total_base_keys": len(base_data),
        "total_target_keys": len(target_data),
        "missing_count": len(missing_keys),
        "missing_entries": missing_keys,
        "obsolete_keys": obsolete_keys,
    }
