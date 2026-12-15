"""Only inspect new files for explicitly requested browser downloads."""
import json
import re
import threading
import time
import uuid
import zipfile
from pathlib import Path

from .nexus_client import NEXUS_FILENAME_ID_RE, strip_json_comments


def signature(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


def files(folder):
    return {p: signature(p) for p in folder.iterdir() if p.suffix.lower() in {".zip", ".7z", ".rar"}
            and p.is_file() and not p.is_symlink()}


def verified(path, info, unique_id):
    name = re.sub(r" \(\d+\)$", "", path.stem) + path.suffix
    exact = (name.casefold() == (info.get("file_name") or "").casefold()
             and str(info.get("size_in_bytes")) == str(path.stat().st_size))
    if path.suffix.lower() != ".zip":
        with path.open("rb") as stream:
            return exact and stream.read(6).startswith((b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07"))
    with zipfile.ZipFile(path) as z:
        entries = [f for f in z.infolist() if not f.is_dir()]
        if not entries:
            return False
        manifests = [f for f in entries if Path(f.filename).name.lower() == "manifest.json"]
        if unique_id:
            if len(manifests) != 1 or manifests[0].file_size > 1024 * 1024:
                return False
            raw = z.read(manifests[0]).decode("utf-8-sig")
            return json.loads(strip_json_comments(raw)).get("UniqueID") == unique_id
        return exact


class DownloadWatcher:
    def __init__(self, service):
        self.service = service
        service.watcher = self
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self.jobs = {}
        self.recent_events = []
        self.revision = 0

    def event(self, message):
        with self._lock:
            self.recent_events = (self.recent_events + [{"message": message}])[-30:]

    def register_pending(self, task, directory, info, game_name):
        folder = Path(directory).resolve()
        if not directory or not folder.is_dir():
            raise ValueError(f"监听目录不存在，请检查游戏设置或全局设置：{directory}")
        token = uuid.uuid4().hex
        with self._lock:
            for job in self.jobs.values():
                if job["folder"] == folder and job["task"]["nexus_id"] == task["nexus_id"]:
                    raise ValueError("同一目录已有相同尾号的任务，请先完成、取消或更换监听目录。")
            self.jobs[token] = dict(folder=folder, task=task, info=info, label=f'{game_name} · #{task["nexus_id"]}',
                                    seen=files(folder), stable={}, created=time.monotonic(), candidate=None,
                                    busy=False, error="")
        return token

    def status(self):
        with self._lock:
            return dict(events=self.recent_events, revision=self.revision, pending=[
                dict(token=k, label=j["label"], folder=str(j["folder"]), file=str(j["candidate"] or ""),
                     busy=j["busy"], error=j["error"]) for k, j in self.jobs.items()])

    def cancel(self, token):
        with self._lock:
            if token in self.jobs and not self.jobs[token]["busy"]:
                del self.jobs[token]

    def complete(self, token, selected="", expected=""):
        with self._lock:
            job = self.jobs.get(token)
            if not job or job["busy"]:
                raise ValueError("任务已结束或正在处理")
            path = Path(selected) if selected else job["candidate"]
            if not path or not path.is_file() or path.suffix.lower() not in {".zip", ".rar", ".7z", ".dll", ".pak", ".package"}:
                raise ValueError("请选择有效的模组文件")
            if not selected and (expected != str(path) or signature(path) != job["seen"][path]):
                job["candidate"] = None
                raise ValueError("文件已变化，请重新确认")
            job["busy"] = True
        try:
            result = self.service.finish_download(path, **job["task"])
        except Exception as exc:
            with self._lock:
                job.update(busy=False, candidate=None, error=f"安装失败：{exc}")
            raise
        with self._lock:
            self.jobs.pop(token, None)
            self.revision += 1
            self.event(f'{job["label"]} · {path.name} · {result.get("message", "已安装")}')
        return result

    def poll(self):
        with self._lock:
            jobs = list(self.jobs.items())
        cache = {}
        for token, job in jobs:
            try:
                folder = job["folder"]
                with self._lock:
                    if job["busy"] or token not in self.jobs:
                        continue
                    if time.monotonic() - job["created"] > 1800:
                        self.cancel(token)
                        self.event(job["label"] + " 等待超过 30 分钟，请重新发起")
                        continue
                    if job["candidate"]:
                        continue
                if folder not in cache:
                    cache[folder] = files(folder)
                task = job["task"]
                for path, sig in cache[folder].items():
                    if job["seen"].get(path) == sig or not sig[0]:
                        continue
                    match = NEXUS_FILENAME_ID_RE.match(path.name)
                    expected_name = job["info"].get("file_name")
                    if not ((match and match[1] == task["nexus_id"]) or (expected_name and path.name == expected_name)):
                        continue
                    if job["stable"].get(path) != sig:
                        job["stable"][path] = sig
                        continue
                    if any(Path(str(path) + ext).exists() for ext in (".crdownload", ".part", ".tmp")):
                        continue
                    mods = self.service.store.load_game_bundle(task["game_id"])["mods"]
                    uid = next(((m.manifest_raw or {}).get("UniqueID") for m in mods if m.id == task["target_mod_id"]), "")
                    trusted = verified(path, job["info"], uid)
                    with self._lock:
                        if token not in self.jobs or job["busy"]:
                            break
                        job["seen"][path] = sig
                        job.update(candidate=path, error="")
                    if trusted and not task["rule"]:
                        self.complete(token, expected=str(path))
                    break
            except Exception as exc:
                job["error"] = f"处理失败：{exc}"

    def start(self):
        def loop():
            while not self._stop.wait(1.5):
                self.poll()
        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()

    def stop(self):
        self._stop.set()
