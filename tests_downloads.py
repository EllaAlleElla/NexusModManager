"""Offline regression tests for browser downloads and external deployments."""
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from mod_manager.service import ModManagerService
from mod_manager.watcher import DownloadWatcher
from mod_manager.special import deploy


def archive(path, uid="Example.Sample", version="1"):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Sample/manifest.json", json.dumps(dict(UniqueID=uid, Name="Sample", Version=version)))
        z.writestr("Sample/File.txt", version)
    return path


class Downloads(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.service = ModManagerService(self.root)
        self.w = DownloadWatcher(self.service)
        self.a = self.root / "下载 A"
        self.b = self.root / "下载 B"
        self.a.mkdir()
        self.b.mkdir()
        self.service.update_global_config({"downloads_watch_dir": str(self.b)})
        for name, folder in [("a", str(self.a)), ("b", "")]:
            self.service.upsert_game(dict(id=name, name=name, mods_dir=str(self.root / name / "Mods"),
                                          downloads_watch_dir=folder, nexus_domain=name))
        for method, result in [("verify_mod_page", {}), ("open_mod_download_page", "mock")]:
            context = patch("mod_manager.service.NexusClient." + method, return_value=result)
            context.start()
            self.addCleanup(context.stop)

    def poll(self):
        self.w.poll()
        self.w.poll()
        return self.w.status()["pending"]

    def request(self, game="a", mid=""):
        self.service.trigger_mod_download_or_update(game, mid, nexus_id="1")

    def test_browser(self):
        path = archive(self.a / "Loader-1-1-0-1712345678 (1).zip")
        self.request()
        self.request("b")
        archive(self.a / "school.zip")
        archive(self.a / "Something-2-1-1712345678.zip")
        self.assertFalse(any(j["file"] for j in self.poll()))
        archive(path, version="1.0")
        jobs = self.poll()
        self.assertEqual(Path(jobs[0]["file"]), path)
        self.assertFalse(jobs[1]["file"])
        self.assertFalse(self.service.get_game_dashboard("a")["mods"])
        result = self.w.complete(jobs[0]["token"], expected=jobs[0]["file"])
        self.assertEqual(result["mod"]["nexus_mod_id"], "1")
        self.assertTrue(path.exists())
        self.request("a", result["mod"]["id"])
        archive(self.a / "Loader-1-2-1712345680.zip", version="2.0")
        jobs = self.poll()
        self.assertEqual(len(jobs), 1, jobs)
        self.assertEqual(self.service.get_game_dashboard("a")["mods"][0]["current_version"], "2.0")
        archive(self.a / "Loader-1-3-1712345681.zip", version="3.0")
        self.poll()
        self.assertEqual(self.service.get_game_dashboard("a")["mods"][0]["current_version"], "2.0")

    def test_verified_and_collision(self):
        self.service.store.global_config.nexus_api_key = "offline"
        path = archive(self.root / "N-1-1-1712345678.zip")
        info = dict(file_id=3, file_name=path.name, size_in_bytes=path.stat().st_size, category_name="MAIN")
        with patch("mod_manager.service.NexusClient.get_mod_files", return_value={"files":[info]}), \
                patch("mod_manager.service.NexusClient.get_download_links", return_value={}):
            self.request()
            with self.assertRaises(ValueError):
                self.request()
            path.rename(self.a / path.name)
            self.assertFalse(self.poll())
            self.assertEqual(self.w.revision, 1)

    def test_steam_shortcut(self):
        game = self.service.store.load_game_bundle("a")["game"]
        game.steam_app_id = "4019220"
        game.launch_mode = "auto"
        exe = self.root / "Dressmaker.exe"
        exe.touch()
        game.executable_path = str(exe)
        self.service.store.create_or_update_game(game)
        with patch("mod_manager.service.subprocess.Popen") as run, patch("os.startfile", create=True) as steam:
            self.service.launch_game("a", via_steam=True)
            self.assertEqual(self.service.store.load_game_bundle("a")["game"].launch_mode, "auto")
            self.service.steam_session_id = "a"
            with self.assertRaises(ValueError):
                self.service.launch_game("a", via_steam=True)
            steam.assert_called_once_with("steam://rungameid/4019220")
            run.assert_not_called()

    def test_launch_routes(self):
        game = self.service.store.load_game_bundle("a")["game"]
        game.steam_app_id = "4019220"
        program = self.root / "测试 Game.exe"
        program.touch()
        loader = self.root / "Loader.exe"
        loader.touch()
        game.executable_path = str(program)
        game.custom_executable = str(loader)
        game.custom_args = '--profile "My Mods"'
        with patch("mod_manager.service.subprocess.Popen") as run, patch("os.startfile", create=True) as steam:
            for mode in ("auto", "exe", "custom", "steam"):
                game.launch_mode = mode
                self.service.store.create_or_update_game(game)
                self.service.launch_game("a")
                if mode == "steam":
                    steam.assert_called_once_with("steam://rungameid/4019220")
                    self.assertTrue(self.service.consume_steam_request("a"))
                    self.assertFalse(self.service.consume_steam_request("a"))
                else:
                    target = loader if mode == "custom" else program
                    self.assertEqual(Path(run.call_args.kwargs["executable"]), target)
                    if mode == "custom":
                        self.assertIn(game.custom_args, run.call_args.args[0])
            self.service.steam_session_id = "a"
            self.service.steam_command = [str(program), "--test", "arg with spaces"]
            self.service.launch_game("a")
            self.assertEqual(run.call_args.args[0], self.service.steam_command)
            self.assertEqual(steam.call_count, 1)
            game.launch_mode = "exe"
            game.executable_path = ""
            self.service.store.create_or_update_game(game)
            with self.assertRaises(ValueError):
                self.service.launch_game("a")
            self.assertEqual(steam.call_count, 1)

    def test_window_profile(self):
        from main import open_desktop_window_or_browser
        with patch("main.Path.is_file", return_value=True), patch("main.subprocess.Popen") as launch:
            open_desktop_window_or_browser("http://127.0.0.1:18945/")
            args = launch.call_args.args[0]
            self.assertIn("--disable-extensions", args)
            self.assertIn("--disable-features=Translate,msEdgeTranslate", args)
            self.assertTrue(any(a.startswith("--user-data-dir=") and "UnifiedSteamModManager" in a for a in args))

    def test_wrapper(self):
        package = self.root / "loader.zip"
        dest = self.root / "测试游戏"
        dest.mkdir()
        (dest / "settings.ini").write_text("old")
        rule = dict(mode="copy", dest=str(dest), layout="strip_one")
        for version in ("v1", "v2"):
            with zipfile.ZipFile(package, "w") as z:
                z.writestr(version + "/settings.ini", version)
                z.writestr(version + "/Loader.dll", "sample")
                z.writestr(version + "/BepInEx/plugins/file.txt", "nested")
            op = deploy(self.service.store, "a", package, rule)
            self.assertFalse((dest / version).exists())
            self.assertEqual((dest / "settings.ini").read_text(), version)
            self.assertTrue((dest / "Loader.dll").is_file())
            self.assertTrue((dest / "BepInEx/plugins/file.txt").is_file())
            self.service.undo_operations("a", [op["operation_id"]])
            self.assertEqual((dest / "settings.ini").read_text(), "old")
            self.assertFalse((dest / "Loader.dll").exists())
        with zipfile.ZipFile(package, "a") as z:
            z.writestr("extra.txt", "extra")
        with self.assertRaises(ValueError):
            deploy(self.service.store, "a", package, rule)
        self.assertFalse((dest / "extra.txt").exists())
        deploy(self.service.store, "a", package, dict(mode="copy", dest=str(dest)))
        self.assertTrue((dest / "v2/Loader.dll").exists())

    def test_local_sources(self):
        folder = self.root / "BrownieHelper"
        (folder / "sub").mkdir(parents=True)
        a, b = folder / "A.dll", folder / "sub/B.ini"
        a.write_text("A")
        b.write_text("B")
        dest = self.root / "game/plugins"
        rule = dict(mode="copy", dest=str(dest))
        store = self.service.store
        deploy(store, "a", folder, rule)
        self.assertEqual((dest / "BrownieHelper/sub/B.ini").read_text(), "B")
        with self.assertRaises(ValueError):
            deploy(store, "a", dest / "BrownieHelper", rule)
        strip = dict(rule, layout="strip_one")
        op = deploy(store, "a", folder, strip)
        self.assertTrue((dest / "sub/B.ini").exists())
        self.service.undo_operations("a", [op["operation_id"]])
        op = deploy(store, "a", [str(a), str(b)], strip)
        self.assertEqual((dest / "B.ini").read_text(), "B")
        self.assertEqual((dest / "A.dll").read_text(), "A")
        self.service.undo_operations("a", [op["operation_id"]])
        self.assertFalse((dest / "A.dll").exists())
        self.assertTrue(a.exists())
        with self.assertRaises(ValueError):
            deploy(store, "a", [a,a], rule)

    def test_external(self):
        package = self.root / "plugin.zip"
        with zipfile.ZipFile(package, "w") as z:
            z.writestr("Wrapper/BepInEx/plugins/Sample.dll", "new")
            z.writestr("Wrapper/docs.txt", "skip")
        dest = self.root / "game/BepInEx/plugins"
        dest.mkdir(parents=True)
        dll = dest / "Sample.dll"
        dll.write_text("old")
        rule = dict(mode="copy", dest=str(dest), source="Wrapper/BepInEx/plugins")
        op = deploy(self.service.store, "a", package, rule)
        self.assertEqual(dll.read_text(), "new")
        self.assertFalse((dest / "docs.txt").exists())
        self.service.undo_operations("a", [op["operation_id"]])
        self.assertEqual(dll.read_text(), "old")
        with self.assertRaises(ValueError):
            deploy(self.service.store, "a", package, dict(rule, source="../"))
        with patch("os.startfile", create=True) as launch:
            deploy(self.service.store, "a", package, dict(mode="installer"))
            self.assertTrue(Path(launch.call_args.args[0]).is_dir())


if __name__ == "__main__":
    unittest.main()

