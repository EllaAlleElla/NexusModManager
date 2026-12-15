async function registerMod(game, nid, rule, remove=false) {
  const result = await api("/api/mods/register","POST",{game_id:game.id,nexus_id:nid,rule,remove});
  if (state.dashboard?.game.id === game.id) {
    state.dashboard.game = result.game;
    renderRegistered();
  }
}

function renderRegistered() {
  const box = document.getElementById("registeredMods");
  const game = state.dashboard?.game;
  const ids = game?.registered_nexus_ids || [];
  box.replaceChildren();
  box.hidden = !ids.length;
  if (!ids.length) return;
  const head = document.createElement("strong");
  head.textContent = "手动登记 · 未核验本地文件";
  box.append(head);
  for (const nid of ids) {
    const rule = game.install_rules?.[nid];
    const row = document.createElement("div");
    row.className = "inline-row";
    const label = document.createElement("span");
    label.textContent = `#${nid}  ${rule?.name || ""} · ${rule?.mode === "copy" ? rule.dest : rule ? "自带安装器" : "常规安装"}`;
    row.append(label);
    for (const [title,fn] of [
      ["下载 / 安装",()=>openAcquire(nid)], ["编辑规则",()=>openAcquire(nid,true)],
      ["取消登记",()=>{if(confirm("仅取消登记，保留安装规则和文件。继续吗？")) return registerMod(game,nid,null,true);}]
    ]) {
      const b=document.createElement("button");
      b.className="btn-mini";
      b.textContent=title;
      b.onclick=()=>runButton(b,"处理中…",fn);
      row.append(b);
    }
    box.append(row);
  }
}

function openAcquire(initialId="", registering=false) {
  const game = state.dashboard?.game;
  if (!game) return alert("请先新增或选择游戏。");
  const get = id => document.getElementById(id);
  const rules = game.install_rules || {};
  const saved = Object.entries(rules).map(([id,r]) =>
    `<option value="${escapeHtml(id)}">${escapeHtml(r.name || r.dest || r.mode)}</option>`).join("");
  async function submit(action) {
    const nid = get("acId").value.trim();
    const mode = get("acMode").value;
    const strip = mode === "copy" && get("acLayout").value === "strip_one";
    const rule = mode === "normal" ? null : {mode, name:get("acName").value.trim(),
      layout:strip ? "strip_one" : "preserve",
      source:strip ? "" : get("acSource").value.trim(), dest:get("acDest").value.trim()};
    if (action === "register") {
      if (!nid) throw Error("请填写 Nexus 尾号。");
      await registerMod(game,nid,rule);
      closeModal();
      return;
    }
    const paths = action === "local" ? get("acFile").value.split(/\r?\n/).map(s=>s.trim()).filter(Boolean) : [];
    const file = paths[0] || "";
    if (paths.length > 1 && mode !== "copy") throw Error("多选文件请使用复制到指定目录。");
    const files = paths.length > 1 ? paths : null;
    if (action === "local" && !file) throw Error("请选择本地文件。");
    if (action !== "local" && !nid) throw Error("请填写 Nexus 尾号。");
    if (mode === "copy" && action !== "save" &&
        !confirm(`将「${files ? "已选的 "+files.length+" 个散文件" : strip ? "最外层文件夹内的全部内容" : rule.source || "全部内容"}」复制到 ${rule.dest}，同名文件会备份后覆盖。继续吗？`)) return;
    const result = await api("/api/mods/acquire", "POST", {game_id:game.id, nexus_id:nid, rule, file, files,
      remember:action === "save" || Boolean(nid && get("acRemember").checked), save_only:action === "save"});
    closeModal();
    if (game.id === state.activeGameId) {state.dashboard=result.dashboard;renderAll();}
    await refreshDownloads();
    alert(result.message || "安装完成");
  }
  showModal((registering ? "登记已有模组 · " : "下载与特殊安装 · ") + game.name, `
    <div id="acNotice" class="muted">仅登记尾号和安装规则，不扫描、下载或修改本地模组。安装规则供日后下载时使用。</div>
    <div id="acNetwork" class="muted">Nexus 游戏域名 · ${escapeHtml(game.nexus_domain || "请在游戏设置中填写")}<br>监听 · ${escapeHtml(game.downloads_watch_dir || state.globalConfig.downloads_watch_dir)}</div>
    <div class="form-row"><label>Nexus 尾号${registering ? "" : "（本地安装可留空）"}</label>
    <input id="acId" class="text-input" inputmode="numeric" list="savedRules" placeholder="输入数字，或选择已保存的规则"><datalist id="savedRules">${saved}</datalist></div>
    <div class="form-row"><label>安装方式</label><select class="select-input" id="acMode">
      <option value="normal">常规模组 · 使用游戏的 Mods 设置</option>
      <option value="copy">加载器或插件 · 复制到指定目录</option>
      <option value="installer">自带安装器 · 解压后打开文件夹</option></select></div>
    <div id="acSpecial">
      <input id="acName" class="text-input" placeholder="规则名称，如 BrownieHelper 或 SMAPI">
      <div id="acLayoutRow" class="form-row"><label for="acLayout">解压后的目录结构</label>
        <select class="select-input" id="acLayout">
          <option value="preserve">保留目录结构 · 可指定包内路径</option>
          <option value="strip_one">自动去掉最外层文件夹 · 复制里面的全部内容</option>
        </select>
        <div class="muted" id="acLayoutHint">适用于 Yuuma's Dressmaker Mod Loader 等单层套包。只去掉一层，内部文件和子目录原样保留。若顶层已有多个项目，安装会停止。</div>
      </div>
      <div id="acSourceRow" class="form-row"><label>包内目录或单个文件（留空保留整个包的结构）</label>
      <input class="text-input" id="acSource" placeholder="例如 BepInEx/plugins 或 BrownieHelper.dll"></div>
      <div id="acCopy"><div class="inline-row"><input class="text-input" id="acDest" placeholder="目标文件夹">
      <button class="btn-mini" onclick="pickPath(this,'folder','acDest','选择安装位置')">浏览</button></div>
      <div class="inline-row"><button class="btn-mini" id="acRoot">游戏根目录</button><button class="btn-mini" id="acPlugins">BepInEx / plugins</button></div></div>
      <div class="muted">复制目录内的内容，保留子目录。安装器需手动运行。特殊安装记录见操作历史，不参与常规 Mods 启停。</div>
    </div>
    <div id="acLocal"><label><input id="acRemember" type="checkbox" checked> 按当前游戏和尾号保存方式（选常规则清除特殊规则）</label>
    <hr class="sep"><div class="inline-row">
      <textarea id="acFile" class="text-input" rows="2" placeholder="本地路径，每行一个"></textarea>
      <button class="btn-mini" id="acBrowse">选择文件</button>
      <button class="btn-mini" id="acFolder">选择文件夹</button>
    </div>
    <div id="acLocalHelp" class="muted">文件夹按目录结构选项复制，可保留文件夹本身或只复制里面的内容。多选散文件时直接复制所选文件，忽略包内路径和外层目录规则。已就位的模组请直接登记。</div></div>
    `, registering ? [{text:"取消",onClick:closeModal},{text:"保存登记",cls:"btn-primary",onClick:()=>submit("register")}] :
    [{text:"取消",onClick:closeModal},{text:"仅保存规则",onClick:()=>submit("save")},
      {text:"安装本地文件",onClick:()=>submit("local")},{text:"按尾号下载",cls:"btn-primary",onClick:()=>submit("download")}]);
  get("acLocal").hidden = registering;
  get("acNetwork").hidden = registering;
  get("acNotice").hidden = !registering;
  for (const id of ["acBrowse","acFolder"]) {
    const btn = get(id);
    btn.onclick = () => runButton(btn,"选择中…",async()=>{
      const kind = id==="acFolder" ? "folder" : get("acMode").value==="copy" ? "files" : "file";
      const result = await api("/api/pick-"+kind);
      const chosen = result.paths || (result.path ? [result.path] : []);
      if (chosen.length && btn.isConnected) {
        get("acFile").value = chosen.join("\n");
      }
    });
  }
  const update = () => {
    const copy = get("acMode").value==="copy";
    get("acFolder").hidden = !copy;
    get("acLocalHelp").hidden = !copy;
    get("acBrowse").textContent = copy ? "选择文件（可多选）" : "选择文件";
    get("acSpecial").hidden = get("acMode").value === "normal";
    get("acCopy").hidden = get("acMode").value !== "copy";
    const strip = !get("acCopy").hidden && get("acLayout").value === "strip_one";
    get("acLayoutRow").hidden = get("acCopy").hidden;
    get("acLayoutHint").hidden = !strip;
    get("acSourceRow").hidden = strip;
  };
  get("acLayout").onchange = update;
  get("acMode").onchange = update;
  get("acId").oninput = () => {
    const r = rules[get("acId").value.trim()];
    if (r || get("acId").dataset.loaded) {
      get("acMode").value = r?.mode || "normal";
      get("acLayout").value = r?.layout || "preserve";
      get("acName").value = r?.name || "";
      get("acSource").value = r?.source || "";
      get("acDest").value = r?.dest || "";
      get("acId").dataset.loaded = r ? "1" : "";
      update();
    }
  };
  function setDest(suffix) {
    const exe = (game.executable_path || "").replaceAll("\\","/");
    if (!exe.includes("/")) return alert("请先设置游戏主程序路径，或手动浏览目标目录。");
    get("acDest").value = exe.slice(0,exe.lastIndexOf("/")) + suffix;
  }
  get("acRoot").onclick = () => setDest("");
  get("acPlugins").onclick = () => setDest("/BepInEx/plugins");
  get("acId").value = initialId;
  if (initialId) get("acId").oninput();
  if (initialId && registering) get("acId").readOnly = true;
  update();
}

let lastRevision = 0;
async function refreshDownloads() {
  const data = await api("/api/watcher/events");
  renderWatcherEvents(data.events);
  const box = document.getElementById("pendingDownloads");
  box.replaceChildren();
  for (const job of data.pending) {
    const card = document.createElement("div");
    card.className = "watcher-entry";
    card.textContent = job.label + " · " + (job.busy ? "处理中" : job.error || (job.file ? "待确认 · "+job.file : "等待下载 · "+job.folder));
    box.append(card);
    if (job.busy) continue;
    const controls = document.createElement("div");
    card.append(controls);
    function button(label, action) {
      const b = document.createElement("button");
      b.className = "btn-mini";
      b.textContent = label;
      b.onclick = () => runButton(b, "处理中…", async () => {
        const payload = {token:job.token, cancel:action==="cancel", expected:job.file};
        if (action==="browse") {
          payload.file = (await api("/api/pick-file")).path;
          if (!payload.file) return;
        }
        if (!payload.cancel && !confirm(`请核对文件来源和目标游戏。\n${job.label}\n${payload.file || job.file}\n确认安装？`)) return;
        await api("/api/watcher/action","POST",payload);
        await refreshDownloads();
      });
      controls.append(b);
    }
    if (job.file) button("确认安装","confirm");
    button("指定文件","browse");
    button("取消","cancel");
  }
  if (data.revision !== lastRevision && state.activeGameId) {
    const id = state.activeGameId;
    const next = await api("/api/games/dashboard?game_id=" + encodeURIComponent(id));
    if (id !== state.activeGameId) return;
    state.dashboard = next;
    renderFolderTree(); renderModsTable(); renderAddonCards(); renderOperationsTab();
    lastRevision = data.revision;
  }
}
