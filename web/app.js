const state = {
  globalConfig: null,
  games: [],
  templates: {},
  activeGameId: "",
  dashboard: null,
  currentFolderFilter: "__all__",
  selectedModIds: new Set(),
  aiHistory: [],
};

async function api(url, method = "GET", body = null) {
  const opts = { method, headers: {} };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let resp;
  try {
    resp = await fetch(url, opts);
  } catch {
    throw new Error("无法连接本地管理器。请确认启动窗口仍在运行，必要时重新运行启动Mod管理器.bat，并检查代理是否绕过 127.0.0.1。");
  }
  const data = await resp.json();
  if (!resp.ok || data.ok === false) {
    throw new Error(data.error || data.message || `请求失败 (${resp.status})`);
  }
  return data;
}

function escapeHtml(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

window.addEventListener("unhandledrejection", (event) => {
  alert(event.reason?.message || String(event.reason));
});

async function runButton(button, pendingText, action) {
  if (button.disabled) return;
  const label = button.textContent;
  button.disabled = true;
  button.textContent = pendingText;
  try {
    await action();
  } catch (error) {
    alert(error.message || String(error));
  } finally {
    button.textContent = label;
    button.disabled = false;
  }
}

function showModal(title, bodyHtml, buttons = []) {
  document.getElementById("modalTitle").textContent = title;
  document.getElementById("modalBody").innerHTML = bodyHtml;
  const foot = document.getElementById("modalFoot");
  foot.innerHTML = "";
  buttons.forEach((btn) => {
    const el = document.createElement("button");
    el.className = `btn ${btn.cls || "btn-secondary"}`;
    el.textContent = btn.text;
    el.onclick = () => runButton(el, "处理中…", () => btn.onClick?.());
    foot.appendChild(el);
  });
  document.getElementById("modalOverlay").classList.remove("hidden");
}

function closeModal() {
  document.getElementById("modalOverlay").classList.add("hidden");
}

async function pickPath(button, kind, targetInputId, title) {
  const input = document.getElementById(targetInputId);
  const endpoint = kind === "file" ? "/api/pick-file" : "/api/pick-folder";
  await runButton(button, "选择中…", async () => {
    const res = await api(`${endpoint}?title=${encodeURIComponent(title || "选择路径")}`);
    if (res.path && input?.isConnected) {
      input.value = res.path;
      input.dispatchEvent(new Event("change", { bubbles: true }));
    }
  });
}

// =========================================================================
// 启动加载 & 自动检查更新选单
// =========================================================================
async function bootstrap() {
  const data = await api("/api/bootstrap");
  state.steamSessionId = data.steam_session_id;
  state.globalConfig = data.global_config;
  state.games = data.games || [];
  state.templates = data.templates || {};
  state.dashboard = data.dashboard;
  state.activeGameId = data.dashboard ? data.dashboard.game.id : (state.games[0]?.id || "");

  renderAll();
  renderWatcherEvents(data.watcher_events || []);

  // 启动时自动检查更新并弹出选单页面
  if (state.globalConfig.check_updates_on_startup && state.games.length > 0) {
    try {
      const up = await api("/api/mods/check-all-games-updates", "POST", {});
      if (up.updatable && up.updatable.length > 0) {
        openUpdateMenuModal(up.updatable);
      }
    } catch (e) {
      console.warn("启动检查更新异常:", e);
    }
  } else if (state.games.length === 0) {
    openNewGameModal();
  }


}

async function reloadDashboard(gid = state.activeGameId) {
  if (!gid) return;
  state.activeGameId = gid;
  state.dashboard = await api(`/api/games/dashboard?game_id=${encodeURIComponent(gid)}`);
  const listRes = await api("/api/bootstrap");
  state.games = listRes.games || [];
  state.globalConfig = listRes.global_config;
  renderAll();
}

function renderAll() {
  renderRegistered();
  renderTopbar();
  renderFolderTree();
  renderModsTable();
  renderAddonCards();
  renderRelationsTab();
  renderPresetsTab();
  renderGameSettingsTab();
  if (state.dashboard) updateLaunchFields("gs");
  renderOperationsTab();
  updateAiPresetHeader();
}

function renderTopbar() {
  const sel = document.getElementById("gameSelect");
  sel.innerHTML = "";
  if (state.games.length === 0) {
    sel.innerHTML = '<option value="">请先新增一款游戏</option>';
  } else {
    state.games.forEach((g) => {
      const opt = document.createElement("option");
      opt.value = g.id;
      opt.textContent = g.name;
      if (g.id === state.activeGameId) opt.selected = true;
      sel.appendChild(opt);
    });
  }

  const launch = document.getElementById("btnLaunchGame");
  const labels = {steam:"通过 Steam 启动",exe:"启动 EXE",custom:"自定义启动"};
  launch.textContent = "▶ " + (labels[state.dashboard?.game.launch_mode] || "启动游戏");
  launch.disabled = !state.dashboard;
  const game = state.dashboard?.game;
  document.getElementById("btnSteamDirect").hidden = !game?.steam_app_id ||
    game.launch_mode === "steam" || state.steamSessionId === game.id;
  const sub = document.getElementById("activeGameSubtitle");
  const metaBar = document.getElementById("gameMetaBar");
  if (!state.dashboard) {
    sub.textContent = "点击右上角「+ 新增游戏」即可开始管理星露谷、博德3、模拟人生、药剂工艺等模组";
    metaBar.innerHTML = "";
    return;
  }
  const g = state.dashboard.game;
  const mods = state.dashboard.mods || [];
  const enabledCnt = mods.filter((m) => m.enabled).length;
  sub.textContent = `${g.name} · 游戏版本: ${g.detected_game_version || "未识别"} · ModAPI: ${g.mod_api_type} ${g.mod_api_version || ""}`;
  metaBar.innerHTML = `
    <span>模组路径: <strong>${escapeHtml(g.mods_dir || "未配置")}</strong></span>
    <span>游戏本体版本: <strong>${escapeHtml(g.detected_game_version || "点击右侧可自动识别")}</strong> <button class="btn-mini" onclick="refreshGameVer()">刷新版本</button></span>
    <span>已启用: <strong>${enabledCnt} / ${mods.length}</strong></span>
    <span>目标格式: <strong>${escapeHtml(g.processing?.target_format || "auto")}</strong></span>
  `;
}

function renderFolderTree() {
  const tree = document.getElementById("folderTree");
  const moveSel = document.getElementById("batchMoveTarget");
  tree.innerHTML = "";
  moveSel.innerHTML = '<option value="">根目录 (mods/)</option>';
  if (!state.dashboard) return;

  const mods = state.dashboard.mods || [];
  const subfolders = state.dashboard.subfolders || [];

  const addItem = (key, label, count, showActions = false) => {
    const div = document.createElement("div");
    div.className = `folder-item ${state.currentFolderFilter === key ? "active" : ""}`;
    div.innerHTML = `
      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">📁 ${escapeHtml(label)} (${count})</span>
      ${showActions ? `<span style="display:flex;gap:3px;">
        <button class="btn-mini" onclick="event.stopPropagation();renameSubfolder('${escapeHtml(key)}')">改名</button>
        <button class="btn-mini" onclick="event.stopPropagation();deleteSubfolder('${escapeHtml(key)}')">删</button>
      </span>` : ""}
    `;
    div.onclick = () => {
      state.currentFolderFilter = key;
      renderFolderTree();
      renderModsTable();
    };
    tree.appendChild(div);
  };

  addItem("__all__", "全部位置", mods.length, false);
  addItem("", "根目录 (未分组)", mods.filter((m) => !m.user_folder_group).length, false);

  subfolders.forEach((f) => {
    const cnt = mods.filter((m) => m.user_folder_group === f).length;
    addItem(f, f, cnt, true);
    const opt = document.createElement("option");
    opt.value = f;
    opt.textContent = f;
    moveSel.appendChild(opt);
  });
}

function renderModsTable() {
  const tbody = document.getElementById("modTableBody");
  tbody.innerHTML = "";
  if (!state.dashboard) return;

  const q = (document.getElementById("modSearchInput").value || "").trim().toLowerCase();
  const filter = document.getElementById("modFilterSelect").value;
  const mods = state.dashboard.mods || [];
  const modMap = Object.fromEntries(mods.map((m) => [m.id, m]));

  const filtered = mods.filter((m) => {
    if (state.currentFolderFilter !== "__all__" && (m.user_folder_group || "") !== state.currentFolderFilter) {
      return false;
    }
    if (filter === "enabled" && !m.enabled) return false;
    if (filter === "disabled" && m.enabled) return false;
    if (filter === "updatable" && !m.update_available) return false;
    if (filter === "addon" && !m.is_addon_of_mod_id) return false;
    if (filter === "local" && !m.is_local_created) return false;
    if (q) {
      const hay = `${m.display_name} ${m.author} ${m.nexus_mod_id} ${m.install_rel_path}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  filtered.forEach((m) => {
    const tr = document.createElement("tr");
    const verOptions = (m.versions || [])
      .map((v) => `<option value="${escapeHtml(v.version)}" ${v.version === m.current_version ? "selected" : ""}>${escapeHtml(v.version)}</option>`)
      .join("");

    let nexusBadge = '<span class="badge">未绑定尾号</span>';
    if (m.do_not_track) {
      nexusBadge = '<span class="badge">已标注不追踪</span>';
    } else if (m.nexus_mod_id) {
      const verifyTag = m.nexus_page_exists === true
        ? '<span class="badge badge-ok">页面已验证</span>'
        : (m.nexus_page_exists === false ? '<span class="badge badge-err">页面不存在/404</span>' : '<span class="badge">待验证</span>');
      nexusBadge = `<a href="${escapeHtml(m.nexus_url)}" target="_blank" style="color:#82b1ff;text-decoration:none;">#${escapeHtml(m.nexus_mod_id)}</a> ${verifyTag}`;
      if (m.update_available) {
        nexusBadge += `<br/><span class="badge badge-warn">可更新: ${escapeHtml(m.latest_nexus_version)}</span>`;
      }
    }

    const tags = [];
    if (m.is_local_created) tags.push('<span class="badge badge-blue">本地创建</span>');
    if (m.is_addon_of_mod_id) {
      const p = modMap[m.is_addon_of_mod_id];
      tags.push(`<span class="badge badge-warn">附属→${escapeHtml(p ? p.display_name : m.is_addon_of_mod_id)}</span>`);
    }
    if (m.addon_status === "parent_updated_addon_stale") {
      tags.push('<span class="badge badge-err">附属未更新待处理</span>');
    } else if (m.addon_status === "manual_required") {
      tags.push('<span class="badge badge-err">需手动合并</span>');
    } else if (m.addon_status === "auto_merged") {
      tags.push('<span class="badge badge-ok">已自动合并</span>');
    }

    tr.innerHTML = `
      <td><input type="checkbox" class="mod-row-check" data-id="${escapeHtml(m.id)}" ${state.selectedModIds.has(m.id) ? "checked" : ""} /></td>
      <td><input type="checkbox" ${m.enabled ? "checked" : ""} onchange="toggleMod('${escapeHtml(m.id)}', this.checked)" /></td>
      <td>
        <div style="font-weight:600">${escapeHtml(m.display_name)}</div>
        <div class="muted">${escapeHtml(m.author || "未知作者")}</div>
      </td>
      <td>
        <div>当前: <strong>${escapeHtml(m.current_version || "未知")}</strong></div>
        ${m.versions && m.versions.length > 1 ? `<select class="select-input" style="margin-top:4px;padding:2px 6px;font-size:12px;" onchange="switchModVer('${escapeHtml(m.id)}', this.value)">${verOptions}</select>` : ""}
      </td>
      <td>${nexusBadge}</td>
      <td>
        <div>${escapeHtml(m.user_folder_group || "根目录")}</div>
        <div class="muted">${escapeHtml(m.file_format || "folder")}</div>
      </td>
      <td>${tags.join("")}</td>
      <td>
        <div style="display:flex;gap:4px;flex-wrap:wrap;">
          <button class="btn-mini" onclick="openModMetaModal('${escapeHtml(m.id)}')">编辑/尾号</button>
          <button class="btn-mini" onclick="openInExplorer('${escapeHtml(m.id)}')">在文件夹中打开</button>
          ${m.update_available ? `<button class="btn-mini btn-warn" onclick="updateSingleMod('${escapeHtml(m.id)}')">更新</button>` : ""}
        </div>
      </td>
    `;
    tbody.appendChild(tr);
  });

  document.querySelectorAll(".mod-row-check").forEach((cb) => {
    cb.onchange = () => {
      const id = cb.getAttribute("data-id");
      if (cb.checked) state.selectedModIds.add(id);
      else state.selectedModIds.delete(id);
      document.getElementById("selectedCount").textContent = state.selectedModIds.size;
    };
  });
  document.getElementById("selectedCount").textContent = state.selectedModIds.size;
}

// =========================================================================
// 附属 / 汉化处理页
// =========================================================================
function renderAddonCards() {
  const wrap = document.getElementById("addonCardsContainer");
  wrap.innerHTML = "";
  if (!state.dashboard) return;
  const mods = state.dashboard.mods || [];
  const modMap = Object.fromEntries(mods.map((m) => [m.id, m]));
  const addons = mods.filter((m) => m.is_addon_of_mod_id);

  if (addons.length === 0) {
    wrap.innerHTML = '<div class="card"><p class="muted">当前还没有设为“翻译/附属版本”的模组。请在模组列表点击任意模组的「编辑/尾号」绑定主模组。</p></div>';
    return;
  }

  addons.forEach((a) => {
    const parent = modMap[a.is_addon_of_mod_id];
    const card = document.createElement("div");
    card.className = "card";
    card.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong>${escapeHtml(a.display_name)}</strong>
        <span class="badge ${a.addon_status === "auto_merged" ? "badge-ok" : "badge-warn"}">${escapeHtml(a.addon_status || "待处理")}</span>
      </div>
      <div class="muted">对应主模组：<strong>${escapeHtml(parent ? parent.display_name : a.is_addon_of_mod_id)}</strong> (${escapeHtml(a.addon_relation_type || "translation")})</div>
      <div class="muted">自动合并开关：${a.disable_auto_merge ? "已禁用（以后不再自动处理）" : "启用默认规则"}</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:4px;">
        <button class="btn-mini btn-primary" onclick="autoMergeAddon('${escapeHtml(a.id)}')">按默认规则自动合并</button>
        <button class="btn-mini" onclick="openInExplorer('${escapeHtml(a.id)}')">打开文件夹并弹出双网页</button>
        <button class="btn-mini btn-warn" onclick="aiAutofillAddon('${escapeHtml(a.id)}')">检查缺失字段并 Call AI 补全</button>
        <button class="btn-mini" onclick="markAddonStatus('${escapeHtml(a.id)}', 'ignored')">无视本次提醒</button>
        <button class="btn-mini" onclick="disableAddonAuto('${escapeHtml(a.id)}', ${!a.disable_auto_merge})">${a.disable_auto_merge ? "恢复自动处理" : "以后不再自动处理"}</button>
      </div>
    `;
    wrap.appendChild(card);
  });
}

// =========================================================================
// 依赖与模组组页
// =========================================================================
function renderRelationsTab() {
  if (!state.dashboard) return;
  const mods = state.dashboard.mods || [];
  const modMap = Object.fromEntries(mods.map((m) => [m.id, m]));
  const deps = state.dashboard.dependencies || [];
  const groups = state.dashboard.groups || [];

  const fillSel = (id) => {
    const s = document.getElementById(id);
    s.innerHTML = mods.map((m) => `<option value="${escapeHtml(m.id)}">${escapeHtml(m.display_name)}</option>`).join("");
  };
  fillSel("depSourceSelect");
  fillSel("depTargetSelect");
  fillSel("groupModsSelect");

  const depList = document.getElementById("depList");
  depList.innerHTML = deps.length === 0 ? '<p class="muted">暂无手动设置的依赖边</p>' : "";
  deps.forEach((d, idx) => {
    const src = modMap[d.source_mod_id]?.display_name || d.source_mod_id;
    const tgt = modMap[d.target_mod_id]?.display_name || d.target_mod_id;
    const row = document.createElement("div");
    row.className = "list-item";
    row.innerHTML = `
      <span><strong>${escapeHtml(src)}</strong> 依赖 <strong>${escapeHtml(tgt)}</strong> ${d.note ? `<span class="muted">(${escapeHtml(d.note)})</span>` : ""}</span>
      <button class="btn-mini btn-danger" onclick="removeDependency(${idx})">删除</button>
    `;
    depList.appendChild(row);
  });

  const grpList = document.getElementById("groupList");
  grpList.innerHTML = groups.length === 0 ? '<p class="muted">暂无模组组</p>' : "";
  groups.forEach((g, idx) => {
    const names = (g.mod_ids || []).map((id) => modMap[id]?.display_name || id).join("、");
    const row = document.createElement("div");
    row.className = "list-item";
    row.innerHTML = `
      <div>
        <div><strong>${escapeHtml(g.name)}</strong> (${(g.mod_ids || []).length} 个模组)</div>
        <div class="muted">${escapeHtml(names)}</div>
      </div>
      <div style="display:flex;gap:4px;">
        <button class="btn-mini btn-primary" onclick="enableGroupMods(${idx}, true)">全组启用</button>
        <button class="btn-mini" onclick="enableGroupMods(${idx}, false)">全组隔离</button>
        <button class="btn-mini btn-danger" onclick="removeGroup(${idx})">删</button>
      </div>
    `;
    grpList.appendChild(row);
  });
}

// =========================================================================
// 预设与 Steam 启动项页
// =========================================================================
function renderPresetsTab() {
  if (!state.dashboard) return;
  const g = state.dashboard.game;
  const presets = state.dashboard.presets || [];
  const steamBox = document.getElementById("steamLaunchBox");
  steamBox.innerHTML = `
    <h3>Steam 截图与游戏内界面</h3>
    <p>需要 F12 截图或 Shift + Tab 时，建议清空 Steam 属性里的管理器启动命令，单独运行管理器，调整模组后点击「从 Steam 启动」。也可以在当前游戏独立设置里选择「通过 Steam 启动」。这两种方式都使用 Steam 的启动参数。</p>
    <h3>可选：Steam 启动项接管（部分游戏的叠加层可能失效）</h3>
    <p class="muted">在 Steam 库右键《${escapeHtml(g.name)}》→ 属性 → 启动选项，粘贴下方命令。下次在 Steam 点击开始游戏时会先唤起本管理器管理模组后再启动原游戏：</p>
    <code>${escapeHtml(state.dashboard.steam_wrapper_hint)}</code>
  `;

  const wrap = document.getElementById("presetsContainer");
  wrap.innerHTML = "";
  presets.forEach((p) => {
    const enabledCnt = (p.items || []).filter((i) => i.enabled).length;
    const card = document.createElement("div");
    card.className = "card";
    card.innerHTML = `
      <div style="display:flex;justify-content:space-between;">
        <strong>${escapeHtml(p.name)}</strong>
        <span class="badge badge-blue">目标版本: ${escapeHtml(p.target_game_version || "通用")}</span>
      </div>
      <div class="muted">Mod API: ${escapeHtml(p.mod_api_type || g.mod_api_type)} ${escapeHtml(p.mod_api_version || "")}</div>
      <div class="muted">包含启用模组: ${enabledCnt} 个 | 启动参数: ${escapeHtml(p.launch_args_override || "默认")}</div>
      <div style="display:flex;gap:6px;">
        <button class="btn-mini btn-primary" onclick="applyPreset('${escapeHtml(p.id)}')">立即应用此预设</button>
        <button class="btn-mini" onclick="editPresetModal('${escapeHtml(p.id)}')">配置版本与模组</button>
      </div>
    `;
    wrap.appendChild(card);
  });
}

// =========================================================================
// 游戏独立设置页
// =========================================================================
function launchFields(prefix, game = {}) {
  const modes = { auto:"自动（沿用旧设置）", steam:"通过 Steam 启动", exe:"直接启动 EXE", custom:"自定义启动命令" };
  const mode = game.launch_mode || "auto";
  return `<div class="form-row"><label for="${prefix}_mode">启动方式</label>
    <select class="select-input" id="${prefix}_mode" onchange="updateLaunchFields('${prefix}')">
      ${Object.entries(modes).map(([id,label])=>`<option value="${id}" ${mode===id?"selected":""}>${label}</option>`).join("")}
    </select>
    <div class="muted" id="${prefix}_hint"></div></div>
    <div id="${prefix}_custom" hidden>
      <label>自定义启动程序（.exe）</label>
      <div class="inline-row"><input class="text-input" id="${prefix}_loader" value="${escapeHtml(game.custom_executable)}" placeholder="例如 StardewModdingAPI.exe">
      <button class="btn-mini" onclick="pickPath(this,'file','${prefix}_loader','选择自定义启动程序')">浏览</button></div>
      <label>自定义参数（可选）</label><input class="text-input" id="${prefix}_custom_args" value="${escapeHtml(game.custom_args)}" placeholder='例如 --profile "My Mods"'>
    </div>
    <div id="${prefix}_direct"><label>游戏 EXE 启动参数</label>
    <input id="${prefix}_launch_args" class="text-input" value="${escapeHtml(game.launch_args)}"></div>`;
}

function updateLaunchFields(prefix) {
  const field = name => document.getElementById(prefix + "_" + name);
  const mode = field("mode").value;
  field("custom").hidden = mode !== "custom";
  field("direct").hidden = !["auto","exe"].includes(mode);
  field("hint").textContent = {
    auto:"优先使用游戏 EXE，找不到时通过 Steam 启动。由 Steam 接管时使用原始命令。",
    steam:"使用 Steam App ID，启动参数请在 Steam 属性中设置。由 Steam 接管时直接执行原始命令。",
    exe:"仅运行游戏主程序并传入下方参数，不回退到 Steam。",
    custom:"运行下方程序及其参数。工作目录为程序所在目录，游戏主程序仍用于版本识别。"
  }[mode];
}

function readLaunchFields(prefix) {
  const value = name => document.getElementById(prefix + "_" + name).value.trim();
  return {launch_mode:value("mode"),launch_args:value("launch_args"),
    custom_executable:value("loader"),custom_args:value("custom_args")};
}

function renderGameSettingsTab() {
  const box = document.getElementById("gameSettingsForm");
  if (!state.dashboard) {
    box.innerHTML = "<p class='muted'>请先选择或新增游戏</p>";
    return;
  }
  const g = state.dashboard.game;
  const p = g.processing || {};
  box.innerHTML = `
    <div class="card">
      <h3>基础路径与游戏信息</h3>
      <div class="form-row"><label>游戏名称</label><input id="gs_name" class="text-input" value="${escapeHtml(g.name)}" /></div>
      <div class="form-row"><label>Nexus 游戏域名 (如 stardewvalley / baldursgate3 / thesims4)</label><input id="gs_domain" class="text-input" value="${escapeHtml(g.nexus_domain)}" /></div>
      <div class="form-row"><label>Steam App ID</label><input id="gs_steam_id" class="text-input" value="${escapeHtml(g.steam_app_id)}" /></div>
      <div class="form-row"><label>Mod 文件夹路径</label><div class="inline-row"><input id="gs_mods_dir" class="text-input" value="${escapeHtml(g.mods_dir)}" /><button class="btn-mini" onclick="pickPath(this,'folder','gs_mods_dir','选择 Mod 文件夹')">浏览</button></div></div>
      <div class="form-row"><label>本游戏的下载监听目录（留空沿用全局设置）</label><div class="inline-row"><input id="gs_watch" class="text-input" value="${escapeHtml(g.downloads_watch_dir)}" placeholder="${escapeHtml(state.globalConfig.downloads_watch_dir)}"><button class="btn-mini" onclick="pickPath(this,'folder','gs_watch')">浏览</button></div></div>
      <div class="form-row"><label>游戏可执行文件 (.exe)</label><div class="inline-row"><input id="gs_exe" class="text-input" value="${escapeHtml(g.executable_path)}" /><button class="btn-mini" onclick="pickPath(this,'file','gs_exe','选择游戏主程序')">浏览</button></div></div>
      <div class="form-row"><label>版本识别目标文件（留空则读取主程序）</label><div class="inline-row"><input id="gs_ver_file" class="text-input" value="${escapeHtml(g.version_detect_file)}" /><button class="btn-mini" onclick="pickPath(this,'file','gs_ver_file','选择版本文件')">浏览</button></div></div>
      <div class="form-row"><label>Mod API 类型与版本</label>
        <div class="inline-row">
          <select id="gs_api_type" class="select-input">
            ${["none","smapi","bepinex","bg3se","script_hook","custom"].map(x => `<option value="${x}" ${g.mod_api_type===x?"selected":""}>${x}</option>`).join("")}
          </select>
          <input id="gs_api_ver" class="text-input" placeholder="如 4.1.10" value="${escapeHtml(g.mod_api_version)}" />
        </div>
      </div>
      ${launchFields("gs", g)}
    </div>

    <div class="card">
      <h3>模组下载与解压默认策略</h3>
      <div class="form-row"><label><input type="checkbox" id="gs_extract" ${p.extract_archive ? "checked" : ""} /> 下载/导入压缩包时自动解压</label></div>
      <div class="form-row"><label><input type="checkbox" id="gs_nested" ${p.extract_nested ? "checked" : ""} /> 若存在嵌套压缩包或套娃文件夹，自动提取最终有效文件</label></div>
      <div class="form-row"><label><input type="checkbox" id="gs_keep_old" ${p.keep_old_versions_on_update ? "checked" : ""} /> 更新模组时保存旧版本到管理器独立目录（防共存冲突）</label></div>
      <div class="form-row"><label><input type="checkbox" id="gs_preserve_sub" ${p.preserve_user_subfolders ? "checked" : ""} /> 保留玩家在 mods 内的子文件夹分类位置</label></div>
      <div class="form-row"><label>默认解压器</label>
        <select id="gs_extractor" class="select-input">
          ${[["auto","自动挑选(7z优先)"],["builtin","Python内置(仅zip)"],["7z","7-Zip"],["winrar","WinRAR"],["bandizip","Bandizip"]].map(([k,v]) => `<option value="${k}" ${p.extractor_tool===k?"selected":""}>${v}</option>`).join("")}
        </select>
      </div>
      <div class="form-row"><label>期望最终文件格式</label>
        <select id="gs_target_fmt" class="select-input">
          ${[["auto","自动保持结构"],["folder","文件夹 (如 SMAPI 模组)"],["pak","单/多 .pak (如博德3)"],["dll","单/多 .dll (如 BepInEx 插件)"],["json","单/多 .json"],["package","Sims4 (.package/.ts4script)"],["zip","原样 .zip"],["custom","自定义扩展名"]].map(([k,v]) => `<option value="${k}" ${p.target_format===k?"selected":""}>${v}</option>`).join("")}
        </select>
      </div>
      <div class="form-row"><label>自定义扩展名（逗号分隔，如 .pak,.lsx）</label><input id="gs_custom_ext" class="text-input" value="${escapeHtml((p.custom_target_extensions||[]).join(","))}" /></div>
      <div class="form-row"><label>下载后保留哪一渠道的名称</label>
        <select id="gs_naming_pref" class="select-input">
          ${[
            ["nexus_mod_name","Nexus 页面模组名"],
            ["nexus_file_name","Nexus 文件名"],
            ["nexus_file_desc","Nexus 文件描述"],
            ["local_filename","本地压缩包/文件名"],
            ["manifest_name","manifest.json 里保存的名字"],
            ["github_repo","GitHub 仓库名"],
            ["github_release","GitHub Releases 描述"],
            ["folder_level_name","指定层级文件夹名"],
          ].map(([k,v]) => `<option value="${k}" ${p.naming_preference===k?"selected":""}>${v}</option>`).join("")}
        </select>
      </div>
      <div class="form-row"><label>命名附加项</label>
        <div class="inline-row">
          <label><input type="checkbox" id="gs_inc_ver" ${p.include_version_in_name ? "checked" : ""} /> 附带版本号</label>
          <label><input type="checkbox" id="gs_inc_author" ${p.include_author_in_name ? "checked" : ""} /> 附带作者</label>
        </div>
      </div>
    </div>
  `;
}

// =========================================================================
// 操作历史与一键撤销页
// =========================================================================
function renderOperationsTab() {
  const box = document.getElementById("operationsList");
  box.innerHTML = "";
  if (!state.dashboard) return;
  const ops = state.dashboard.operations || [];
  if (ops.length === 0) {
    box.innerHTML = '<p class="muted">暂无自动操作记录</p>';
    return;
  }
  ops.forEach((op) => {
    const row = document.createElement("div");
    row.className = "list-item";
    row.innerHTML = `
      <label style="display:flex;align-items:center;gap:8px;flex:1;">
        <input type="checkbox" class="undo-check" value="${escapeHtml(op.id)}" ${op.undone ? "disabled" : ""} />
        <div>
          <div><strong>[${escapeHtml(op.op_type)}]</strong> ${escapeHtml(op.summary)} ${op.undone ? '<span class="badge badge-ok">已撤销</span>' : ""}</div>
          <div class="muted">${escapeHtml(op.created_at)} | 备份路径: ${escapeHtml(op.backup_snapshot_dir)}</div>
        </div>
      </label>
    `;
    box.appendChild(row);
  });
}

function renderWatcherEvents(events) {
  const feed = document.getElementById("watcherFeed");
  if (!events || events.length === 0) {
    feed.innerHTML = '<div class="muted">仅匹配已发起的下载。未识别时可指定文件。</div>';
    return;
  }
  feed.innerHTML = events
    .slice()
    .reverse()
    .slice(0, 8)
    .map((ev) => {
      return `<div class="watcher-entry">${escapeHtml(ev.message)}</div>`;
    })
    .join("");
}

function updateAiPresetHeader() {
  const el = document.getElementById("activeAiPresetLabel");
  if (!state.globalConfig) return;
  const p = (state.globalConfig.ai_presets || []).find((x) => x.id === state.globalConfig.active_ai_preset_id);
  el.textContent = p ? `当前 AI 预设：${p.name} (${p.provider} / ${p.model})` : "未选择 AI 预设";
}

// =========================================================================
// 交互动作
// =========================================================================
async function toggleMod(modId, enable) {
  try {
    const res = await api("/api/mods/toggle", "POST", { game_id: state.activeGameId, mod_id: modId, enable });
    state.dashboard = res.dashboard;
    renderAll();
  } catch (e) {
    alert(e.message);
    reloadDashboard();
  }
}

async function switchModVer(modId, version) {
  try {
    const res = await api("/api/mods/switch-version", "POST", { game_id: state.activeGameId, mod_id: modId, version });
    state.dashboard = res.dashboard;
    renderAll();
  } catch (e) {
    alert(e.message);
  }
}

async function openInExplorer(modId) {
  const res = await api("/api/mods/open-explorer", "POST", { game_id: state.activeGameId, mod_id: modId });
  if (res.opened_urls && res.opened_urls.length > 0) {
    alert(`已打开文件夹，并在浏览器中同步打开了主/附属模组共 ${res.opened_urls.length} 个网页供对照！`);
  }
}

async function refreshGameVer() {
  const res = await api("/api/games/refresh-version", "POST", { game_id: state.activeGameId });
  alert(`识别到游戏版本：${res.version || "未检测到版本信息（可在游戏独立设置指定版本文件）"}`);
  reloadDashboard();
}

function openModMetaModal(modId) {
  const mods = state.dashboard.mods || [];
  const m = mods.find((x) => x.id === modId);
  if (!m) return;
  const parentOptions = `<option value="">（无，作为独立主模组）</option>` + mods
    .filter((x) => x.id !== m.id)
    .map((x) => `<option value="${escapeHtml(x.id)}" ${m.is_addon_of_mod_id === x.id ? "selected" : ""}>${escapeHtml(x.display_name)}</option>`)
    .join("");

  const html = `
    <div class="form-row"><label>展示名称</label><input id="mm_name" class="text-input" value="${escapeHtml(m.display_name)}" /></div>
    <div class="form-row"><label>作者</label><input id="mm_author" class="text-input" value="${escapeHtml(m.author)}" /></div>
    <div class="form-row"><label>当前版本号</label><input id="mm_ver" class="text-input" value="${escapeHtml(m.current_version)}" /></div>
    <div class="form-row"><label>Nexus 尾号 (数字ID)</label><input id="mm_nid" class="text-input" value="${escapeHtml(m.nexus_mod_id)}" /></div>
    <div class="form-row"><label>或直接粘贴 Nexus 下载链接</label><input id="mm_nurl" class="text-input" value="${escapeHtml(m.nexus_url)}" placeholder="https://www.nexusmods.com/..." /></div>
    <div class="inline-row">
      <label><input type="checkbox" id="mm_dnt" ${m.do_not_track ? "checked" : ""} /> 标注为不追踪</label>
      <label><input type="checkbox" id="mm_local" ${m.is_local_created ? "checked" : ""} /> 设为本地创建（自动处理不碰它）</label>
      <label><input type="checkbox" id="mm_verify" checked /> 保存时在线验证页面是否存在</label>
    </div>
    <hr class="sep" />
    <div class="form-row"><label>设为另一个模组的翻译 / 附属版本</label><select id="mm_parent" class="select-input">${parentOptions}</select></div>
    <div class="form-row"><label>附属类型</label>
      <select id="mm_rel_type" class="select-input">
        <option value="translation" ${m.addon_relation_type==="translation"?"selected":""}>汉化翻译 (translation)</option>
        <option value="patch" ${m.addon_relation_type==="patch"?"selected":""}>兼容补丁 (patch)</option>
        <option value="addon" ${m.addon_relation_type==="addon"?"selected":""}>通用附属 (addon)</option>
      </select>
    </div>
    <label><input type="checkbox" id="mm_no_auto" ${m.disable_auto_merge ? "checked" : ""} /> 以后不再自动处理此模组</label>
  `;

  showModal(`编辑模组：${m.display_name}`, html, [
    { text: "取消", onClick: closeModal },
    {
      text: "保存设置",
      cls: "btn-primary",
      onClick: async () => {
        await api("/api/mods/update-meta", "POST", {
          game_id: state.activeGameId,
          mod_id: m.id,
          patch: {
            display_name: document.getElementById("mm_name").value,
            author: document.getElementById("mm_author").value,
            current_version: document.getElementById("mm_ver").value,
            nexus_mod_id: document.getElementById("mm_nid").value,
            nexus_url: document.getElementById("mm_nurl").value,
            do_not_track: document.getElementById("mm_dnt").checked,
            is_local_created: document.getElementById("mm_local").checked,
            verify_now: document.getElementById("mm_verify").checked,
          },
        });
        await api("/api/addons/set-relation", "POST", {
          game_id: state.activeGameId,
          addon_mod_id: m.id,
          parent_mod_id: document.getElementById("mm_parent").value,
          relation_type: document.getElementById("mm_rel_type").value,
          disable_auto_merge: document.getElementById("mm_no_auto").checked,
        });
        closeModal();
        reloadDashboard();
      },
    },
  ]);
}

function openUpdateMenuModal(items) {
  const rows = items.map((it, i) => `
    <div class="list-item">
      <label style="display:flex;align-items:center;gap:8px;flex:1;">
        <input type="checkbox" class="upd-chk" data-gid="${escapeHtml(it.game_id || state.activeGameId)}" value="${escapeHtml(it.mod_id)}" checked />
        <div>
          <div><strong>${escapeHtml(it.display_name)}</strong> ${it.game_name ? `<span class="badge">${escapeHtml(it.game_name)}</span>` : ""}</div>
          <div class="muted">${escapeHtml(it.current_version)} → <strong style="color:var(--warn)">${escapeHtml(it.latest_version)}</strong></div>
        </div>
      </label>
      ${it.nexus_url ? `<a href="${escapeHtml(it.nexus_url)}" target="_blank" class="btn-mini">打开页面</a>` : ""}
    </div>
  `).join("");

  showModal(`发现 ${items.length} 个模组有新版本`, `
    <p class="muted">请自由勾选需要更新的模组。更新前管理器将把旧版本文件保存在管理器自身目录以免新旧共存冲突：</p>
    <label><input type="checkbox" id="updSaveOld" checked /> 更新时保存旧版本模组文件（供历史版本与预设切换）</label>
    <div class="list-box" style="max-height:360px;overflow-y:auto;">${rows}</div>
  `, [
    { text: "暂不更新", onClick: closeModal },
    {
      text: "更新选中的模组",
      cls: "btn-primary",
      onClick: async () => {
        const saveOld = document.getElementById("updSaveOld").checked;
        const grouped = {};
        document.querySelectorAll(".upd-chk:checked").forEach((c) => {
          const gid = c.getAttribute("data-gid");
          grouped[gid] = grouped[gid] || [];
          grouped[gid].push(c.value);
        });
        closeModal();
        let addonAlerts = [];
        let browserCount = 0;
        const failures = [];
        for (const [gid, ids] of Object.entries(grouped)) {
          const r = await api("/api/mods/update-selected", "POST", { game_id: gid, mod_ids: ids, save_old_version: saveOld });
          (r.results || []).forEach((item) => {
            if (!item.ok) failures.push(item.error);
            if (item.mode === "browser_opened") browserCount++;
            if (item.addon_alerts) addonAlerts.push(...item.addon_alerts);
          });
        }
        await reloadDashboard();
        await refreshDownloads();
        if (failures.length) alert(failures.join("\n"));
        if (addonAlerts.length > 0) {
          openAddonAlertsModal(addonAlerts);
        } else if (browserCount > 0) {
          alert(`已打开 ${browserCount} 个 Nexus 下载页，请查看左侧下载任务。未核实的文件需要确认。`);
        } else if (!failures.length) {
          alert("所选模组已更新完成！");
        }
      },
    },
  ]);
}

function openAddonAlertsModal(alerts) {
  const html = alerts.map((a) => `
    <div class="list-item" style="flex-direction:column;align-items:flex-start;">
      <div><strong>${escapeHtml(a.addon_name)}</strong> — <span class="badge badge-warn">${escapeHtml(a.status)}</span></div>
      <div class="muted">${escapeHtml(a.message)}</div>
      <div style="display:flex;gap:6px;">
        <button class="btn-mini" onclick="openInExplorer('${escapeHtml(a.addon_id)}')">去模组页面检查</button>
        <button class="btn-mini btn-warn" onclick="aiAutofillAddon('${escapeHtml(a.addon_id)}')">尝试自行补全 (AI检查缺失字段)</button>
        <button class="btn-mini" onclick="markAddonStatus('${escapeHtml(a.addon_id)}','ignored')">无视此情况</button>
      </div>
    </div>
  `).join("");
  showModal("主模组已更新 —— 附属/翻译状态报备", html, [{ text: "关闭", onClick: closeModal }]);
}

async function updateSingleMod(modId) {
  const res = await api("/api/mods/update-selected", "POST", {
    game_id: state.activeGameId,
    mod_ids: [modId],
    save_old_version: state.dashboard.game.processing.keep_old_versions_on_update,
  });
  state.dashboard = res.dashboard;
  renderAll();
  const r = res.results?.[0];
  if (r?.ok === false) return alert(r.error);
  await refreshDownloads();
  if (r?.mode === "browser_opened") {
    alert(r.message);
  } else if (r?.addon_alerts?.length) {
    openAddonAlertsModal(r.addon_alerts);
  } else {
    alert("模组更新完成！");
  }
}

async function autoMergeAddon(addonId) {
  const res = await api("/api/addons/auto-merge", "POST", { game_id: state.activeGameId, addon_mod_id: addonId });
  state.dashboard = res.dashboard;
  renderAll();
  alert(res.reason || (res.success ? "自动合并成功！" : "未能自动匹配，已转为手动处理"));
}

async function aiAutofillAddon(addonId) {
  try {
    const res = await api("/api/addons/ai-autofill", "POST", { game_id: state.activeGameId, addon_mod_id: addonId });
    state.dashboard = res.dashboard;
    renderAll();
    if (res.missing_count === 0) {
      alert(res.message);
    } else {
      alert(`AI 已补全 ${res.filled_count} 条缺失翻译字段并保存至：${res.target_file}（已自动创建撤销快照）`);
    }
  } catch (e) {
    alert("AI 补全失败: " + e.message);
  }
}

async function markAddonStatus(addonId, status) {
  const res = await api("/api/mods/update-meta", "POST", {
    game_id: state.activeGameId,
    mod_id: addonId,
    patch: { addon_status: status },
  });
  state.dashboard = res.dashboard;
  renderAll();
}

async function disableAddonAuto(addonId, val) {
  const res = await api("/api/mods/update-meta", "POST", {
    game_id: state.activeGameId,
    mod_id: addonId,
    patch: { disable_auto_merge: val },
  });
  state.dashboard = res.dashboard;
  renderAll();
}

async function installFromPath(filePath) {
  const res = await api("/api/mods/install-local", "POST", {
    game_id: state.activeGameId,
    file_path: filePath,
  });
  state.dashboard = res.dashboard;
  renderAll();
  alert("已安装并归档！");
}

// =========================================================================
// 新增游戏 & 全局设置 / AI 预设弹窗
// =========================================================================
function openNewGameModal() {
  const tplOpts = Object.entries(state.templates)
    .map(([k, v]) => `<option value="${k}">${escapeHtml(v.name)}</option>`)
    .join("");
  showModal("新增游戏配置", `
    <div class="form-row"><label>选择游戏预设模板</label><select id="ng_tpl" class="select-input">${tplOpts}</select></div>
    <div class="form-row"><label>游戏显示名称</label><input id="ng_name" class="text-input" placeholder="如：针影裁梦 / 星露谷物语" /></div>
    <div class="form-row"><label>Nexus 域名 (可选，如 stardewvalley / baldursgate3)</label><input id="ng_domain" class="text-input" /></div>
    <div class="form-row"><label>Steam App ID (可选)</label><input id="ng_steam" class="text-input" /></div>
    <div class="form-row"><label>游戏 Mod 文件夹路径 *</label><div class="inline-row"><input id="ng_mods" class="text-input" /><button class="btn-mini" onclick="pickPath(this,'folder','ng_mods','选择游戏 Mod 文件夹')">浏览</button></div></div>
    <div class="form-row"><label>下载监听目录（留空沿用全局设置）</label><div class="inline-row"><input id="ng_watch" class="text-input"><button class="btn-mini" onclick="pickPath(this,'folder','ng_watch')">浏览</button></div></div>
    ${launchFields("ng")}
    <div class="form-row"><label>游戏主程序 .exe (用于启动与识别版本)</label><div class="inline-row"><input id="ng_exe" class="text-input" /><button class="btn-mini" onclick="pickPath(this,'file','ng_exe','选择游戏主程序')">浏览</button></div></div>
  `, [
    { text: "取消", onClick: closeModal },
    {
      text: "创建并切换",
      cls: "btn-primary",
      onClick: async () => {
        const mods = document.getElementById("ng_mods");
        if (!mods.value.trim()) {
          mods.focus();
          throw new Error("请先选择或填写游戏 Mod 文件夹路径。");
        }
        const tplKey = document.getElementById("ng_tpl").value;
        const tpl = state.templates[tplKey] || {};
        const payload = {
          ...tpl,
          ...readLaunchFields("ng"),
          downloads_watch_dir: document.getElementById("ng_watch").value.trim(),
          name: document.getElementById("ng_name").value.trim() || (tplKey === "custom_steam" ? "新游戏" : tpl.name),
          nexus_domain: document.getElementById("ng_domain").value.trim() || tpl.nexus_domain || "",
          steam_app_id: document.getElementById("ng_steam").value.trim() || tpl.steam_app_id || "",
          mods_dir: document.getElementById("ng_mods").value.trim(),
          executable_path: document.getElementById("ng_exe").value.trim(),
        };
        const res = await api("/api/games/upsert", "POST", payload);
        closeModal();
        await reloadDashboard(res.game.id);
      },
    },
  ]);
  setTimeout(() => {
    const sel = document.getElementById("ng_tpl");
    if (!sel) return;
    updateLaunchFields("ng");
    const syncTpl = () => {
      const t = state.templates[sel.value] || {};
      document.getElementById("ng_name").value = sel.value === "custom_steam" ? "" : (t.name || "");
      document.getElementById("ng_domain").value = t.nexus_domain || "";
      document.getElementById("ng_steam").value = t.steam_app_id || "";
    };
    sel.onchange = syncTpl;
    syncTpl();
  }, 0);
}

function openGlobalSettingsModal() {
  // Keep native masking on browsers without Chromium's text-security support.
  const secretType = window.CSS?.supports("-webkit-text-security", "disc") ? "text" : "password";
  const gc = structuredClone(state.globalConfig);
  let presets = JSON.parse(JSON.stringify(gc.ai_presets || []));

  const renderPresetsEditor = () => {
    const container = document.getElementById("aiPresetsListEditor");
    if (!container) return;
    container.innerHTML = presets.map((p, idx) => `
      <div class="card" style="background:var(--panel-2);">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <label><input type="radio" name="active_ai_radio" ${p.id === gc.active_ai_preset_id ? "checked" : ""} onchange="window._setActiveAiId('${escapeHtml(p.id)}')" /> 设为当前启用预设</label>
          <button class="btn-mini btn-danger" onclick="window._delAiPreset(${idx})">删除</button>
        </div>
        <div class="inline-row">
          <input class="text-input" placeholder="预设名称" value="${escapeHtml(p.name)}" onchange="window._editAi(${idx},'name',this.value)" />
          <select class="select-input" onchange="window._editAi(${idx},'provider',this.value)">
            <option value="anthropic" ${p.provider==="anthropic"?"selected":""}>Anthropic 官方 SDK</option>
            <option value="openai_compatible" ${p.provider==="openai_compatible"?"selected":""}>OpenAI 兼容多厂商</option>
          </select>
        </div>
        <div class="inline-row">
          <input class="text-input" placeholder="Base URL" value="${escapeHtml(p.base_url)}" onchange="window._editAi(${idx},'base_url',this.value)" />
          <input class="text-input" placeholder="Model ID（如 claude-opus-5-5 / gpt-4o / deepseek-chat）" value="${escapeHtml(p.model)}" onchange="window._editAi(${idx},'model',this.value)" />
        </div>
        <input class="text-input" type="${secretType}" autocomplete="off" spellcheck="false" autocorrect="off" autocapitalize="none" data-api-secret placeholder="API Key（Anthropic 若本机已 ant auth login 可留空）" value="${escapeHtml(p.api_key)}" onchange="window._editAi(${idx},'api_key',this.value)" />
      </div>
    `).join("");
  };

  window._setActiveAiId = (id) => { gc.active_ai_preset_id = id; };
  window._editAi = (idx, k, v) => { presets[idx][k] = v; };
  window._delAiPreset = (idx) => { presets.splice(idx, 1); renderPresetsEditor(); };
  window._addAiPreset = (provider) => {
    const id = "ai_" + Date.now().toString(36);
    presets.push({ id, name: "新 AI 预设", provider: "openai_compatible", base_url: "https://api.openai.com/v1", api_key: "", model: "gpt-4o", max_tokens: 8192, temperature: 0.2, enable_thinking: true, effort: "high" });
    const added = presets.at(-1);
    if (provider === "anthropic") Object.assign(added, {name:"Anthropic 官方",provider,base_url:"",model:"claude-opus-5-5"});
    if (provider === "openai") added.name = "OpenAI 官方";
    gc.active_ai_preset_id = id;
    renderPresetsEditor();
  };

  showModal("全局设置 & 外部 AI API 预设", `
    <div class="form-row"><label>管理器数据目录（存放各游戏独立配置与快照）</label><div class="inline-row"><input id="gl_data" class="text-input" value="${escapeHtml(gc.manager_data_dir)}" /><button class="btn-mini" onclick="pickPath(this,'folder','gl_data')">浏览</button></div></div>
    <div class="form-row"><label>默认下载监听文件夹（游戏可单独设置，仅匹配待下载任务）</label><div class="inline-row"><input id="gl_dl" class="text-input" value="${escapeHtml(gc.downloads_watch_dir)}" /><button class="btn-mini" onclick="pickPath(this,'folder','gl_dl')">浏览</button></div></div>
    <div class="form-row"><label>Nexus Personal API Key（在 Nexus 个人中心生成，供版本检查及下载）</label>
      <div class="inline-row">
        <input id="gl_nexus" type="${secretType}" autocomplete="off" spellcheck="false" autocorrect="off" autocapitalize="none" data-api-secret class="text-input" value="${escapeHtml(gc.nexus_api_key)}" />
        <button class="btn-mini" onclick="testNexusKey()">验证 Key</button>
      </div>
    </div>
    <div class="inline-row">
      <input id="gl_7z" class="text-input" placeholder="7z.exe 路径" value="${escapeHtml(gc.seven_zip_path)}" />
      <input id="gl_winrar" class="text-input" placeholder="WinRAR.exe 路径" value="${escapeHtml(gc.winrar_path)}" />
    </div>
    <label><input type="checkbox" id="gl_startup_upd" ${gc.check_updates_on_startup ? "checked" : ""} /> 打开管理器时自动检查 Mod 更新并弹出选单</label>
    <hr class="sep" />
    <div style="display:flex;justify-content:space-between;align-items:center;">
      <strong>外部 AI API 预设（不绑定单一厂商）</strong>
      <button class="btn-mini btn-primary" onclick="window._addAiPreset()">+ 添加 AI 预设</button>
    </div>
    <div class="inline-row"><button class="btn-mini" onclick="window._addAiPreset('openai')">+ OpenAI 官方</button><button class="btn-mini" onclick="window._addAiPreset('anthropic')">+ Anthropic 官方</button></div>
    <div class="muted" style="overflow-wrap:anywhere">OpenAI 官方接口 https://api.openai.com/v1<br>Anthropic 官方使用 SDK 默认地址，Base URL 留空。请按账号填写可用的模型 ID。</div>
    <div id="aiPresetsListEditor" style="display:flex;flex-direction:column;gap:8px;"></div>
  `, [
    { text: "取消", onClick: closeModal },
    {
      text: "保存全局设置",
      cls: "btn-primary",
      onClick: async () => {
        const res = await api("/api/global-config", "POST", {
          manager_data_dir: document.getElementById("gl_data").value,
          downloads_watch_dir: document.getElementById("gl_dl").value,
          nexus_api_key: document.getElementById("gl_nexus").value,
          seven_zip_path: document.getElementById("gl_7z").value,
          winrar_path: document.getElementById("gl_winrar").value,
          check_updates_on_startup: document.getElementById("gl_startup_upd").checked,
          active_ai_preset_id: gc.active_ai_preset_id,
          ai_presets: presets,
        });
        state.globalConfig = res.global_config;
        closeModal();
        updateAiPresetHeader();
      },
    },
  ]);
  renderPresetsEditor();
}

async function testNexusKey() {
  await api("/api/global-config", "POST", { nexus_api_key: document.getElementById("gl_nexus").value });
  const r = await api("/api/nexus/validate-key", "POST", {});
  alert(r.ok ? `验证成功！账号: ${r.name} | 高级会员(直链下载): ${r.is_premium ? "是" : "否（将使用网页自动打开+目录捕获）"}` : `验证失败: ${r.error}`);
}

// =========================================================================
// 其它全局绑定（文件夹操作、预设、依赖、撤销、AI 聊天）
// =========================================================================
async function renameSubfolder(oldPath) {
  const newName = prompt(`将子文件夹 "${oldPath}" 重命名或移动路径为：`, oldPath);
  if (!newName || newName === oldPath) return;
  const res = await api("/api/folders/manage", "POST", {
    game_id: state.activeGameId,
    action: "rename",
    folder_path: oldPath,
    new_name_or_dest: newName,
  });
  state.dashboard = res.dashboard;
  renderAll();
}

async function deleteSubfolder(path) {
  if (!confirm(`确认删除子文件夹 "${path}" 吗？（已自动快照备份，可在撤销页恢复）`)) return;
  const res = await api("/api/folders/manage", "POST", {
    game_id: state.activeGameId,
    action: "delete",
    folder_path: path,
  });
  state.dashboard = res.dashboard;
  renderAll();
}

async function removeDependency(idx) {
  const deps = [...(state.dashboard.dependencies || [])];
  deps.splice(idx, 1);
  const res = await api("/api/relations/save", "POST", { game_id: state.activeGameId, dependencies: deps });
  state.dashboard = res.dashboard;
  renderAll();
}

async function removeGroup(idx) {
  const grps = [...(state.dashboard.groups || [])];
  grps.splice(idx, 1);
  const res = await api("/api/relations/save", "POST", { game_id: state.activeGameId, groups: grps });
  state.dashboard = res.dashboard;
  renderAll();
}

async function enableGroupMods(idx, enable) {
  const grp = state.dashboard.groups[idx];
  for (const mid of grp.mod_ids || []) {
    await api("/api/mods/toggle", "POST", { game_id: state.activeGameId, mod_id: mid, enable, cascade_deps: true });
  }
  reloadDashboard();
}

async function applyPreset(presetId) {
  const res = await api("/api/presets/apply", "POST", { game_id: state.activeGameId, preset_id: presetId });
  state.dashboard = res.dashboard;
  renderAll();
  alert(`已应用预设《${res.preset}》！`);
}

function editPresetModal(presetId) {
  const preset = (state.dashboard.presets || []).find((p) => p.id === presetId);
  const mods = state.dashboard.mods || [];
  if (!preset) return;
  const itemMap = Object.fromEntries((preset.items || []).map((i) => [i.mod_id, i]));

  const modRows = mods.map((m) => {
    const it = itemMap[m.id] || { enabled: m.enabled, pinned_version: "latest" };
    const verOpts = [`<option value="latest" ${it.pinned_version==="latest"?"selected":""}>默认最新</option>`]
      .concat((m.versions || []).map((v) => `<option value="${escapeHtml(v.version)}" ${it.pinned_version===v.version?"selected":""}>${escapeHtml(v.version)}</option>`))
      .join("");
    return `
      <div class="list-item">
        <label style="display:flex;align-items:center;gap:6px;">
          <input type="checkbox" class="pr-mod-chk" data-mid="${escapeHtml(m.id)}" ${it.enabled ? "checked" : ""} />
          <span>${escapeHtml(m.display_name)}</span>
        </label>
        <select class="select-input pr-mod-ver" data-mid="${escapeHtml(m.id)}">${verOpts}</select>
      </div>
    `;
  }).join("");

  showModal(`配置预设：${preset.name}`, `
    <div class="form-row"><label>预设名称</label><input id="pr_name" class="text-input" value="${escapeHtml(preset.name)}" /></div>
    <div class="inline-row">
      <div class="form-row" style="flex:1"><label>目标游戏本体版本</label><input id="pr_gver" class="text-input" value="${escapeHtml(preset.target_game_version)}" /></div>
      <div class="form-row" style="flex:1"><label>Mod API 类型</label><input id="pr_api" class="text-input" value="${escapeHtml(preset.mod_api_type)}" /></div>
      <div class="form-row" style="flex:1"><label>Mod API 版本</label><input id="pr_apiver" class="text-input" value="${escapeHtml(preset.mod_api_version)}" /></div>
    </div>
    <div class="form-row"><label>启动项覆盖</label><input id="pr_args" class="text-input" value="${escapeHtml(preset.launch_args_override)}" /></div>
    <div class="list-box" style="max-height:300px;overflow-y:auto;">${modRows}</div>
  `, [
    { text: "取消", onClick: closeModal },
    {
      text: "保存预设",
      cls: "btn-primary",
      onClick: async () => {
        const items = [];
        document.querySelectorAll(".pr-mod-chk").forEach((c) => {
          const mid = c.getAttribute("data-mid");
          const verSel = document.querySelector(`.pr-mod-ver[data-mid="${mid}"]`);
          items.push({ mod_id: mid, enabled: c.checked, pinned_version: verSel ? verSel.value : "latest" });
        });
        const res = await api("/api/presets/save", "POST", {
          game_id: state.activeGameId,
          preset: {
            ...preset,
            name: document.getElementById("pr_name").value,
            target_game_version: document.getElementById("pr_gver").value,
            mod_api_type: document.getElementById("pr_api").value,
            mod_api_version: document.getElementById("pr_apiver").value,
            launch_args_override: document.getElementById("pr_args").value,
            items,
          },
        });
        state.dashboard = res.dashboard;
        closeModal();
        renderAll();
      },
    },
  ]);
}

document.addEventListener("DOMContentLoaded", () => {
  // 导航页签
  document.querySelectorAll(".nav-tab").forEach((btn) => {
    btn.onclick = () => {
      document.querySelectorAll(".nav-tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-view").forEach((v) => v.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById("tab-" + btn.getAttribute("data-tab")).classList.add("active");
    };
  });

  document.getElementById("modalCloseBtn").onclick = closeModal;
  document.getElementById("gameSelect").onchange = (e) => {
    state.selectedModIds.clear();
    state.currentFolderFilter = "__all__";
    reloadDashboard(e.target.value);
  };
  document.getElementById("btnNewGame").onclick = openNewGameModal;
  document.getElementById("btnGlobalSettings").onclick = openGlobalSettingsModal;

  document.getElementById("modSearchInput").oninput = renderModsTable;
  document.getElementById("modFilterSelect").onchange = renderModsTable;
  document.getElementById("checkAllMods").onchange = (e) => {
    document.querySelectorAll(".mod-row-check").forEach((cb) => {
      cb.checked = e.target.checked;
      const id = cb.getAttribute("data-id");
      if (cb.checked) state.selectedModIds.add(id);
      else state.selectedModIds.delete(id);
    });
    document.getElementById("selectedCount").textContent = state.selectedModIds.size;
  };

  document.getElementById("btnScanMods").onclick = async () => {
    if (!state.activeGameId) return;
    const res = await api("/api/mods/scan", "POST", { game_id: state.activeGameId, verify_online: true });
    state.dashboard = res.dashboard;
    renderAll();
    alert(`扫描完成！共识别 ${res.total_scanned} 个条目，新增 ${res.added} 个，已在线验证 Nexus 页面 ${res.verified_pages} 个。`);
  };

  document.getElementById("btnResetRedownload").onclick = async () => {
    if (!state.activeGameId) return;
    const ids = state.selectedModIds.size > 0 ? Array.from(state.selectedModIds) : null;
    if (!confirm(`确定要识别 ${ids ? ids.length + " 个选中" : "全部有尾号的"} 模组尾号后，备份后重新下载整理吗？（可在撤销页恢复）`)) return;
    const res = await api("/api/mods/reset-redownload", "POST", { game_id: state.activeGameId, mod_ids: ids });
    state.dashboard = res.dashboard;
    renderAll();
    alert(`已创建备份快照 (${res.operation_id}) 并触发重下流程，共处理 ${res.results.length} 个模组！`);
  };

  document.getElementById("btnAcquire").onclick = () => openAcquire();
  document.getElementById("btnRegister").onclick = () => openAcquire("", true);
  document.getElementById("btnInstallLocal").onclick = async () => {
    if (!state.activeGameId) return;
    const pick = await api("/api/pick-file?title=" + encodeURIComponent("选择要安装的 Mod 压缩包或文件"));
    if (!pick.path) return;
    await installFromPath(pick.path);
  };

  document.getElementById("btnApplyNaming").onclick = async () => {
    const res = await api("/api/mods/apply-naming", "POST", { game_id: state.activeGameId });
    state.dashboard = res.dashboard;
    renderAll();
    alert(`已按当前游戏命名偏好刷新 ${res.updated_count} 个模组名称。`);
  };

  document.getElementById("btnCheckUpdates").onclick = async () => {
    if (!state.activeGameId) return;
    const res = await api("/api/mods/check-updates", "POST", { game_id: state.activeGameId });
    state.dashboard = res.dashboard;
    renderAll();
    if (res.updatable.length > 0) openUpdateMenuModal(res.updatable);
    else alert("当前游戏所有已追踪模组均为最新版本！");
  };

  document.getElementById("btnSteamDirect").onclick = async () => {
    if (!state.activeGameId) return;
    await runButton(document.getElementById("btnSteamDirect"), "请求 Steam…", () =>
      api("/api/game/launch", "POST", { game_id: state.activeGameId, via_steam: true }));
  };
  document.getElementById("btnLaunchGame").onclick = async () => {
    if (!state.activeGameId) return;
    await runButton(document.getElementById("btnLaunchGame"), "启动中…", () => api("/api/game/launch", "POST", { game_id: state.activeGameId }));
  };

  document.getElementById("btnNewFolder").onclick = async () => {
    const name = prompt("输入要在当前游戏 Mod 目录下新建的子文件夹名称（支持多级如 NPC/美化）：");
    if (!name) return;
    const res = await api("/api/folders/manage", "POST", { game_id: state.activeGameId, action: "create", folder_path: name });
    state.dashboard = res.dashboard;
    renderAll();
  };

  document.getElementById("btnBatchMove").onclick = async () => {
    if (state.selectedModIds.size === 0) return;
    const dest = document.getElementById("batchMoveTarget").value;
    const res = await api("/api/folders/manage", "POST", {
      game_id: state.activeGameId,
      action: "move_mods",
      new_name_or_dest: dest,
      mod_ids: Array.from(state.selectedModIds),
    });
    state.dashboard = res.dashboard;
    renderAll();
  };

  document.getElementById("btnAddDep").onclick = async () => {
    const src = document.getElementById("depSourceSelect").value;
    const tgt = document.getElementById("depTargetSelect").value;
    const note = document.getElementById("depNoteInput").value;
    if (!src || !tgt || src === tgt) return alert("请选择两个不同的模组");
    const deps = [...(state.dashboard.dependencies || []), { source_mod_id: src, target_mod_id: tgt, note }];
    const res = await api("/api/relations/save", "POST", { game_id: state.activeGameId, dependencies: deps });
    state.dashboard = res.dashboard;
    renderAll();
  };

  document.getElementById("btnSaveGroup").onclick = async () => {
    const name = document.getElementById("groupNameInput").value.trim();
    const sel = document.getElementById("groupModsSelect");
    const mod_ids = Array.from(sel.selectedOptions).map((o) => o.value);
    if (!name || mod_ids.length === 0) return alert("请填写组名并至少选择一个模组");
    const groups = [...(state.dashboard.groups || []), { name, mod_ids }];
    const res = await api("/api/relations/save", "POST", { game_id: state.activeGameId, groups });
    state.dashboard = res.dashboard;
    document.getElementById("groupNameInput").value = "";
    renderAll();
  };

  document.getElementById("btnCreatePresetFromCurrent").onclick = async () => {
    const g = state.dashboard.game;
    const name = prompt("为当前模组列表与版本状态命名新预设：", `预设 (${g.detected_game_version || "当前"})`);
    if (!name) return;
    const items = (state.dashboard.mods || []).map((m) => ({
      mod_id: m.id,
      enabled: m.enabled,
      pinned_version: m.current_version || "latest",
    }));
    const res = await api("/api/presets/save", "POST", {
      game_id: state.activeGameId,
      preset: {
        name,
        target_game_version: g.detected_game_version,
        mod_api_type: g.mod_api_type,
        mod_api_version: g.mod_api_version,
        launch_args_override: g.launch_args,
        items,
      },
    });
    state.dashboard = res.dashboard;
    renderAll();
  };

  document.getElementById("btnSaveGameSettings").onclick = async () => {
    const g = state.dashboard.game;
    const customExt = document.getElementById("gs_custom_ext").value
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    const payload = {
      ...g,
      name: document.getElementById("gs_name").value,
      nexus_domain: document.getElementById("gs_domain").value,
      steam_app_id: document.getElementById("gs_steam_id").value,
      downloads_watch_dir: document.getElementById("gs_watch").value.trim(),
      mods_dir: document.getElementById("gs_mods_dir").value,
      executable_path: document.getElementById("gs_exe").value,
      version_detect_file: document.getElementById("gs_ver_file").value,
      mod_api_type: document.getElementById("gs_api_type").value,
      mod_api_version: document.getElementById("gs_api_ver").value,
      ...readLaunchFields("gs"),
      processing: {
        ...g.processing,
        extract_archive: document.getElementById("gs_extract").checked,
        extract_nested: document.getElementById("gs_nested").checked,
        keep_old_versions_on_update: document.getElementById("gs_keep_old").checked,
        preserve_user_subfolders: document.getElementById("gs_preserve_sub").checked,
        extractor_tool: document.getElementById("gs_extractor").value,
        target_format: document.getElementById("gs_target_fmt").value,
        custom_target_extensions: customExt,
        naming_preference: document.getElementById("gs_naming_pref").value,
        include_version_in_name: document.getElementById("gs_inc_ver").checked,
        include_author_in_name: document.getElementById("gs_inc_author").checked,
      },
    };
    const res = await api("/api/games/upsert", "POST", payload);
    state.dashboard = res.dashboard;
    renderAll();
    alert("当前游戏独立设置已保存！");
  };

  document.getElementById("btnUndoSelected").onclick = async () => {
    const ids = Array.from(document.querySelectorAll(".undo-check:checked")).map((c) => c.value);
    if (ids.length === 0) return alert("请先勾选要撤销的操作记录");
    const res = await api("/api/operations/undo", "POST", { game_id: state.activeGameId, operation_ids: ids });
    state.dashboard = res.dashboard;
    renderAll();
    alert((res.logs || []).join("\n") || "撤销完成！");
  };

  // AI 排障工作流
  const sendAi = async (queryText) => {
    const q = (queryText ?? document.getElementById("aiQueryInput").value).trim();
    if (!q) return;
    const box = document.getElementById("aiMessages");
    const userDiv = document.createElement("div");
    userDiv.className = "ai-msg user";
    userDiv.textContent = q;
    box.appendChild(userDiv);
    document.getElementById("aiQueryInput").value = "";

    const botDiv = document.createElement("div");
    botDiv.className = "ai-msg assistant";
    botDiv.textContent = "AI Agent 正在调用工具检视模组、ReadMe 与依赖，请稍候...";
    box.appendChild(botDiv);
    box.scrollTop = box.scrollHeight;

    try {
      const res = await api("/api/ai/run", "POST", {
        game_id: state.activeGameId,
        query: q,
        history: state.aiHistory,
      });
      const toolsNote = (res.tool_logs || []).length
        ? `<div class="ai-tools-note">已调用工具：${escapeHtml(res.tool_logs.join(" | "))}</div>`
        : "";
      botDiv.innerHTML = toolsNote + escapeHtml(res.reply || "(无回复)");
      state.aiHistory.push({ role: "user", content: q });
      state.aiHistory.push({ role: "assistant", content: res.reply || "" });
    } catch (e) {
      botDiv.textContent = "调用失败: " + e.message;
    }
    box.scrollTop = box.scrollHeight;
  };

  document.getElementById("btnSendAi").onclick = () => sendAi();
  document.querySelectorAll("[data-ai-prompt]").forEach((b) => {
    b.onclick = () => sendAi(b.getAttribute("data-ai-prompt"));
  });

  setInterval(() => refreshDownloads().catch(err => {
    document.getElementById("watcherFeed").textContent = err.message;
  }), 3500);
  bootstrap().catch((err) => alert("初始化失败: " + err.message));
});
