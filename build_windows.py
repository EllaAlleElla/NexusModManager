"""Build from a clean Windows x64 CPython installation on GitHub Actions."""
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

src = Path(__file__).resolve().parent
base = Path(sys.base_prefix)
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "NexusModManager"
    runtime = root / "runtime"
    runtime.mkdir(parents=True)
    for pattern in ("python.exe", "pythonw.exe", "*.dll", "LICENSE.txt"):
        for file in base.glob(pattern):
            shutil.copy2(file, runtime)
    for name in ("Lib", "DLLs", "tcl"):
        shutil.copytree(base / name, runtime / name,
                        ignore=shutil.ignore_patterns("site-packages", "__pycache__", "*.pyc", "test", "tests", "idlelib"))
    python = runtime / "python.exe"
    subprocess.run([sys.executable, "-m", "pip", "install", "--no-compile", "--only-binary=:all:",
                    "--target", str(runtime / "Lib/site-packages"), "-r", str(src / "requirements.txt")], check=True)
    for name in ("LICENSE", "requirements.txt", "main.py", "launch_game.py"):
        shutil.copy2(src / name, root)
    for folder, extensions in (("mod_manager", {".py"}), ("web", {".js", ".html", ".css"})):
        (root / folder).mkdir()
        for file in (src / folder).iterdir():
            if file.suffix in extensions:
                shutil.copy2(file, root / folder)
    (root / "启动Mod管理器.bat").write_text(
        '@echo off\ncd /d "%~dp0"\n"runtime\\python.exe" -X utf8 -E -s main.py\nif errorlevel 1 pause\n', encoding="ascii")
    for entry in ("main.py", "launch_game.py"):
        subprocess.run([str(python), "-X", "utf8", "-E", "-s", entry, "--help"], cwd=root, check=True)
    subprocess.run([str(python), "-X", "utf8", "-E", "-s", "-c",
                    "import tkinter, anthropic, httpx2; tkinter.Tcl(); from mod_manager import picker"],
                   cwd=root, check=True)
    archive = Path(shutil.make_archive(str(src / "NexusModManager-Windows-x64"), "zip", tmp, root.name))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(".zip.sha256").write_text(f"{digest}  {archive.name}\n", encoding="ascii")

