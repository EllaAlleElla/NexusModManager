"""External loader/plugin deployment, independent of the normal Mods tree."""
import os
import shutil
import tempfile
from pathlib import Path
from .archive_ops import ARCHIVE_EXTS, extract_archive
from .models import new_id


def validate(rule, check_files=True):
    if rule.get("mode") not in ("copy", "installer"):
        raise ValueError("请选择安装方式")
    source = Path(rule.get("source", ""))
    if source.anchor or ".." in source.parts or ":" in str(source):
        raise ValueError("包内路径必须是相对路径")
    if rule["mode"] == "copy":
        if rule.get("layout", "preserve") not in ("preserve", "strip_one"):
            raise ValueError("未知的包内目录处理方式")
        if rule.get("layout") == "strip_one" and rule.get("source"):
            raise ValueError("自动去掉最外层时，请留空包内路径")
        dest = Path(rule.get("dest", ""))
        if not dest.is_absolute() or dest == Path(dest.anchor) or (check_files and dest.exists() and not dest.is_dir()):
            raise ValueError("请指定完整的目标文件夹路径，不能直接写入磁盘根目录")


def deploy(store, game_id, path, rule):
    validate(rule)
    loose = [Path(p) for p in path] if isinstance(path, list) else []
    path = loose[0] if loose else Path(path)
    folder = path.is_dir()
    if not folder and not loose and rule["mode"] == "copy" and path.suffix.lower() not in ARCHIVE_EXTS:
        loose = [path]
    if loose and (any(not p.is_file() or p.is_symlink() for p in loose)
                  or len({p.name.casefold() for p in loose}) != len(loose)):
        raise ValueError("所选文件不存在、重名或包含链接")
    if not folder and not path.is_file():
        raise ValueError("请选择存在的文件或文件夹")
    if (loose or folder) and rule["mode"] != "copy":
        raise ValueError("文件夹或散文件仅支持复制方式")
    bundle = store.load_game_bundle(game_id)
    game = bundle["game"]
    installer = rule["mode"] == "installer"
    dest = (store.game_archives_dir(game_id) / new_id("installer") if installer else Path(rule["dest"])).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        if loose:
            for item in loose:
                if item.resolve() == (dest / item.name).resolve():
                    raise ValueError("文件已在目标目录，请使用“登记已有模组”")
                shutil.copy2(item, root / item.name)
        elif folder:
            if path.is_symlink() or path.resolve() == Path(path.resolve().anchor):
                raise ValueError("请选择具体的模组文件夹")
            root = path.resolve()
        elif path.suffix.lower() in ARCHIVE_EXTS:
            extract_archive(path, root, store.global_config, game.processing.extractor_tool)
        else:
            shutil.copy2(path, root / path.name)
        strip = rule.get("layout") == "strip_one"
        source = root if loose else root / rule.get("source", "")
        if folder:
            target_root = dest / root.name if not strip and not rule.get("source") else dest
            if target_root.resolve().is_relative_to(root):
                raise ValueError("源文件夹已在目标位置或包含目标目录，请使用“登记已有模组”")
        if not installer and strip and not folder and not loose:
            entries = list(root.iterdir())
            if len(entries) != 1 or not entries[0].is_dir() or entries[0].is_symlink():
                raise ValueError("压缩包顶层没有唯一的外层文件夹，未写入游戏目录。若顶层已是安装内容，请选“保留目录结构”，或手动填写包内目录。")
            source = entries[0]
        if not source.resolve().is_relative_to(root) or not source.exists():
            raise ValueError("未找到指定的包内路径，请检查压缩包层级")
        payload = [source] if source.is_file() else [p for p in source.rglob("*") if p.is_file()]
        if not payload:
            raise ValueError("安装内容为空")
        targets = []
        for item in payload:
            rel = item.name if source.is_file() else item.relative_to(source)
            if folder and not strip and not rule.get("source"):
                rel = Path(root.name) / rel
            target = dest / rel
            if folder and target.resolve().is_relative_to(root):
                raise ValueError("安装将覆盖源文件，请使用“登记已有模组”")
            if (not item.resolve().is_relative_to(root) or not target.resolve().is_relative_to(dest)
                    or item.is_symlink() or target.is_symlink() or target.is_dir() or ":" in str(rel)):
                raise ValueError(f"路径冲突或超出安装范围：{rel}")
            targets.append(target)
        op = store.create_snapshot(game_id, "external_install",
            f'{rule.get("name") or path.name} · {len(targets)} 个文件 → {dest}', targets)
        bundle["operations"].append(op)
        store.save_game_bundle(game, bundle["mods"], bundle["dependencies"], bundle["groups"],
                               bundle["presets"], bundle["operations"])
        try:
            for item, target in zip(payload, targets):
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
        except Exception:
            store.undo_operations(game_id, [op.id])
            raise
    message = f"已复制 {len(targets)} 个文件到 {dest}"
    if installer:
        message = f"已解压至 {dest}。请手动运行包内安装器。"
        try:
            os.startfile(str(dest))
        except (OSError, AttributeError):
            pass
    return {"message": message, "operation_id": op.id}

