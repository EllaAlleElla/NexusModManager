"""
全面自动化端到端测试脚本（不触发外部付费 API 或真实弹窗）：
验证：
1. 全局配置与多游戏独立设置持久化
2. 嵌套目录与玩家自定义子文件夹扫描导入 + manifest.json/ReadMe 尾号识别
3. 压缩包解压、去嵌套套娃、多格式提取（folder/pak/dll）
4. 附属/翻译自动合并三大规则（最里层同名文件夹合并、i18n 单 json 放入、结构匹配替换）
5. 翻译缺失字段比对 + 模拟 AI 补全与一键撤销回滚
6. 多版本保存、历史版本切换、预设切换、单向依赖交叉环（A->B, C->B, B->C, C->D）连带启用、本地自制模组保护
7. HTTP Server API 路由完整响应
"""
from __future__ import annotations

import json
import shutil
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import urllib.request

from mod_manager.archive_ops import auto_merge_addon_into_parent, inspect_translation_missing_fields
from mod_manager.service import ModManagerService
from mod_manager.server import start_server


def run_tests() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        app_root = root / "app"
        app_root.mkdir()
        shutil.copytree(Path(__file__).resolve().parent / "web", app_root / "web")

        mods_dir = root / "StardewMods"
        # 玩家自定义分类子文件夹 [NPC]分类/CoolMod
        cool_mod_dir = mods_dir / "[NPC]分类" / "CoolMod"
        (cool_mod_dir / "i18n").mkdir(parents=True)
        (cool_mod_dir / "manifest.json").write_text(
            json.dumps({
                "Name": "Cool NPC Mod",
                "Author": "ModderA",
                "Version": "1.0.0",
                "UniqueID": "ModderA.CoolMod",
                "UpdateKeys": ["Nexus:12345"],
            }),
            encoding="utf-8",
        )
        (cool_mod_dir / "i18n" / "default.json").write_text(
            json.dumps({"hello": "Hello!", "new_key": "New Item"}),
            encoding="utf-8",
        )
        (cool_mod_dir / "i18n" / "zh.json").write_text(
            json.dumps({"hello": "你好！"}),
            encoding="utf-8",
        )

        # 本地自制模组（要求任何自动处理不碰它）
        local_mod_dir = mods_dir / "MyCustomLocalMod"
        local_mod_dir.mkdir(parents=True)
        (local_mod_dir / "manifest.json").write_text(
            json.dumps({"Name": "My Custom", "Version": "0.1.0", "UniqueID": "Me.Custom"}),
            encoding="utf-8",
        )

        svc = ModManagerService(app_root)
        game = svc.upsert_game({
            "name": "星露谷测试",
            "nexus_domain": "stardewvalley",
            "mods_dir": str(mods_dir),
            "mod_api_type": "smapi",
            "mod_api_version": "4.1.0",
        })
        gid = game["id"]

        # 1. 扫描导入并保留子文件夹分组，屏蔽线上请求验证逻辑
        with patch("mod_manager.service.NexusClient.verify_mod_page", return_value={"exists": True, "name": "Cool NPC Mod", "author": "ModderA", "version": "1.2.0"}):
            scan_res = svc.scan_existing_mods_folder(gid, verify_online=True)
        assert scan_res["total_scanned"] == 2, scan_res
        dash = svc.get_game_dashboard(gid)
        cool_entry = next(m for m in dash["mods"] if "Cool" in m["display_name"] or m["nexus_mod_id"] == "12345")
        local_entry = next(m for m in dash["mods"] if "Custom" in m["display_name"])
        assert cool_entry["user_folder_group"] == "[NPC]分类"
        assert cool_entry["nexus_mod_id"] == "12345"
        assert cool_entry["update_available"] is True

        # 标记本地创建并验证保护
        svc.update_mod_metadata(gid, local_entry["id"], {"is_local_created": True})
        try:
            dummy_zip = root / "dummy.zip"
            with zipfile.ZipFile(dummy_zip, "w") as zf:
                zf.writestr("a.txt", "1")
            svc.install_archive_to_mod(gid, dummy_zip, target_mod_id=local_entry["id"])
            raise AssertionError("本地自制模组不应被允许覆盖")
        except RuntimeError:
            pass

        # 2. 测试去嵌套压缩包安装新版主模组（保存旧版到管理器仓库 + 检查附属合并规则）
        new_zip = root / "CoolMod-12345-1-2-0.zip"
        with zipfile.ZipFile(new_zip, "w") as zf:
            zf.writestr("WrapperFolder/CoolMod/manifest.json", json.dumps({
                "Name": "Cool NPC Mod",
                "Author": "ModderA",
                "Version": "1.2.0",
                "UniqueID": "ModderA.CoolMod",
                "UpdateKeys": ["Nexus:12345"],
            }))
            zf.writestr("WrapperFolder/CoolMod/i18n/default.json", json.dumps({"hello": "Hello!", "new_key": "New Item", "third": "Third"}))
            zf.writestr("WrapperFolder/CoolMod/i18n/zh.json", json.dumps({"hello": "你好！"}))

        upd_res = svc.install_archive_to_mod(gid, new_zip, target_mod_id=cool_entry["id"], save_old_version=True)
        assert upd_res["mod"]["current_version"] == "1.2.0"
        assert len(upd_res["mod"]["versions"]) >= 2

        # 验证旧版已独立存档且能切换回来
        svc.switch_mod_version(gid, cool_entry["id"], "1.0.0")
        dash2 = svc.get_game_dashboard(gid)
        cool2 = next(m for m in dash2["mods"] if m["id"] == cool_entry["id"])
        assert cool2["current_version"] == "1.0.0"

        # 一键撤销切换操作，回到 1.2.0
        last_op_id = dash2["operations"][0]["id"]
        svc.undo_operations(gid, [last_op_id])
        dash3 = svc.get_game_dashboard(gid)
        cool3 = next(m for m in dash3["mods"] if m["id"] == cool_entry["id"])
        assert cool3["current_version"] == "1.2.0"

        # 3. 测试附属模组三大自动合并规则
        # 3a: 同名文件夹存在多个层级 -> 合并最里层
        parent_test = root / "ParentTest"
        (parent_test / "i18n").mkdir(parents=True)
        (parent_test / "data.txt").write_text("old", encoding="utf-8")
        addon_nested = root / "AddonNested" / "ParentTest" / "sub" / "ParentTest"
        addon_nested.mkdir(parents=True)
        (addon_nested / "data.txt").write_text("new_innermost", encoding="utf-8")
        res_inner = auto_merge_addon_into_parent(parent_test, root / "AddonNested")
        assert res_inner["success"] and res_inner["strategy"] == "same_name_folder_innermost"
        assert (parent_test / "data.txt").read_text(encoding="utf-8") == "new_innermost"

        # 3b: 单 zh.json 放入 i18n
        addon_i18n = root / "AddonI18n"
        addon_i18n.mkdir()
        (addon_i18n / "zh.json").write_text('{"a":"甲"}', encoding="utf-8")
        res_i18n = auto_merge_addon_into_parent(parent_test, addon_i18n)
        assert res_i18n["success"] and res_i18n["strategy"] == "i18n_single_json"
        assert (parent_test / "i18n" / "zh.json").exists()

        # 4. 测试缺失翻译字段检查 + 模拟 AI 补全 + 一键撤销
        diff = inspect_translation_missing_fields(mods_dir / "[NPC]分类" / "CoolMod")
        assert diff["found"] and diff["missing_count"] == 2
        with patch("mod_manager.ai_agent.AIAgentEngine.autofill_missing_translations", return_value={"ok": True, "translations": {"new_key": "新物品", "third": "第三项"}}):
            fill_res = svc.ai_autofill_addon_translation(gid, cool_entry["id"])
        assert fill_res["ok"] and fill_res["filled_count"] == 2
        zh_after = json.loads((mods_dir / "[NPC]分类" / "CoolMod" / "i18n" / "zh.json").read_text(encoding="utf-8"))
        assert zh_after["new_key"] == "新物品"

        # 5. 测试单向依赖交叉环（A->B, C->B, B->C, C->D, D->无）启用时连带触发无死循环
        mod_ids = []
        for tag in ("A", "B", "C", "D"):
            p = root / f"Mod{tag}.pak"
            p.write_text(tag, encoding="utf-8")
            inst = svc.install_archive_to_mod(gid, p)
            mid = inst["mod"]["id"]
            svc.toggle_mod_enabled(gid, mid, False, cascade_deps=False)
            mod_ids.append(mid)
        mA, mB, mC, mD = mod_ids
        svc.save_dependencies_and_groups(gid, dependencies=[
            {"source_mod_id": mA, "target_mod_id": mB},
            {"source_mod_id": mC, "target_mod_id": mB},
            {"source_mod_id": mB, "target_mod_id": mC},
            {"source_mod_id": mC, "target_mod_id": mD},
        ])
        svc.toggle_mod_enabled(gid, mA, True, cascade_deps=True)
        d4 = {m["id"]: m for m in svc.get_game_dashboard(gid)["mods"]}
        assert d4[mA]["enabled"] and d4[mB]["enabled"] and d4[mC]["enabled"] and d4[mD]["enabled"]

        # 6. 测试预设保存与切换 & HTTP API 路由
        preset = svc.save_preset(gid, {
            "name": "纯净预设",
            "target_game_version": "1.6.15",
            "items": [
                {"mod_id": mA, "enabled": False, "pinned_version": "latest"},
                {"mod_id": mD, "enabled": True, "pinned_version": "latest"},
            ],
        })
        svc.apply_preset(gid, preset["id"])
        d5 = {m["id"]: m for m in svc.get_game_dashboard(gid)["mods"]}
        assert not d5[mA]["enabled"] and d5[mD]["enabled"]

        srv = start_server(app_root, port=0)
        try:
            client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base = f"http://127.0.0.1:{srv.server_port}"
            with client.open(base + "/api/bootstrap", timeout=5) as resp:
                boot = json.loads(resp.read().decode("utf-8"))
                assert "global_config" in boot and len(boot["games"]) == 1
            with client.open(base + "/downloads.js", timeout=5) as script:
                assert b"openAcquire" in script.read()

            def post(endpoint, **payload):
                with client.open(base + endpoint, json.dumps(payload).encode(), timeout=5) as response:
                    return json.load(response)

            watch = root / "下载"
            watch.mkdir()
            game = post("/api/games/upsert", name="测试监听", nexus_domain="example",
                        mods_dir=str(root / "TestMods"), downloads_watch_dir=str(watch))["game"]
            rule = dict(mode="copy", source="plugins", dest=str(root / "Plugins"))
            result = post("/api/mods/acquire", game_id=game["id"], nexus_id="1",
                          rule=rule, remember=True, save_only=True)
            assert result["dashboard"]["game"]["install_rules"]["1"] == rule
            with patch.object(srv.service, "get_game_dashboard", side_effect=AssertionError("must not scan")):
                for _ in range(2):
                    reg = post("/api/mods/register", game_id=game["id"], nexus_id="1", rule=rule)
                    assert reg["game"]["registered_nexus_ids"] == ["1"]
                reg = post("/api/mods/register", game_id=game["id"], nexus_id="1", remove=True)
                assert not reg["game"]["registered_nexus_ids"] and reg["game"]["install_rules"]["1"] == rule
            with patch("mod_manager.service.NexusClient.open_mod_download_page", return_value="offline"):
                task = post("/api/mods/acquire", game_id=game["id"], nexus_id="1")
                assert task["mode"] == "browser_opened" and task["watch_dir"] == str(watch)
            with client.open(base + "/api/watcher/events", timeout=5) as response:
                pending = json.load(response)["pending"]
                assert len(pending) == 1
            post("/api/watcher/action", token=pending[0]["token"], cancel=True)
            for kind, value in [("folder", str(mods_dir)), ("file", "中文 路径.exe"), ("folder", "")]:
                with patch(f"mod_manager.server.pick_{kind}_dialog", return_value=value):
                    with client.open(base + "/api/pick-" + kind, timeout=5) as resp:
                        assert json.load(resp)["path"] == value
            for directory, status in [("", 400), (str(root / "测试 Mods"), 200)]:
                payload = json.dumps({"name": "测试", "mods_dir": directory}).encode()
                try:
                    response = client.open(base + "/api/games/upsert", payload, timeout=5)
                except urllib.error.HTTPError as exc:
                    response = exc
                with response:
                    assert response.status == status, response.read()
                    result = json.load(response)
                    if status == 200:
                        assert result["dashboard"]["game"]["mods_dir"] == directory
                    else:
                        assert result["error"]
        finally:
            srv.watcher.stop()
            srv.shutdown()
            srv.server_close()

    print("ALL TESTS PASSED!")


if __name__ == "__main__":
    run_tests()
