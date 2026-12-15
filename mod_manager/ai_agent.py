"""
多预设 AI Agent 工作流引擎
1. 支持 Anthropic 官方 Python SDK (`anthropic`) —— 使用默认模型 `claude-opus-5-5`、自适应思考与 `@beta_tool` / Tool Runner（带人类审批与多步工具调用）
2. 支持多厂商自定义 OpenAI 兼容 API 预设（自定义 Base URL / API Key / Model）的统一 Function Calling Agent 循环
3. 为 AI 提供本地只读检视工具（检查游戏状态、模组清单、ReadMe/manifest、i18n 缺失词条、依赖图与冲突检测、网页抓取出处等），并支持直接呼叫 AI 自动补全缺失翻译字段
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
import anthropic
from anthropic import beta_tool
import httpx2

from .models import AIPreset, ModEntry
from .nexus_client import NexusClient, strip_json_comments
from .archive_ops import inspect_translation_missing_fields


class AIAgentEngine:
    def __init__(self, preset: AIPreset, store, game_id: str = ""):
        self.preset = preset
        self.store = store
        self.game_id = game_id

    def _build_context_summary(self) -> str:
        if not self.game_id:
            return "当前未选择具体游戏。"
        try:
            bundle = self.store.load_game_bundle(self.game_id)
        except Exception as e:
            return f"读取当前游戏数据失败: {e}"

        game = bundle["game"]
        mods: List[ModEntry] = bundle["mods"]
        deps = bundle["dependencies"]
        presets = bundle["presets"]

        mod_lines = []
        for m in mods[:120]:
            flags = []
            if not m.enabled:
                flags.append("已隔离/禁用")
            if m.is_local_created:
                flags.append("本地自制(勿自动改)")
            if m.update_available:
                flags.append(f"可更新->{m.latest_nexus_version}")
            if m.is_addon_of_mod_id:
                flags.append(f"附属主模组={m.is_addon_of_mod_id} 状态={m.addon_status}")
            flag_str = f" [{' | '.join(flags)}]" if flags else ""
            mod_lines.append(
                f"- id={m.id} | 名称={m.display_name} | 版本={m.current_version or '未知'} | NexusID={m.nexus_mod_id or '无'} | 路径={m.install_rel_path}{flag_str}"
            )

        dep_lines = [f"- {d.source_mod_id} 依赖 {d.target_mod_id} ({d.note})" for d in deps[:80]]
        preset_lines = [f"- {p.name} (游戏版本={p.target_game_version}, modAPI={p.mod_api_type} {p.mod_api_version}, 模组数={len(p.items)})" for p in presets]

        return (
            f"当前游戏: {game.name} (ID={game.id}, Nexus域名={game.nexus_domain}, 版本={game.detected_game_version or '未识别'})\n"
            f"Mod路径: {game.mods_dir}\n"
            f"Mod API: {game.mod_api_type} {game.mod_api_version}\n"
            f"已管理模组({len(mods)}个):\n" + ("\n".join(mod_lines) if mod_lines else "无") + "\n"
            f"依赖关系:\n" + ("\n".join(dep_lines) if dep_lines else "无") + "\n"
            f"已保存预设:\n" + ("\n".join(preset_lines) if preset_lines else "无")
        )

    def _build_local_tools_impl(self) -> Dict[str, Callable[..., str]]:
        """构造给 Agent 调用的本地工具函数集合（做路径边界限定，避免越权读敏感系统目录）"""
        store = self.store
        game_id = self.game_id

        def list_mods_detail() -> str:
            """列出当前游戏所有模组的完整信息（包含 ID、名称、版本、Nexus 尾号、安装路径、启用状态、附属关系及版本历史）。"""
            if not game_id:
                return "当前未选择游戏。"
            bundle = store.load_game_bundle(game_id)
            out = []
            for m in bundle["mods"]:
                out.append({
                    "id": m.id,
                    "name": m.display_name,
                    "author": m.author,
                    "version": m.current_version,
                    "latest_nexus_version": m.latest_nexus_version,
                    "nexus_mod_id": m.nexus_mod_id,
                    "nexus_url": m.nexus_url,
                    "install_rel_path": m.install_rel_path,
                    "enabled": m.enabled,
                    "is_local_created": m.is_local_created,
                    "is_addon_of_mod_id": m.is_addon_of_mod_id,
                    "addon_status": m.addon_status,
                    "versions": [v.version for v in m.versions],
                })
            return json.dumps(out, ensure_ascii=False, indent=2)

        def inspect_mod_files(mod_id: str) -> str:
            """查看指定模组目录内的文件列表、manifest.json 与 ReadMe 摘要。Args: mod_id: 模组 ID"""
            if not game_id:
                return "当前未选择游戏。"
            bundle = store.load_game_bundle(game_id)
            game = bundle["game"]
            mod = next((m for m in bundle["mods"] if m.id == mod_id), None)
            if not mod:
                return f"未找到模组 {mod_id}"

            base = Path(game.mods_dir) / mod.install_rel_path if mod.enabled else Path(mod.isolated_dir_path)
            if not base.exists():
                return f"模组路径不存在: {base}"

            files_list = []
            manifest_txt = ""
            readme_txt = ""
            if base.is_file():
                files_list.append(base.name)
            else:
                for p in sorted(base.rglob("*"))[:200]:
                    if p.is_file():
                        rel = str(p.relative_to(base))
                        files_list.append(rel)
                        low = p.name.lower()
                        if low in {"manifest.json", "info.json"} and not manifest_txt:
                            manifest_txt = p.read_text(encoding="utf-8", errors="replace")[:6000]
                        if "readme" in low and not readme_txt:
                            readme_txt = p.read_text(encoding="utf-8", errors="replace")[:6000]

            return json.dumps({
                "mod_name": mod.display_name,
                "resolved_path": str(base),
                "files": files_list,
                "manifest": manifest_txt,
                "readme": readme_txt,
            }, ensure_ascii=False, indent=2)

        def check_i18n_diff(mod_id: str) -> str:
            """检查指定模组内部语言文件（如 default.json / en.json 与 zh.json）之间缺失的翻译字段。Args: mod_id: 主模组 ID"""
            if not game_id:
                return "当前未选择游戏。"
            bundle = store.load_game_bundle(game_id)
            game = bundle["game"]
            mod = next((m for m in bundle["mods"] if m.id == mod_id), None)
            if not mod:
                return f"未找到模组 {mod_id}"
            base = Path(game.mods_dir) / mod.install_rel_path if mod.enabled else Path(mod.isolated_dir_path)
            diff = inspect_translation_missing_fields(base)
            return json.dumps(diff, ensure_ascii=False, indent=2)

        def check_dependency_and_conflicts() -> str:
            """检查当前游戏已启用模组的依赖缺漏、循环依赖、同路径文件冲突及声明的 manifest 依赖。"""
            if not game_id:
                return "当前未选择游戏。"
            bundle = store.load_game_bundle(game_id)
            mods = {m.id: m for m in bundle["mods"]}
            deps = bundle["dependencies"]

            missing_deps = []
            for d in deps:
                src = mods.get(d.source_mod_id)
                tgt = mods.get(d.target_mod_id)
                if src and src.enabled and (not tgt or not tgt.enabled):
                    missing_deps.append({
                        "mod": src.display_name,
                        "requires": tgt.display_name if tgt else d.target_mod_id,
                        "reason": "依赖模组未启用或不存在",
                    })

            # 检查 manifest 声明的 UniqueID 依赖
            uid_map: Dict[str, ModEntry] = {}
            for m in mods.values():
                uid = (m.manifest_raw or {}).get("UniqueID")
                if isinstance(uid, str) and uid:
                    uid_map[uid.lower()] = m

            manifest_missing = []
            for m in mods.values():
                if not m.enabled or not m.manifest_raw:
                    continue
                req_list = list(m.manifest_raw.get("Dependencies") or [])
                cpf = m.manifest_raw.get("ContentPackFor")
                if isinstance(cpf, dict):
                    req_list.append({"UniqueID": cpf.get("UniqueID"), "IsRequired": True})
                for item in req_list:
                    if not isinstance(item, dict):
                        continue
                    uid = str(item.get("UniqueID", "")).strip()
                    if not uid:
                        continue
                    is_req = bool(item.get("IsRequired", True))
                    found = uid_map.get(uid.lower())
                    if is_req and (not found or not found.enabled):
                        manifest_missing.append({
                            "mod": m.display_name,
                            "missing_unique_id": uid,
                            "status": "未安装" if not found else "已禁用",
                        })

            return json.dumps({
                "manual_dependency_issues": missing_deps,
                "manifest_dependency_issues": manifest_missing,
            }, ensure_ascii=False, indent=2)

        def fetch_nexus_mod_info(domain: str, mod_id: str) -> str:
            """从 Nexus Mods 获取模组页面详情、作者说明摘要及最新文件版本。Args: domain: 游戏域名如 stardewvalley; mod_id: 模组尾号"""
            nc = NexusClient(store.global_config.nexus_api_key)
            res = nc.verify_mod_page(domain, mod_id)
            if nc.api_key:
                files_res = nc.get_mod_files(domain, mod_id)
                if files_res.get("ok"):
                    res["recent_files"] = [
                        {
                            "file_id": f.get("file_id"),
                            "name": f.get("name"),
                            "version": f.get("version"),
                            "category": f.get("category_name"),
                            "description": str(f.get("description", ""))[:300],
                        }
                        for f in files_res.get("files", [])[:8]
                    ]
            return json.dumps(res, ensure_ascii=False, indent=2)

        return {
            "list_mods_detail": list_mods_detail,
            "inspect_mod_files": inspect_mod_files,
            "check_i18n_diff": check_i18n_diff,
            "check_dependency_and_conflicts": check_dependency_and_conflicts,
            "fetch_nexus_mod_info": fetch_nexus_mod_info,
        }

    # ------------------------------------------------------------------
    # 对话 / 排障 Agent 工作流执行入口
    # ------------------------------------------------------------------
    def run_agent(
        self,
        user_query: str,
        history: Optional[List[Dict[str, str]]] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        sys_prompt = (
            "你是一个专业的 Steam & Nexus 模组管理助手，熟悉星露谷物语 (SMAPI)、博德之门3 (BG3SE/PAK)、"
            "模拟人生4 (.package/.ts4script)、药剂工艺 (BepInEx) 以及各类游戏模组结构。\n"
            "你可以调用工具来检查模组列表、读取 manifest.json 和 ReadMe、比对 i18n 缺失翻译字段、"
            "检测依赖项及冲突、以及查询 Nexus 模组页面。\n"
            "请用清晰直观的中文回答，帮助玩家解决模组更新方式、汉化遗漏、冲突排查与依赖定位。\n"
        )
        if self.preset.system_prompt_extra:
            sys_prompt += "\n附加设定：\n" + self.preset.system_prompt_extra
        sys_prompt += "\n\n当前游戏环境概览：\n" + self._build_context_summary()

        tools_impl = self._build_local_tools_impl()

        if self.preset.provider == "anthropic":
            return self._run_anthropic_agent(sys_prompt, user_query, history or [], tools_impl, progress_cb)
        return self._run_openai_compatible_agent(sys_prompt, user_query, history or [], tools_impl, progress_cb)

    def _run_anthropic_agent(
        self,
        system_prompt: str,
        user_query: str,
        history: List[Dict[str, str]],
        tools_impl: Dict[str, Callable[..., str]],
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """使用 Anthropic 官方 SDK (`anthropic` + `@beta_tool` + `tool_runner`) 执行"""
        kwargs: Dict[str, Any] = {}
        if self.preset.api_key.strip():
            kwargs["api_key"] = self.preset.api_key.strip()
        if self.preset.base_url.strip():
            kwargs["base_url"] = self.preset.base_url.strip()

        client = anthropic.Anthropic(**kwargs)

        # 如果使用官方默认端点，未传 base_url 时开启 eager_input_streaming=True；自定义代理时不设该字段避免兼容性问题
        use_eager = not bool(self.preset.base_url.strip())

        @beta_tool(eager_input_streaming=use_eager)
        def list_mods_detail() -> str:
            """列出当前游戏所有模组的完整信息，包含版本、Nexus 尾号、安装路径、启用状态与附属关系。"""
            if progress_cb:
                progress_cb("正在读取当前游戏全部模组详情...")
            return tools_impl["list_mods_detail"]()

        @beta_tool(eager_input_streaming=use_eager)
        def inspect_mod_files(mod_id: str) -> str:
            """查看指定模组目录内的文件列表、manifest.json 与 ReadMe 摘要。

            Args:
                mod_id: 要检查的模组 ID（可从 list_mods_detail 获取）。
            """
            if progress_cb:
                progress_cb(f"正在检查模组文件与 ReadMe: {mod_id}")
            return tools_impl["inspect_mod_files"](mod_id=mod_id)

        @beta_tool(eager_input_streaming=use_eager)
        def check_i18n_diff(mod_id: str) -> str:
            """比对指定模组内基准语言文件与汉化文件的字段差异，找出缺失词条。

            Args:
                mod_id: 要检查汉化差异的模组 ID。
            """
            if progress_cb:
                progress_cb(f"正在比对汉化缺失字段: {mod_id}")
            return tools_impl["check_i18n_diff"](mod_id=mod_id)

        @beta_tool(eager_input_streaming=use_eager)
        def check_dependency_and_conflicts() -> str:
            """检查当前游戏已启用模组的依赖缺漏以及 manifest 声明依赖状况。"""
            if progress_cb:
                progress_cb("正在分析依赖关系与冲突...")
            return tools_impl["check_dependency_and_conflicts"]()

        @beta_tool(eager_input_streaming=use_eager)
        def fetch_nexus_mod_info(domain: str, mod_id: str) -> str:
            """查询 Nexus Mods 上指定模组的页面信息、描述及最新文件版本。

            Args:
                domain: Nexus 游戏域名，如 stardewvalley, baldursgate3。
                mod_id: 模组尾号数字 ID。
            """
            if progress_cb:
                progress_cb(f"正在查询 Nexus 模组 {domain}/{mod_id} ...")
            return tools_impl["fetch_nexus_mod_info"](domain=domain, mod_id=mod_id)

        messages: List[Dict[str, Any]] = []
        for h in history:
            if h.get("role") in {"user", "assistant"} and h.get("content"):
                messages.append({"role": h["role"], "content": h["content"]})
        messages.append({"role": "user", "content": user_query})

        model_id = self.preset.model.strip() or "claude-opus-5-5"
        max_tokens = max(1024, int(self.preset.max_tokens or 16000))

        run_params: Dict[str, Any] = {
            "model": model_id,
            "max_tokens": max_tokens,
            "system": system_prompt,
            "tools": [
                list_mods_detail,
                inspect_mod_files,
                check_i18n_diff,
                check_dependency_and_conflicts,
                fetch_nexus_mod_info,
            ],
            "messages": messages,
            "max_iterations": 12,
        }

        # 默认对 Claude 4.6+ / Opus 5.5 启用自适应思考；仅当显式为官方端点且符合模型要求时附加 server-side fallback
        is_modern_claude = any(k in model_id for k in ("opus-5", "sonnet-5", "fable-5", "mythos-5", "opus-4-7", "opus-4-8", "opus-4-6", "sonnet-4-6"))
        if is_modern_claude and self.preset.enable_thinking:
            run_params["thinking"] = {"type": "adaptive", "display": "summarized"}
            run_params["output_config"] = {"effort": self.preset.effort or "high"}

        if not self.preset.base_url.strip() and any(
            k in model_id for k in ("claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1")
        ):
            run_params["betas"] = ["server-side-fallback-2026-07-01"]
            run_params["fallbacks"] = "default"

        tool_logs: List[str] = []
        thinking_parts: List[str] = []
        final_message = None

        try:
            runner = client.beta.messages.tool_runner(**run_params, stream=True)
            for stream in runner:
                for event in stream:
                    if event.type == "content_block_delta":
                        if getattr(event.delta, "type", "") == "thinking_delta":
                            thinking_parts.append(event.delta.thinking)
                msg = stream.get_final_message()
                final_message = msg

                # 检查 stop_reason（eager_input_streaming / refusal / max_tokens 防护）
                if msg.stop_reason == "refusal":
                    detail = getattr(msg, "stop_details", None)
                    return {
                        "ok": False,
                        "reply": f"模型出于安全策略拒绝了该请求 ({getattr(detail, 'category', '')}: {getattr(detail, 'explanation', '')})",
                        "thinking": "".join(thinking_parts),
                        "tool_logs": tool_logs,
                    }
                if msg.stop_reason == "max_tokens" and any(b.type == "tool_use" for b in msg.content):
                    runner.close()
                    return {
                        "ok": False,
                        "reply": "响应达到 max_tokens 上限，工具参数被截断，请在 AI 预设中调高 max_tokens 后重试。",
                        "thinking": "".join(thinking_parts),
                        "tool_logs": tool_logs,
                    }

                for b in msg.content:
                    if b.type == "tool_use":
                        tool_logs.append(f"调用工具 `{b.name}` 参数: {json.dumps(b.input, ensure_ascii=False)}")

        except anthropic.BadRequestError as e:
            return {"ok": False, "reply": f"请求参数错误: {e.message}", "tool_logs": tool_logs}
        except anthropic.AuthenticationError:
            return {"ok": False, "reply": "Anthropic API 认证失败：请检查 API Key 或运行 `ant auth login`。", "tool_logs": tool_logs}
        except anthropic.PermissionDeniedError:
            return {"ok": False, "reply": "Anthropic API 权限不足。", "tool_logs": tool_logs}
        except anthropic.NotFoundError:
            return {"ok": False, "reply": f"未找到模型或接口: {model_id}", "tool_logs": tool_logs}
        except anthropic.RateLimitError:
            return {"ok": False, "reply": "Anthropic API 触发限流，请稍后再试。", "tool_logs": tool_logs}
        except anthropic.APIConnectionError as e:
            return {"ok": False, "reply": f"网络连接失败: {e}", "tool_logs": tool_logs}
        except anthropic.APIStatusError as e:
            return {"ok": False, "reply": f"Anthropic 服务异常 ({e.status_code}): {e.message}", "tool_logs": tool_logs}
        except ValueError as e:
            return {"ok": False, "reply": f"工具参数 JSON 解析失败: {e}", "tool_logs": tool_logs}

        text_reply = ""
        if final_message:
            text_reply = "\n".join(b.text for b in final_message.content if b.type == "text")

        return {
            "ok": True,
            "reply": text_reply,
            "thinking": "".join(thinking_parts),
            "tool_logs": tool_logs,
        }

    def _run_openai_compatible_agent(
        self,
        system_prompt: str,
        user_query: str,
        history: List[Dict[str, str]],
        tools_impl: Dict[str, Callable[..., str]],
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """使用通用 OpenAI 兼容 /chat/completions 接口执行多步工具调用 Agent 循环"""
        base = self.preset.base_url.strip().rstrip("/")
        if not base:
            return {"ok": False, "reply": "该 OpenAI 兼容预设未填写 Base URL。", "tool_logs": []}
        if not base.endswith("/chat/completions"):
            endpoint = f"{base}/chat/completions"
        else:
            endpoint = base

        openai_tools = [
            {
                "type": "function",
                "function": {
                    "name": "list_mods_detail",
                    "description": "列出当前游戏所有模组的完整信息，包含版本、Nexus 尾号、安装路径、启用状态与附属关系。",
                    "parameters": {"type": "object", "properties": {}, "required": []},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "inspect_mod_files",
                    "description": "查看指定模组目录内的文件列表、manifest.json 与 ReadMe 摘要。",
                    "parameters": {
                        "type": "object",
                        "properties": {"mod_id": {"type": "string", "description": "模组 ID"}},
                        "required": ["mod_id"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "check_i18n_diff",
                    "description": "比对指定模组内基准语言文件与汉化文件的字段差异，找出缺失词条。",
                    "parameters": {
                        "type": "object",
                        "properties": {"mod_id": {"type": "string", "description": "模组 ID"}},
                        "required": ["mod_id"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "check_dependency_and_conflicts",
                    "description": "检查当前游戏已启用模组的依赖缺漏以及 manifest 声明依赖状况。",
                    "parameters": {"type": "object", "properties": {}, "required": []},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "fetch_nexus_mod_info",
                    "description": "查询 Nexus Mods 上指定模组的页面信息、描述及最新文件版本。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "domain": {"type": "string", "description": "游戏域名"},
                            "mod_id": {"type": "string", "description": "模组尾号"},
                        },
                        "required": ["domain", "mod_id"],
                    },
                },
            },
        ]

        messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for h in history:
            if h.get("role") in {"user", "assistant"} and h.get("content"):
                messages.append({"role": h["role"], "content": h["content"]})
        messages.append({"role": "user", "content": user_query})

        headers = {"Content-Type": "application/json"}
        if self.preset.api_key.strip():
            headers["Authorization"] = f"Bearer {self.preset.api_key.strip()}"

        tool_logs: List[str] = []
        with httpx2.Client(timeout=120.0, follow_redirects=True) as client:
            for _ in range(10):
                payload = {
                    "model": self.preset.model.strip() or "gpt-4o",
                    "messages": messages,
                    "tools": openai_tools,
                    "temperature": float(self.preset.temperature),
                    "max_tokens": int(self.preset.max_tokens or 8192),
                }
                try:
                    r = client.post(endpoint, headers=headers, json=payload)
                    if r.status_code >= 400:
                        return {"ok": False, "reply": f"接口返回 {r.status_code}: {r.text[:500]}", "tool_logs": tool_logs}
                    data = r.json()
                except Exception as e:
                    return {"ok": False, "reply": f"请求 OpenAI 兼容接口失败: {e}", "tool_logs": tool_logs}

                choices = data.get("choices") or []
                if not choices:
                    return {"ok": False, "reply": "接口未返回 choices。", "tool_logs": tool_logs}
                msg = choices[0].get("message", {})
                tool_calls = msg.get("tool_calls") or []
                messages.append(msg)

                if not tool_calls:
                    return {
                        "ok": True,
                        "reply": msg.get("content") or "",
                        "tool_logs": tool_logs,
                    }

                for tc in tool_calls:
                    fn = tc.get("function", {})
                    fname = fn.get("name", "")
                    raw_args = fn.get("arguments", "{}")
                    try:
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                    except Exception:
                        parsed_args = {}
                    tool_logs.append(f"调用工具 `{fname}` 参数: {json.dumps(parsed_args, ensure_ascii=False)}")
                    if progress_cb:
                        progress_cb(f"正在执行 {fname}...")
                    if fname in tools_impl:
                        try:
                            res_text = tools_impl[fname](**parsed_args)
                        except Exception as e:
                            res_text = f"工具执行异常: {e}"
                    else:
                        res_text = f"未知工具: {fname}"
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id", fname),
                        "content": res_text,
                    })

        return {"ok": False, "reply": "Agent 循环超过最大轮次上限。", "tool_logs": tool_logs}

    # ------------------------------------------------------------------
    # 附属汉化未更新时的“尝试自行补全”：检查缺失字段 -> call AI for help -> 合并写回
    # ------------------------------------------------------------------
    def autofill_missing_translations(
        self,
        missing_entries: Dict[str, Any],
        existing_sample: Optional[Dict[str, Any]] = None,
        mod_name: str = "",
    ) -> Dict[str, Any]:
        """将缺失的 i18n 键值发给当前 AI 预设进行翻译补全，严格返回 key->中文译文 JSON"""
        if not missing_entries:
            return {"ok": True, "translations": {}}

        sample_json = json.dumps(dict(list((existing_sample or {}).items())[:15]), ensure_ascii=False, indent=2)
        missing_json = json.dumps(missing_entries, ensure_ascii=False, indent=2)

        prompt = (
            f"模组《{mod_name}》已更新，以下英文基准字段在现有汉化文件中缺失。\n"
            "请结合已有译文风格，把缺失字段翻译为自然、符合游戏语境的简体中文。\n"
            "务必保留所有占位符（例如 `{{name}}`、`{0}`、`%s`、`\\n` 等）不要修改或丢失。\n"
            "只输出一个合法 JSON 对象，键与输入完全一致，值为中文字符串，不要包含 Markdown 代码块之外的多余解释。\n\n"
            f"已有部分汉化参考：\n{sample_json}\n\n"
            f"待补全缺失字段：\n{missing_json}"
        )

        if self.preset.provider == "anthropic":
            kwargs: Dict[str, Any] = {}
            if self.preset.api_key.strip():
                kwargs["api_key"] = self.preset.api_key.strip()
            if self.preset.base_url.strip():
                kwargs["base_url"] = self.preset.base_url.strip()
            client = anthropic.Anthropic(**kwargs)
            model_id = self.preset.model.strip() or "claude-opus-5-5"
            req: Dict[str, Any] = {
                "model": model_id,
                "max_tokens": max(4096, int(self.preset.max_tokens or 16000)),
                "messages": [{"role": "user", "content": prompt}],
            }
            if any(k in model_id for k in ("opus-5", "sonnet-5", "fable-5", "opus-4-7", "opus-4-8", "opus-4-6", "sonnet-4-6")):
                req["thinking"] = {"type": "adaptive"}
                req["output_config"] = {"effort": "medium"}
            resp = client.messages.create(**req)
            if resp.stop_reason == "refusal":
                return {"ok": False, "error": "模型拒绝了该翻译请求"}
            raw_text = "\n".join(b.text for b in resp.content if b.type == "text")
        else:
            base = self.preset.base_url.strip().rstrip("/")
            if not base:
                return {"ok": False, "error": "OpenAI 兼容预设未填写 Base URL"}
            endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
            headers = {"Content-Type": "application/json"}
            if self.preset.api_key.strip():
                headers["Authorization"] = f"Bearer {self.preset.api_key.strip()}"
            with httpx2.Client(timeout=120.0, follow_redirects=True) as client:
                r = client.post(
                    endpoint,
                    headers=headers,
                    json={
                        "model": self.preset.model.strip() or "gpt-4o",
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.2,
                    },
                )
                r.raise_for_status()
                raw_text = r.json()["choices"][0]["message"]["content"]

        # 剥离可能存在的 ```json ``` 包裹并解析
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip().startswith("```"):
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()

        try:
            translated = json.loads(strip_json_comments(cleaned))
            if not isinstance(translated, dict):
                return {"ok": False, "error": "AI 返回的不是 JSON 对象", "raw": raw_text}
            return {"ok": True, "translations": translated}
        except Exception as e:
            return {"ok": False, "error": f"解析 AI 翻译 JSON 失败: {e}", "raw": raw_text}
