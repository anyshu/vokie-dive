"""Built-in lightweight Web UI for VLM Brain & Voice Engine configuration."""

SETTINGS_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Vokie Dive · VLM 大脑与语音设置</title>
<style>
  :root {
    --bg: #0f1115;
    --panel: #171a21;
    --panel-2: #1e222b;
    --border: #2a303c;
    --text: #e6ebf5;
    --muted: #8b95a7;
    --accent: #4c8dff;
    --accent-hover: #3b7cf0;
    --green: #34d399;
    --red: #f87171;
    --amber: #fbbf24;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }
  .wrap {
    max-width: 920px;
    margin: 28px auto 60px;
    padding: 0 20px;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    margin-bottom: 20px;
  }
  header h1 {
    margin: 0;
    font-size: 20px;
    font-weight: 600;
  }
  .badge {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 999px;
    background: var(--panel-2);
    border: 1px solid var(--border);
    font-size: 12px;
    color: var(--muted);
  }
  .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--green);
  }
  .dot.warn { background: var(--amber); }
  .grid {
    display: grid;
    grid-template-columns: 300px 1fr;
    gap: 16px;
  }
  @media (max-width: 760px) {
    .grid { grid-template-columns: 1fr; }
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
  }
  .card h2 {
    margin: 0 0 12px;
    font-size: 14px;
    font-weight: 600;
    color: var(--text);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .profile-list {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .profile-item {
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 12px;
    cursor: pointer;
    transition: border-color .15s, background .15s;
  }
  .profile-item:hover { border-color: #3f4a5d; }
  .profile-item.active {
    border-color: var(--accent);
    background: rgba(76, 141, 255, 0.10);
  }
  .profile-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .profile-name {
    font-size: 13px;
    font-weight: 600;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .tag {
    font-size: 11px;
    padding: 1px 7px;
    border-radius: 6px;
    background: rgba(255,255,255,0.06);
    color: var(--muted);
    flex-shrink: 0;
  }
  .tag.active-tag {
    background: rgba(52, 211, 153, 0.16);
    color: var(--green);
  }
  .profile-sub {
    margin-top: 4px;
    font-size: 11px;
    color: var(--muted);
    word-break: break-all;
  }
  .profile-actions {
    margin-top: 8px;
    display: flex;
    gap: 6px;
  }
  .field {
    margin-bottom: 12px;
  }
  .field label {
    display: block;
    font-size: 12px;
    color: var(--muted);
    margin-bottom: 5px;
  }
  input, select {
    width: 100%;
    padding: 9px 11px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--panel-2);
    color: var(--text);
    font-size: 13px;
    outline: none;
  }
  input:focus, select:focus {
    border-color: var(--accent);
  }
  .row-2 {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 10px;
  }
  .btns {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-top: 14px;
  }
  button {
    border: 1px solid var(--border);
    background: var(--panel-2);
    color: var(--text);
    padding: 8px 14px;
    border-radius: 8px;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    transition: background .15s, border-color .15s;
  }
  button:hover { background: #262c38; }
  button.primary {
    background: var(--accent);
    border-color: var(--accent);
    color: #fff;
  }
  button.primary:hover { background: var(--accent-hover); }
  button.sm {
    padding: 4px 9px;
    font-size: 11px;
  }
  button.danger {
    color: var(--red);
  }
  button:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }
  .status-box {
    margin-top: 12px;
    padding: 10px 12px;
    border-radius: 8px;
    font-size: 12px;
    display: none;
    border: 1px solid var(--border);
    background: var(--panel-2);
  }
  .status-box.ok {
    display: block;
    border-color: rgba(52, 211, 153, 0.45);
    color: var(--green);
  }
  .status-box.err {
    display: block;
    border-color: rgba(248, 113, 113, 0.45);
    color: var(--red);
  }
  .chips {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-top: 8px;
  }
  .chip {
    padding: 3px 9px;
    border-radius: 999px;
    font-size: 11px;
    background: rgba(76, 141, 255, 0.14);
    border: 1px solid rgba(76, 141, 255, 0.35);
    color: #b7d2ff;
    cursor: pointer;
  }
  .chip:hover { background: rgba(76, 141, 255, 0.25); }
  .voice-bar {
    margin-bottom: 16px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }
  .seg {
    display: inline-flex;
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 3px;
    gap: 4px;
  }
  .seg button {
    border: none;
    background: transparent;
    padding: 6px 12px;
    font-size: 12px;
  }
  .seg button.active {
    background: var(--accent);
    color: #fff;
  }
  .hint {
    font-size: 11px;
    color: var(--muted);
    margin-top: 4px;
  }
  .direct-card {
    margin-bottom: 16px;
    border-color: rgba(76, 141, 255, 0.35);
  }
  .direct-row {
    display: flex;
    gap: 8px;
    align-items: center;
    flex-wrap: wrap;
  }
  .direct-row input {
    flex: 1;
    min-width: 240px;
  }
  .diag-box {
    margin-top: 12px;
    padding: 10px 12px;
    border-radius: 8px;
    background: var(--panel-2);
    border: 1px solid var(--border);
    font-size: 12px;
  }
  .diag-running {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
    padding-bottom: 8px;
    border-bottom: 1px solid var(--border);
  }
  .hist-list {
    margin-top: 8px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .hist-item {
    padding: 8px 10px;
    border-radius: 8px;
    background: rgba(255, 255, 255, 0.02);
    border: 1px solid var(--border);
  }
  .hist-item.failed {
    border-color: rgba(248, 113, 113, 0.45);
    background: rgba(248, 113, 113, 0.06);
  }
  .hist-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
  }
  .hist-inst {
    font-weight: 600;
    font-size: 12px;
  }
  .st-badge {
    font-size: 11px;
    padding: 1px 7px;
    border-radius: 6px;
    font-weight: 600;
  }
  .st-badge.completed {
    background: rgba(52, 211, 153, 0.16);
    color: var(--green);
  }
  .st-badge.failed {
    background: rgba(248, 113, 113, 0.18);
    color: var(--red);
  }
  .st-badge.cancelled {
    background: rgba(251, 191, 36, 0.16);
    color: var(--amber);
  }
  .hist-meta {
    margin-top: 3px;
    font-size: 11px;
    color: var(--muted);
  }
  .hist-summary {
    margin-top: 4px;
    font-size: 12px;
    word-break: break-word;
    white-space: pre-wrap;
  }
  .hist-summary.failed {
    color: var(--red);
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Vokie Dive · VLM 大脑与语音设置</h1>
    </div>
    <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
      <div class="badge" id="coreaiBadge" title="Tier-1.5 端侧 Apple Neural Engine (Gemma 4 E2B Skyfall CoreAI)">
        <span class="dot warn" id="coreaiDot"></span>
        <span id="coreaiText">CoreAI ANE: 检测中...</span>
      </div>
      <div class="badge" id="activeBadge">
        <span class="dot" id="activeDot"></span>
        <span id="activeText">加载中...</span>
      </div>
    </div>
  </header>

  <div class="card voice-bar">
    <div>
      <div style="font-size:13px;font-weight:600;">语音引擎 (ASR)</div>
      <div class="hint">实时热切换，无需重启</div>
    </div>
    <div class="seg">
      <button id="btnVokie" onclick="switchVoice('vokie')">☁️ Vokie 云端 (QUIC + JEV)</button>
      <button id="btnLocal" onclick="switchVoice('local_duplex')">⚡️ 本机全双工 (macOS 端侧)</button>
    </div>
  </div>

  <div class="card direct-card">
    <h2>
      <span>直接执行指令（输入后按回车立即执行）</span>
      <span class="hint" id="hostStatusHint" style="margin:0;"></span>
    </h2>
    <div class="direct-row">
      <input
        id="directCmdInput"
        autofocus
        placeholder="输入指令后按回车立即执行，例如：打开浏览器 / 点击回复 / 播放 YouTube 视频..."
      />
      <button class="primary" id="btnRunDirect" onclick="submitDirectCmd()">立即执行</button>
      <button class="danger" id="btnStopDirect" onclick="stopDirectCmd()">停止当前任务</button>
    </div>
    <div class="diag-box" id="directDiag">
      <div class="diag-running" id="directRunning">加载状态中...</div>
      <div class="hist-list" id="directHistory"></div>
    </div>
  </div>

  <div class="grid">
    <div class="card">
      <h2>
        <span>已保存 VLM 预设</span>
        <button class="sm" onclick="newProfile()">+ 新建</button>
      </h2>
      <div class="profile-list" id="profileList"></div>
    </div>

    <div class="card">
      <h2 id="formTitle">编辑 VLM 地址配置</h2>
      <input type="hidden" id="profileId" />

      <div class="row-2">
        <div class="field">
          <label>配置名称</label>
          <input id="profileName" placeholder="例如：公司 RTX 5090 / 云端 Qwen / 本机 Ollama" />
        </div>
        <div class="field">
          <label>后端类型</label>
          <select id="backend" onchange="onBackendChange()">
            <option value="vllm">vLLM（远端 OpenAI 兼容）</option>
            <option value="openai">OpenAI / 云端兼容 API</option>
            <option value="coreai">本机 CoreAI ANE（Gemma 4 E2B 离线）</option>
            <option value="mlx">本机 MLX（离线本地）</option>
          </select>
        </div>
      </div>

      <div id="remoteFields">
        <div class="field">
          <label>Base URL</label>
          <input id="baseUrl" placeholder="https://example.com:8000/v1 或 http://127.0.0.1:11434/v1" />
          <div class="hint">自动兼容是否带 /v1 后缀；保存后立即热生效并写入 .env</div>
        </div>

        <div class="row-2">
          <div class="field">
            <label>Model ID（留空或 auto 自动探测）</label>
            <input id="modelId" placeholder="例如：qwen4-35b-a3b / qwen2.5-vl-72b" />
          </div>
          <div class="field">
            <label>API Key（可选，留空保持不变）</label>
            <input id="apiKey" type="password" placeholder="sk-...（无需鉴权可留空）" />
            <div class="hint" id="keyHint"></div>
          </div>
        </div>
        <div class="chips" id="discoveredModels"></div>
      </div>

      <div id="coreaiNote" class="hint" style="display:none;margin-bottom:10px;">
        将优先使用 Apple Neural Engine 运行本机 Gemma 4 E2B Skyfall CoreAI（不走云端网络，复杂多步任务自动由本机 MLX 兜底）。
      </div>
      <div id="mlxNote" class="hint" style="display:none;margin-bottom:10px;">
        将直接使用本机 .models.json 中缓存的 Apple Silicon MLX 视觉模型，不走任何外部网络。
      </div>

      <div class="btns">
        <button id="btnTest" onclick="testConn()">测试连通性 & 拉取模型</button>
        <button class="primary" id="btnSave" onclick="saveAndActivate()">保存并立即生效</button>
      </div>

      <div class="status-box" id="statusBox"></div>
    </div>
  </div>
</div>

<script>
let stateData = { config: {}, profiles: [], active_id: "", voice_engine: "vokie" };

function showMsg(ok, text) {
  const box = document.getElementById("statusBox");
  box.className = "status-box " + (ok ? "ok" : "err");
  box.textContent = text;
}

function clearMsg() {
  const box = document.getElementById("statusBox");
  box.className = "status-box";
  box.textContent = "";
}

function onBackendChange() {
  const b = document.getElementById("backend").value;
  const isLocal = (b === "mlx" || b === "coreai");
  document.getElementById("remoteFields").style.display = isLocal ? "none" : "block";
  document.getElementById("coreaiNote").style.display = (b === "coreai") ? "block" : "none";
  document.getElementById("mlxNote").style.display = (b === "mlx") ? "block" : "none";
}

function renderHeader() {
  const c = stateData.config || {};
  const badge = document.getElementById("activeText");
  const dot = document.getElementById("activeDot");
  if (c.backend === "coreai") {
    badge.textContent = "本机 CoreAI ANE · Gemma 4 E2B";
    dot.className = "dot";
  } else if (c.backend === "mlx") {
    badge.textContent = "当前：本机 MLX";
    dot.className = "dot";
  } else {
    const m = c.model || c.cached_remote_model || "auto";
    badge.textContent = `当前：${c.backend} · ${m}`;
    dot.className = c.remote_in_cooldown ? "dot warn" : "dot";
  }
  document.getElementById("btnVokie").className = stateData.voice_engine === "vokie" ? "active" : "";
  document.getElementById("btnLocal").className = stateData.voice_engine === "local_duplex" ? "active" : "";
  const ca = c.coreai || {};
  const caDot = document.getElementById("coreaiDot");
  const caText = document.getElementById("coreaiText");
  if (!ca.enabled) {
    caDot.className = "dot warn";
    caText.textContent = ca.available === false ? "CoreAI ANE: 未安装模型" : "CoreAI ANE: 已禁用";
  } else if (ca.loaded) {
    caDot.className = "dot";
    caText.textContent = `CoreAI ANE: 已就绪 (${ca.load_ms || 0} ms)`;
  } else if (ca.available) {
    caDot.className = "dot";
    caText.textContent = "CoreAI ANE: 可用（懒加载）";
  } else {
    caDot.className = "dot warn";
    caText.textContent = "CoreAI ANE: 缺失运行时";
  }
}

function renderProfiles() {
  const list = document.getElementById("profileList");
  list.innerHTML = "";
  const curId = stateData.active_id;
  for (const p of stateData.profiles || []) {
    const isActive = p.id === curId;
    const div = document.createElement("div");
    div.className = "profile-item" + (isActive ? " active" : "");
    div.onclick = () => fillForm(p);

    const sub = p.backend === "coreai"
      ? "本机离线 CoreAI ANE"
      : (p.backend === "mlx" ? "本机离线 MLX" : `${p.url || "(未填URL)"} · ${p.model || "auto"}`);
    const isProtected = (p.id === "local-mlx" || p.id === "local-coreai");
    div.innerHTML = `
      <div class="profile-top">
        <div class="profile-name">${escapeHtml(p.name)}</div>
        <span class="tag ${isActive ? "active-tag" : ""}">${isActive ? "使用中" : escapeHtml(p.backend)}</span>
      </div>
      <div class="profile-sub">${escapeHtml(sub)}</div>
      <div class="profile-actions">
        ${isActive ? "" : `<button class="sm primary" onclick="event.stopPropagation(); activateProfile('${escapeJs(p.id)}')">切换使用</button>`}
        ${isProtected ? "" : `<button class="sm danger" onclick="event.stopPropagation(); deleteProfile('${escapeJs(p.id)}')">删除</button>`}
      </div>
    `;
    list.appendChild(div);
  }
}

function fillForm(p) {
  clearMsg();
  document.getElementById("discoveredModels").innerHTML = "";
  document.getElementById("formTitle").textContent = p ? `编辑预设：${p.name}` : "新建 VLM 预设";
  document.getElementById("profileId").value = p ? p.id : "";
  document.getElementById("profileName").value = p ? p.name : "";
  document.getElementById("backend").value = p ? (p.backend || "vllm") : "vllm";
  document.getElementById("baseUrl").value = p ? (p.url || "") : "";
  document.getElementById("modelId").value = p ? (p.model || "") : "";
  document.getElementById("apiKey").value = "";
  document.getElementById("keyHint").textContent = (p && p.has_api_key)
    ? `已保存密钥：${p.api_key_masked}（留空则沿用）`
    : "未设置密钥";
  onBackendChange();
}

function newProfile() {
  fillForm(null);
  document.getElementById("profileName").focus();
}

async function loadAll() {
  const res = await fetch("/vlm-config");
  stateData = await res.json();
  renderHeader();
  renderProfiles();
  const active = (stateData.profiles || []).find(p => p.id === stateData.active_id) || (stateData.profiles || [])[0];
  if (active) fillForm(active);
}

async function testConn() {
  const btn = document.getElementById("btnTest");
  btn.disabled = true;
  clearMsg();
  document.getElementById("discoveredModels").innerHTML = "";
  try {
    const body = {
      backend: document.getElementById("backend").value,
      url: document.getElementById("baseUrl").value.trim(),
      model: document.getElementById("modelId").value.trim(),
      api_key: document.getElementById("apiKey").value.trim() || null,
      profile_id: document.getElementById("profileId").value || null,
    };
    const res = await fetch("/vlm-config/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    showMsg(!!data.ok, data.message || (data.ok ? "连接成功" : "连接失败"));
    const chips = document.getElementById("discoveredModels");
    if (Array.isArray(data.models) && data.models.length > 0 && body.backend !== "mlx" && body.backend !== "coreai") {
      const seen = new Set();
      for (const m of data.models) {
        if (seen.has(m)) continue;
        seen.add(m);
        const span = document.createElement("span");
        span.className = "chip";
        span.textContent = m;
        span.onclick = () => { document.getElementById("modelId").value = m; };
        chips.appendChild(span);
      }
      if (!document.getElementById("modelId").value.trim()) {
        document.getElementById("modelId").value = data.models[0];
      }
    }
  } catch (e) {
    showMsg(false, "请求失败：" + e);
  } finally {
    btn.disabled = false;
  }
}

async function saveAndActivate() {
  const btn = document.getElementById("btnSave");
  btn.disabled = true;
  clearMsg();
  try {
    const body = {
      profile_id: document.getElementById("profileId").value || null,
      profile_name: document.getElementById("profileName").value.trim() || null,
      backend: document.getElementById("backend").value,
      url: document.getElementById("baseUrl").value.trim(),
      model: document.getElementById("modelId").value.trim(),
      api_key: document.getElementById("apiKey").value.trim() || null,
      save_profile: true,
    };
    const res = await fetch("/vlm-config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      showMsg(false, data.detail || "保存失败");
      return;
    }
    stateData = data;
    renderHeader();
    renderProfiles();
    const active = (stateData.profiles || []).find(p => p.id === stateData.active_id);
    if (active) fillForm(active);
    showMsg(true, "已保存并热切换生效（已同步写入 .env）");
  } catch (e) {
    showMsg(false, "保存失败：" + e);
  } finally {
    btn.disabled = false;
  }
}

async function activateProfile(id) {
  clearMsg();
  const res = await fetch("/vlm-config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ profile_id: id, activate_only: true }),
  });
  const data = await res.json();
  if (!res.ok || !data.ok) {
    showMsg(false, data.detail || "切换失败");
    return;
  }
  stateData = data;
  renderHeader();
  renderProfiles();
  const active = (stateData.profiles || []).find(p => p.id === stateData.active_id);
  if (active) fillForm(active);
  showMsg(true, `已热切换到：${active ? active.name : id}`);
}

async function deleteProfile(id) {
  if (!confirm("确定删除该 VLM 预设吗？")) return;
  const res = await fetch(`/vlm-config/profiles/${encodeURIComponent(id)}`, { method: "DELETE" });
  const data = await res.json();
  if (res.ok && data.ok) {
    stateData = data;
    renderHeader();
    renderProfiles();
    showMsg(true, "已删除预设");
  } else {
    showMsg(false, data.detail || "删除失败");
  }
}

async function switchVoice(engine) {
  const res = await fetch("/mode", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ voice_engine: engine }),
  });
  const data = await res.json();
  if (res.ok && data.ok) {
    stateData.voice_engine = data.voice_engine;
    renderHeader();
    showMsg(true, `语音引擎已切换为：${engine === "local_duplex" ? "本机全双工语音" : "Vokie 云端语音"}`);
  }
}

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
}
function escapeJs(s) {
  return String(s || "").replace(/['\\]/g, "\\$&");
}

let directPollTimer = null;

function renderDirectStatus(st) {
  const hostHint = document.getElementById("hostStatusHint");
  if (hostHint) {
    hostHint.textContent = st.host_connected ? "Mac Host 已连接" : "Mac Host 未连接（仅可运行零观察/接口测试）";
  }
  const runEl = document.getElementById("directRunning");
  const rt = st.running_task;
  if (rt) {
    const tags = Array.isArray(rt.accel_tags) && rt.accel_tags.length ? rt.accel_tags.join(", ") : "-";
    runEl.innerHTML = `
      <div>
        <span class="st-badge cancelled">running</span>
        <strong style="margin-left:6px;">${escapeHtml(rt.instruction)}</strong>
        <span style="margin-left:8px;color:var(--muted);">${escapeHtml(rt.step_text || "执行中...")}</span>
      </div>
      <div class="hint" style="margin:0;">${escapeHtml(String(rt.elapsed_ms || 0))} ms · tags: ${escapeHtml(tags)}</div>
    `;
  } else {
    runEl.innerHTML = `<div style="color:var(--muted);">当前空闲 — 输入指令按回车或点击「立即执行」</div>`;
  }

  const histEl = document.getElementById("directHistory");
  const items = Array.isArray(st.completed_history) ? st.completed_history.slice(-5).reverse() : [];
  if (!items.length) {
    histEl.innerHTML = `<div class="hint">暂无历史执行记录</div>`;
  } else {
    histEl.innerHTML = items.map(item => {
      const status = String(item.status || "completed");
      const cls = (status === "failed" || status === "cancelled") ? status : "completed";
      const tags = Array.isArray(item.accel_tags) && item.accel_tags.length ? item.accel_tags.join(", ") : "none";
      const sumText = item.summary || item.step_text || "(无摘要)";
      return `
        <div class="hist-item ${cls === "failed" ? "failed" : ""}">
          <div class="hist-top">
            <div class="hist-inst">${escapeHtml(item.instruction || "")}</div>
            <span class="st-badge ${cls}">${escapeHtml(status)}</span>
          </div>
          <div class="hist-meta">${escapeHtml(String(item.elapsed_ms || 0))} ms · VLM×${escapeHtml(String(item.vlm_calls || 0))} · Fast×${escapeHtml(String(item.fast_hits || 0))} · tags: ${escapeHtml(tags)}</div>
          <div class="hist-summary ${cls === "failed" ? "failed" : ""}">${escapeHtml(sumText)}</div>
        </div>
      `;
    }).join("");
  }

  if (rt) {
    if (!directPollTimer) {
      directPollTimer = setInterval(refreshDirectStatus, 1000);
    }
  } else if (directPollTimer) {
    clearInterval(directPollTimer);
    directPollTimer = null;
  }
}

async function refreshDirectStatus() {
  try {
    const res = await fetch("/status");
    if (!res.ok) return;
    const st = await res.json();
    renderDirectStatus(st);
  } catch (_) {}
}

async function submitDirectCmd() {
  const input = document.getElementById("directCmdInput");
  const instruction = (input.value || "").trim();
  if (!instruction) return;
  const btn = document.getElementById("btnRunDirect");
  btn.disabled = true;
  try {
    const res = await fetch("/enqueue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ instruction, source: "ui_direct" }),
    });
    if (res.ok) {
      input.value = "";
      if (!directPollTimer) {
        directPollTimer = setInterval(refreshDirectStatus, 1000);
      }
      await refreshDirectStatus();
    } else {
      const err = await res.json().catch(() => ({}));
      showMsg(false, err.detail || "提交指令失败");
    }
  } catch (e) {
    showMsg(false, "提交指令失败：" + e);
  } finally {
    btn.disabled = false;
    input.focus();
  }
}

async function stopDirectCmd() {
  try {
    await fetch("/stop", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ clear_queue: false, reason: "ui_direct_stop" }),
    });
    await refreshDirectStatus();
  } catch (e) {
    showMsg(false, "停止失败：" + e);
  }
}

document.getElementById("directCmdInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.isComposing) {
    e.preventDefault();
    submitDirectCmd();
  }
});

loadAll();
refreshDirectStatus();
</script>
</body>
</html>
"""
