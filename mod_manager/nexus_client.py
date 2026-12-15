"""
Nexus Mods API 与页面验证客户端
支持：
1. manifest.json / ReadMe / 本地文件名 自动提取 Nexus 尾号与链接
2. 通过 Nexus API 或网页存在性检查验证页面是否真实存在
3. 启动检查更新（返回最新版本号、文件列表、更新说明）
4. 支持高级会员 API 直链下载 + 普通账号自动打开浏览器对应页面并等待本地下载目录归档
"""
from __future__ import annotations

import json
import re
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import httpx2


NEXUS_URL_RE = re.compile(
    r"https?://(?:www\.)?nexusmods\.com/([a-zA-Z0-9_-]+)/mods/(\d+)",
    re.IGNORECASE,
)
NEXUS_FILENAME_ID_RE = re.compile(
    r"^.+?-(\d{1,9})-[\w.+-]+-\d{8,12}(?: \(\d+\))?\.(?:zip|7z|rar)$", re.IGNORECASE
)
NEXUS_ANY_ID_IN_TEXT_RE = re.compile(r"(?:nexusmods\.com/[^/\s]+/mods/|Nexus\s*[:#：]?\s*|ModID\s*[:=]\s*)(\d{1,9})", re.IGNORECASE)
MANIFEST_NEXUS_RE = re.compile(r"^Nexus:(\d+)$", re.IGNORECASE)


def strip_json_comments(text: str) -> str:
    """支持星露谷等模组 manifest.json 中常见的 // 和 /* */ 注释与尾随逗号"""
    out = []
    i = 0
    n = len(text)
    in_str = False
    escape = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in "\r\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    cleaned = "".join(out)
    # 去除对象/数组末尾多余逗号
    cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)
    return cleaned


def parse_manifest_json(path: Path) -> Dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
        return json.loads(strip_json_comments(raw))
    except Exception:
        return {}


def extract_nexus_info_from_mod_path(mod_path: Path, default_domain: str = "") -> Dict[str, Any]:
    """
    递归在模组路径内寻找 manifest.json / info.json / meta.lsx / ReadMe 文件，
    抽取 Nexus 模组尾号、链接、名称、作者、版本号、以及声明的依赖项。
    """
    info: Dict[str, Any] = {
        "nexus_mod_id": "",
        "nexus_domain": default_domain,
        "nexus_url": "",
        "tracking_source": "",
        "manifest_name": "",
        "author": "",
        "version": "",
        "manifest_raw": {},
        "readme_excerpt": "",
        "declared_dependencies": [],
        "candidate_names": {},
    }

    if not mod_path.exists():
        return info

    # 0. 检查文件名本身是否符合 Nexus 下载归档命名规范 (Name-1234-1-0-0-1700000000.zip)
    m_file = NEXUS_FILENAME_ID_RE.match(mod_path.name)
    if m_file:
        info["nexus_mod_id"] = m_file.group(1)
        info["tracking_source"] = "filename"

    # 1. 查找 manifest.json / info.json（星露谷、BG3、通用模组常见）
    files_to_scan: List[Path] = []
    if mod_path.is_file():
        files_to_scan = [mod_path]
    else:
        for root, dirs, files in os.walk(mod_path):
            # 限制扫描深度避免大文件夹过慢
            rel_depth = len(Path(root).relative_to(mod_path).parts)
            if rel_depth > 4:
                dirs[:] = []
                continue
            for fn in files:
                low = fn.lower()
                if low in {"manifest.json", "info.json", "mod.json", "meta.lsx"} or "readme" in low or low.endswith(".txt") or low.endswith(".md"):
                    files_to_scan.append(Path(root) / fn)

    # 先扫 manifest.json / info.json
    for fp in files_to_scan:
        low = fp.name.lower()
        if low in {"manifest.json", "info.json", "mod.json"}:
            data = parse_manifest_json(fp)
            if not data:
                continue
            info["manifest_raw"] = data
            if not info["manifest_name"] and isinstance(data.get("Name") or data.get("name"), str):
                info["manifest_name"] = str(data.get("Name") or data.get("name")).strip()
                info["candidate_names"]["manifest_name"] = info["manifest_name"]
            if not info["author"] and isinstance(data.get("Author") or data.get("author"), str):
                info["author"] = str(data.get("Author") or data.get("author")).strip()
            if not info["version"] and (data.get("Version") or data.get("version")):
                info["version"] = str(data.get("Version") or data.get("version")).strip()

            # 星露谷 UpdateKeys: ["Nexus:1234"]
            update_keys = data.get("UpdateKeys") or data.get("updateKeys") or []
            if isinstance(update_keys, list):
                for key in update_keys:
                    if isinstance(key, str):
                        mk = MANIFEST_NEXUS_RE.match(key.strip())
                        if mk:
                            info["nexus_mod_id"] = mk.group(1)
                            info["tracking_source"] = "manifest.json"
                            break
                        mu = NEXUS_URL_RE.search(key)
                        if mu:
                            info["nexus_domain"] = mu.group(1).lower()
                            info["nexus_mod_id"] = mu.group(2)
                            info["nexus_url"] = mu.group(0)
                            info["tracking_source"] = "manifest.json"
                            break

            # 其它字段里带 Nexus URL 或 ID
            for field_key in ("NexusID", "nexusId", "ModID", "modId", "Url", "URL", "Homepage", "homepage", "Description", "description"):
                val = data.get(field_key)
                if isinstance(val, int) and "nexus" in field_key.lower():
                    info["nexus_mod_id"] = str(val)
                    info["tracking_source"] = "manifest.json"
                elif isinstance(val, str):
                    mu = NEXUS_URL_RE.search(val)
                    if mu:
                        info["nexus_domain"] = mu.group(1).lower()
                        info["nexus_mod_id"] = mu.group(2)
                        info["nexus_url"] = mu.group(0)
                        info["tracking_source"] = "manifest.json"
                    elif field_key.lower() in {"nexusid", "modid"} and val.strip().isdigit():
                        info["nexus_mod_id"] = val.strip()
                        info["tracking_source"] = "manifest.json"

            # 依赖项收集（SMAPI Dependencies / ContentPackFor）
            deps = data.get("Dependencies") or []
            if isinstance(deps, list):
                for d in deps:
                    if isinstance(d, dict) and d.get("UniqueID"):
                        info["declared_dependencies"].append({
                            "unique_id": d["UniqueID"],
                            "required": bool(d.get("IsRequired", True)),
                            "min_version": d.get("MinimumVersion", ""),
                        })
            cpf = data.get("ContentPackFor")
            if isinstance(cpf, dict) and cpf.get("UniqueID"):
                info["declared_dependencies"].append({
                    "unique_id": cpf["UniqueID"],
                    "required": True,
                    "min_version": cpf.get("MinimumVersion", ""),
                })

    # 再扫 ReadMe / txt / md / meta.lsx
    for fp in files_to_scan:
        low = fp.name.lower()
        if "readme" in low or low.endswith((".txt", ".md", ".lsx")):
            try:
                txt = fp.read_text(encoding="utf-8", errors="replace")[:32000]
            except Exception:
                continue
            if "readme" in low and not info["readme_excerpt"]:
                info["readme_excerpt"] = txt[:2000]
            if not info["nexus_mod_id"]:
                mu = NEXUS_URL_RE.search(txt)
                if mu:
                    info["nexus_domain"] = mu.group(1).lower()
                    info["nexus_mod_id"] = mu.group(2)
                    info["nexus_url"] = mu.group(0)
                    info["tracking_source"] = "readme"
                else:
                    ma = NEXUS_ANY_ID_IN_TEXT_RE.search(txt)
                    if ma:
                        info["nexus_mod_id"] = ma.group(1)
                        info["tracking_source"] = "readme"

    if info["nexus_mod_id"] and info["nexus_domain"] and not info["nexus_url"]:
        info["nexus_url"] = f"https://www.nexusmods.com/{info['nexus_domain']}/mods/{info['nexus_mod_id']}"

    return info


import os  # noqa: E402


def parse_nexus_url(url: str) -> Tuple[str, str]:
    m = NEXUS_URL_RE.search(url or "")
    if m:
        return m.group(1).lower(), m.group(2)
    return "", ""


def compare_versions(v1: str, v2: str) -> int:
    """比较版本号：v1 < v2 返回 -1，相等返回 0，v1 > v2 返回 1"""
    def norm(v: str) -> List[Tuple[int, str]]:
        parts = re.split(r"[.\-_+]", (v or "").lstrip("vV").strip())
        res = []
        for p in parts:
            if not p:
                continue
            if p.isdigit():
                res.append((0, f"{int(p):012d}"))
            else:
                res.append((1, p.lower()))
        return res

    a, b = norm(v1), norm(v2)
    if a < b:
        return -1
    if a > b:
        return 1
    return 0


class NexusClient:
    API_BASE = "https://api.nexusmods.com/v1"

    def __init__(self, api_key: str = ""):
        self.api_key = api_key.strip()

    def _headers(self) -> Dict[str, str]:
        h = {
            "User-Agent": "UnifiedSteamModManager/1.0",
            "Accept": "application/json",
        }
        if self.api_key:
            h["apikey"] = self.api_key
        return h

    def validate_user(self) -> Dict[str, Any]:
        if not self.api_key:
            return {"ok": False, "error": "未配置 Nexus Personal API Key"}
        try:
            with httpx2.Client(timeout=15.0, follow_redirects=True) as client:
                r = client.get(f"{self.API_BASE}/users/validate.json", headers=self._headers())
                if r.status_code == 200:
                    data = r.json()
                    return {
                        "ok": True,
                        "name": data.get("name"),
                        "is_premium": bool(data.get("is_premium")),
                        "is_supporter": bool(data.get("is_supporter")),
                        "raw": data,
                    }
                return {"ok": False, "status": r.status_code, "error": r.text[:300]}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def verify_mod_page(self, domain: str, mod_id: str) -> Dict[str, Any]:
        """验证模组页面是否存在，并抓取名称、作者、最新版本"""
        domain = (domain or "").strip().lower()
        mod_id = (mod_id or "").strip()
        if not domain or not mod_id.isdigit():
            return {"exists": False, "error": "缺少有效的游戏域名或模组尾号"}

        # 优先使用官方 API（如有 API Key）
        if self.api_key:
            try:
                with httpx2.Client(timeout=15.0, follow_redirects=True) as client:
                    r = client.get(
                        f"{self.API_BASE}/games/{domain}/mods/{mod_id}.json",
                        headers=self._headers(),
                    )
                    if r.status_code == 200:
                        data = r.json()
                        return {
                            "exists": True,
                            "via": "api",
                            "name": data.get("name", ""),
                            "author": data.get("author", ""),
                            "version": str(data.get("version", "")),
                            "summary": data.get("summary", ""),
                            "updated_timestamp": data.get("updated_timestamp"),
                            "url": f"https://www.nexusmods.com/{domain}/mods/{mod_id}",
                            "raw": data,
                        }
                    if r.status_code == 404:
                        return {"exists": False, "via": "api", "error": "Nexus API 返回 404：页面不存在或已隐藏"}
            except Exception as e:
                api_err = str(e)
        else:
            api_err = ""

        # 回退到网页直接检查是否存在此页面
        page_url = f"https://www.nexusmods.com/{domain}/mods/{mod_id}"
        try:
            with httpx2.Client(timeout=15.0, follow_redirects=True) as client:
                r = client.get(
                    page_url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                )
                exists = r.status_code == 200 and "Not found" not in r.text[:4000]
                title_m = re.search(r"<title>(.*?)</title>", r.text, re.IGNORECASE | re.DOTALL)
                title = title_m.group(1).strip() if title_m else ""
                mod_name = re.sub(r"\s+at\s+.*$", "", title).strip()
                return {
                    "exists": exists,
                    "via": "web",
                    "status_code": r.status_code,
                    "name": mod_name if exists else "",
                    "url": page_url,
                    "error": "" if exists else f"网页检查状态码 {r.status_code}" + (f" ({api_err})" if api_err else ""),
                }
        except Exception as e:
            return {"exists": False, "via": "web", "url": page_url, "error": str(e)}

    def get_mod_files(self, domain: str, mod_id: str) -> Dict[str, Any]:
        if not self.api_key:
            return {"ok": False, "error": "查询文件列表需要 Nexus Personal API Key"}
        try:
            with httpx2.Client(timeout=20.0, follow_redirects=True) as client:
                r = client.get(
                    f"{self.API_BASE}/games/{domain}/mods/{mod_id}/files.json",
                    headers=self._headers(),
                )
                if r.status_code == 200:
                    data = r.json()
                    files = data.get("files", [])
                    # 按上传时间降序排列，主文件优先
                    files_sorted = sorted(
                        files,
                        key=lambda f: (1 if f.get("category_name") == "MAIN" else 0, f.get("uploaded_timestamp", 0)),
                        reverse=True,
                    )
                    return {"ok": True, "files": files_sorted}
                return {"ok": False, "status": r.status_code, "error": r.text[:300]}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_download_links(self, domain: str, mod_id: str, file_id: str) -> Dict[str, Any]:
        """尝试获取 API 直链（仅高级会员可用）；非会员则返回 403 并提示打开网页"""
        if not self.api_key:
            return {"ok": False, "needs_browser": True, "error": "未填写 Nexus API Key"}
        try:
            with httpx2.Client(timeout=20.0, follow_redirects=True) as client:
                r = client.get(
                    f"{self.API_BASE}/games/{domain}/mods/{mod_id}/files/{file_id}/download_link.json",
                    headers=self._headers(),
                )
                if r.status_code == 200:
                    links = r.json()
                    return {"ok": True, "links": links}
                if r.status_code == 403:
                    return {
                        "ok": False,
                        "needs_browser": True,
                        "error": "当前 Nexus 账号为普通会员，API 直链受限，将自动打开网页供你点击下载并由管理器监听归档。",
                    }
                return {"ok": False, "needs_browser": True, "status": r.status_code, "error": r.text[:300]}
        except Exception as e:
            return {"ok": False, "needs_browser": True, "error": str(e)}

    def download_file_to(self, url: str, dest_dir: Path, filename_hint: str = "") -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        with httpx2.Client(timeout=120.0, follow_redirects=True) as client:
            with client.stream("GET", url, headers={"User-Agent": "UnifiedSteamModManager/1.0"}) as r:
                r.raise_for_status()
                cd = r.headers.get("content-disposition", "")
                fname = filename_hint
                m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, re.IGNORECASE)
                if m:
                    fname = m.group(1).strip()
                if not fname:
                    fname = Path(url.split("?")[0]).name or "mod_download.zip"
                safe_name = os.path.basename(fname)
                out_path = dest_dir / safe_name
                with open(out_path, "wb") as f:
                    for chunk in r.iter_bytes(chunk_size=65536):
                        f.write(chunk)
                return out_path

    @staticmethod
    def open_mod_download_page(domain: str, mod_id: str, file_id: str = "") -> str:
        url = f"https://www.nexusmods.com/{domain}/mods/{mod_id}?tab=files"
        if file_id:
            url += f"&file_id={file_id}"
        webbrowser.open(url)
        return url
