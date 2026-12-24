"""Built-in unified Web UI for Dual Execution Engines (Classic / FlashCUA) & Voice Engine configuration."""

SETTINGS_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Vokie Dive · 引擎、模型与语音设置</title>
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
    max-width: 960px;
    margin: 24px auto 56px;
    padding: 0 20px;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    margin-bottom: 16px;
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
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
  }
  .top-switches {
    margin-bottom: 14px;
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
  }
  @media (max-width: 760px) {
    .top-switches { grid-template-columns: 1fr; }
  }
  .switch-card {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    padding: 12px 14px;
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
    padding: 6px 11px;
    font-size: 12px;
    white-space: nowrap;
  }
  .seg button.active {
    background: var(--accent);
    color: #fff;
  }
  .tabs {
    display: flex;
    gap: 8px;
    margin-bottom: 12px;
  }
  .tab-btn {
    border: 1px solid var(--border);
    background: var(--panel);
    color: var(--muted);
    padding: 8px 14px;
    border-radius: 10px;
    font-size: 13px;
    font-weight: 500;
  }
  .tab-btn.active {
    border-color: var(--accent);
    color: var(--text);
    background: rgba(76, 141, 255, 0.14);
  }
  .grid {
    display: grid;
    grid-template-columns: 300px 1fr;
    gap: 16px;
  }
  @media (max-width: 760px) {
    .grid { grid-template-columns: 1fr; }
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
  input:focus, select:focus { border-color: var(--accent); }
  .row-2 {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 10px;
  }
  .row-3 {
    display: grid;
    grid-template-columns: 1fr 1fr 1fr;
    gap: 10px;
  }
  .check-row {
    display: flex;
    gap: 18px;
    flex-wrap: wrap;
    margin: 6px 0 12px;
    font-size: 12px;
    color: var(--text);
  }
  .check-row label {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    margin: 0;
    cursor: pointer;
    color: var(--text);
  }
  .check-row input[type="checkbox"] {
    width: auto;
    margin: 0;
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
  button.sm { padding: 4px 9px; font-size: 11px; }
  button.danger { color: var(--red); }
  button:disabled { opacity: 0.55; cursor: not-allowed; }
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
  .warn-note {
    margin-top: 10px;
    padding: 8px 10px;
    border-radius: 8px;
    font-size: 11px;
    color: #fcd34d;
    background: rgba(251, 191, 36, 0.08);
    border: 1px solid rgba(251, 191, 36, 0.28);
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
  .hint {
    font-size: 11px;
    color: var(--muted);
    margin-top: 4px;
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div><h1>Vokie Dive · 引擎、模型与语音设置</h1></div>
    <div class="badge" id="activeBadge">
      <span class="dot" id="activeDot"></span>
      <span id="activeText">加载中...</span>
    </div>
  </header>

  <div class="top-switches">
    <div class="card switch-card">
      <div>
        <div style="font-size:13px;font-weight:600;">语音引擎 (ASR)</div>
        <div class="hint">两套操控引擎共用</div>
      </div>
      <div class="seg">
        <button id="btnVokie" onclick="switchVoice('vokie')">☁️ Vokie 云端</button>
        <button id="btnLocal" onclick="switchVoice('local_duplex')">⚡️ 本机全双工</button>
      </div>
    </div>

    <div class="card switch-card">
      <div>
        <div style="font-size:13px;font-weight:600;">操控引擎 (Engine)</div>
        <div class="hint">彼此完全独立，热切换</div>
      </div>
      <div class="seg">
        <button id="btnEngClassic" onclick="switchExecutionEngine('classic')">🧠 Classic (SoM)</button>
        <button id="btnEngFlash" onclick="switchExecutionEngine('flashcua')">⚡️ FlashCUA (RIL)</button>
      </div>
    </div>
  </div>

  <div class="tabs">
    <button class="tab-btn active" id="tabClassic" onclick="showTab('classic')">Classic 模型配置 (.vlm_profiles.json)</button>
    <button class="tab-btn" id="tabFlash" onclick="showTab('flashcua')">FlashCUA 连接与模型配置 (.flashcua_profiles.json)</button>
  </div>

  <!-- Classic Panel -->
  <div id="panelClassic" class="grid">
    <div class="card">
      <h2>
        <span>Classic VLM 预设</span>
        <button class="sm" onclick="newVlmProfile()">+ 新建</button>
      </h2>
      <div class="profile-list" id="profileList"></div>
    </div>

    <div class="card">
      <h2 id="formTitle">编辑 VLM 地址配置</h2>
      <input type="hidden" id="profileId" />
      <div class="row-2">
        <div class="field">
          <label>配置名称</label>
          <input id="profileName" placeholder="例如：公司 RTX 5090 / 云端 Qwen" />
        </div>
        <div class="field">
          <label>后端类型</label>
          <select id="backend" onchange="onBackendChange()">
            <option value="vllm">vLLM（远端 OpenAI 兼容）</option>
            <option value="openai">OpenAI / 云端兼容 API</option>
            <option value="mlx">本机 MLX（离线本地）</option>
          </select>
        </div>
      </div>

      <div id="remoteFields">
        <div class="field">
          <label>Base URL</label>
          <input id="baseUrl" placeholder="https://example.com:8000/v1" />
          <div class="hint">自动兼容是否带 /v1 后缀；保存后立即热生效并写入 .env</div>
        </div>
        <div class="row-2">
          <div class="field">
            <label>Model ID（留空或 auto 自动探测）</label>
            <input id="modelId" placeholder="例如：holo4-27b" />
          </div>
          <div class="field">
            <label>API Key（可选，留空保持不变）</label>
            <input id="apiKey" type="password" placeholder="sk-..." />
            <div class="hint" id="keyHint"></div>
          </div>
        </div>
        <div class="chips" id="discoveredModels"></div>
      </div>

      <div id="mlxNote" class="hint" style="display:none;margin-bottom:10px;">
        将直接使用本机 .models.json 中缓存的 Apple Silicon MLX 视觉模型，不走外部网络。
      </div>

      <div class="btns">
        <button id="btnTest" onclick="testVlmConn()">测试连通性 & 拉取模型</button>
        <button class="primary" id="btnSave" onclick="saveAndActivateVlm()">保存并立即生效</button>
      </div>
      <div class="status-box" id="statusBox"></div>
    </div>
  </div>

  <!-- FlashCUA Panel -->
  <div id="panelFlash" class="grid" style="display:none;">
    <div class="card">
      <h2>
        <span>FlashCUA 独立预设</span>
        <button class="sm" onclick="newFlashProfile()">+ 新建</button>
      </h2>
      <div class="profile-list" id="fcProfileList"></div>
      <div class="hint" id="fcEnvHint" style="margin-top:10px;"></div>
    </div>

    <div class="card">
      <h2 id="fcFormTitle">编辑 FlashCUA 配置</h2>
      <input type="hidden" id="fcProfileId" />
      <div class="row-2">
        <div class="field">
          <label>预设名称</label>
          <input id="fcProfileName" placeholder="例如：B300 Qwen4 QUIC / OpenAI 桥接" />
        </div>
        <div class="field">
          <label>连接模式</label>
          <select id="fcMode" onchange="onFlashModeChange()">
            <option value="native_quic">Native QUIC 直连（FlashCUA 服务）</option>
            <option value="openai_bridge">OpenAI 兼容桥接（本地托管 QUIC Bridge）</option>
          </select>
        </div>
      </div>

      <div id="fcNativeFields">
        <div class="row-2">
          <div class="field">
            <label>Relay 地址（host:port）</label>
            <input id="fcRelay" placeholder="例如：101.71.76.120:9000" />
          </div>
          <div class="field">
            <label>共享密钥 Key（留空保持不变）</label>
            <input id="fcKey" type="password" placeholder="LIVE_KEY" />
            <div class="hint" id="fcKeyHint"></div>
          </div>
        </div>
      </div>

      <div id="fcBridgeFields" style="display:none;">
        <div class="field">
          <label>OpenAI Base URL</label>
          <input id="fcUrl" placeholder="https://example.com/v1" />
        </div>
        <div class="row-2">
          <div class="field">
            <label>Model ID（适合输出 RIL 的模型）</label>
            <input id="fcModel" placeholder="例如：qwen4-35b-a3b" />
          </div>
          <div class="field">
            <label>API Key（可选，留空保持不变）</label>
            <input id="fcApiKey" type="password" placeholder="sk-..." />
            <div class="hint" id="fcApiKeyHint"></div>
          </div>
        </div>
        <div class="chips" id="fcDiscoveredModels"></div>
        <div class="row-3" style="margin-top:8px;">
          <div class="field">
            <label>本地桥接端口</label>
            <input id="fcBridgePort" type="number" min="1024" max="65535" value="18765" />
          </div>
          <div class="field">
            <label>Reasoning Effort</label>
            <select id="fcEffort">
              <option value="low">low</option>
              <option value="medium">medium</option>
              <option value="high">high</option>
            </select>
          </div>
          <div class="field">
            <label>Max Turns</label>
            <input id="fcMaxTurns" type="number" min="1" max="100" value="25" />
          </div>
        </div>
        <div class="check-row">
          <label><input id="fcThinking" type="checkbox" checked /> 启用模型 Thinking（关闭可降低延迟）</label>
        </div>
      </div>

      <div class="row-3">
        <div class="field">
          <label>采屏分辨率（32 的倍数）</label>
          <input id="fcSize" placeholder="1280x736" value="1280x736" />
        </div>
        <div class="field">
          <label>帧间隔 tick_ms</label>
          <input id="fcTickMs" type="number" min="16" max="2000" value="100" />
        </div>
        <div class="field">
          <label>自定义 Prompt 路径（可选）</label>
          <input id="fcPromptFile" placeholder="默认内置 Vokie Dive RIL prompt" />
        </div>
      </div>

      <div class="check-row">
        <label><input id="fcKeepPointer" type="checkbox" checked /> keep_pointer（点击后归位真实鼠标）</label>
        <label><input id="fcOverlay" type="checkbox" checked /> overlay（显示虚拟光标与蓝色标注）</label>
      </div>

      <div class="warn-note">
        安全提示：FlashCUA 的 livenet TCP rendezvous key 为明文握手且 QUIC 不校验公网证书，请仅在本机、内网或可信网络环境中使用。
      </div>

      <div class="btns">
        <button id="btnFcTest" onclick="testFlashConn()">测试连接 / RTT 探测</button>
        <button class="primary" id="btnFcSave" onclick="saveAndActivateFlash()">保存 FlashCUA 预设并生效</button>
      </div>
      <div class="status-box" id="fcStatusBox"></div>
    </div>
  </div>
</div>

<script>
let stateData = { config: {}, profiles: [], active_id: "", voice_engine: "vokie", execution_engine: "classic" };
let fcData = { profiles: [], active_id: "", pyav_available: false, bridge: {}, execution_engine: "classic" };

function showBox(id, ok, text) {
  const box = document.getElementById(id);
  box.className = "status-box " + (ok ? "ok" : "err");
  box.textContent = text;
}
function clearBox(id) {
  const box = document.getElementById(id);
  box.className = "status-box";
  box.textContent = "";
}

function showTab(tab) {
  const isFlash = tab === "flashcua";
  document.getElementById("tabClassic").className = "tab-btn" + (isFlash ? "" : " active");
  document.getElementById("tabFlash").className = "tab-btn" + (isFlash ? " active" : "");
  document.getElementById("panelClassic").style.display = isFlash ? "none" : "grid";
  document.getElementById("panelFlash").style.display = isFlash ? "grid" : "none";
}

function onBackendChange() {
  const b = document.getElementById("backend").value;
  document.getElementById("remoteFields").style.display = (b === "mlx") ? "none" : "block";
  document.getElementById("mlxNote").style.display = (b === "mlx") ? "block" : "none";
}

function onFlashModeChange() {
  const m = document.getElementById("fcMode").value;
  document.getElementById("fcNativeFields").style.display = (m === "native_quic") ? "block" : "none";
  document.getElementById("fcBridgeFields").style.display = (m === "openai_bridge") ? "block" : "none";
}

function renderHeader() {
  const eng = stateData.execution_engine || "classic";
  const badge = document.getElementById("activeText");
  const dot = document.getElementById("activeDot");
  if (eng === "flashcua") {
    const p = (fcData.profiles || []).find(x => x.id === fcData.active_id);
    const label = p ? `${p.mode === "openai_bridge" ? "Bridge" : "QUIC"} · ${p.name}` : "flashcua";
    badge.textContent = `当前操控：FlashCUA (${label})`;
    const st = (fcData.flashcua_status || {}).host_state;
    dot.className = (st === "lost") ? "dot warn" : "dot";
  } else {
    const c = stateData.config || {};
    if (c.backend === "mlx") {
      badge.textContent = "当前操控：Classic · 本机 MLX";
      dot.className = "dot";
    } else {
      const m = c.model || c.cached_remote_model || "auto";
      badge.textContent = `当前操控：Classic · ${c.backend} / ${m}`;
      dot.className = c.remote_in_cooldown ? "dot warn" : "dot";
    }
  }
  document.getElementById("btnVokie").className = stateData.voice_engine === "vokie" ? "active" : "";
  document.getElementById("btnLocal").className = stateData.voice_engine === "local_duplex" ? "active" : "";
  document.getElementById("btnEngClassic").className = eng === "classic" ? "active" : "";
  document.getElementById("btnEngFlash").className = eng === "flashcua" ? "active" : "";
}

function renderVlmProfiles() {
  const list = document.getElementById("profileList");
  list.innerHTML = "";
  const curId = stateData.active_id;
  for (const p of stateData.profiles || []) {
    const isActive = p.id === curId;
    const div = document.createElement("div");
    div.className = "profile-item" + (isActive ? " active" : "");
    div.onclick = () => fillVlmForm(p);
    const sub = p.backend === "mlx" ? "本机离线 MLX" : `${p.url || "(未填URL)"} · ${p.model || "auto"}`;
    div.innerHTML = `
      <div class="profile-top">
        <div class="profile-name">${escapeHtml(p.name)}</div>
        <span class="tag ${isActive ? "active-tag" : ""}">${isActive ? "使用中" : escapeHtml(p.backend)}</span>
      </div>
      <div class="profile-sub">${escapeHtml(sub)}</div>
      <div class="profile-actions">
        ${isActive ? "" : `<button class="sm primary" onclick="event.stopPropagation(); activateVlmProfile('${escapeJs(p.id)}')">切换使用</button>`}
        ${p.id === "local-mlx" ? "" : `<button class="sm danger" onclick="event.stopPropagation(); deleteVlmProfile('${escapeJs(p.id)}')">删除</button>`}
      </div>
    `;
    list.appendChild(div);
  }
}

function renderFlashProfiles() {
  const list = document.getElementById("fcProfileList");
  list.innerHTML = "";
  const curId = fcData.active_id;
  for (const p of fcData.profiles || []) {
    const isActive = p.id === curId;
    const div = document.createElement("div");
    div.className = "profile-item" + (isActive ? " active" : "");
    div.onclick = () => fillFlashForm(p);
    const sub = p.mode === "openai_bridge"
      ? `${p.url || "(未填URL)"} · ${p.model || "qwen4-35b-a3b"} · ${p.size}`
      : `${p.relay || "(未填relay)"} · ${p.size}`;
    const isBuiltin = (p.id === "flashcua-native" || p.id === "flashcua-openai-bridge");
    div.innerHTML = `
      <div class="profile-top">
        <div class="profile-name">${escapeHtml(p.name)}</div>
        <span class="tag ${isActive ? "active-tag" : ""}">${isActive ? "使用中" : (p.mode === "openai_bridge" ? "bridge" : "quic")}</span>
      </div>
      <div class="profile-sub">${escapeHtml(sub)}</div>
      <div class="profile-actions">
        ${isActive ? "" : `<button class="sm primary" onclick="event.stopPropagation(); activateFlashProfile('${escapeJs(p.id)}')">切换使用</button>`}
        ${isBuiltin ? "" : `<button class="sm danger" onclick="event.stopPropagation(); deleteFlashProfile('${escapeJs(p.id)}')">删除</button>`}
      </div>
    `;
    list.appendChild(div);
  }
  const pyav = fcData.pyav_available ? "PyAV 已安装（Bridge 支持 H.265）" : "PyAV 未安装（Bridge 自动使用 KEY1/RTD1 无损帧）";
  const bState = (fcData.bridge && fcData.bridge.running) ? `Bridge 运行中 (:${fcData.bridge.port})` : "Bridge 未运行";
  document.getElementById("fcEnvHint").textContent = `${pyav} · ${bState}`;
}

function fillVlmForm(p) {
  clearBox("statusBox");
  document.getElementById("discoveredModels").innerHTML = "";
  document.getElementById("formTitle").textContent = p ? `编辑预设：${p.name}` : "新建 Classic VLM 预设";
  document.getElementById("profileId").value = p ? p.id : "";
  document.getElementById("profileName").value = p ? p.name : "";
  document.getElementById("backend").value = p ? (p.backend || "vllm") : "vllm";
  document.getElementById("baseUrl").value = p ? (p.url || "") : "";
  document.getElementById("modelId").value = p ? (p.model || "") : "";
  document.getElementById("apiKey").value = "";
  document.getElementById("keyHint").textContent = (p && p.has_api_key)
    ? `已保存密钥：${p.api_key_masked}（留空则沿用）` : "未设置密钥";
  onBackendChange();
}

function fillFlashForm(p) {
  clearBox("fcStatusBox");
  document.getElementById("fcDiscoveredModels").innerHTML = "";
  document.getElementById("fcFormTitle").textContent = p ? `编辑预设：${p.name}` : "新建 FlashCUA 预设";
  document.getElementById("fcProfileId").value = p ? p.id : "";
  document.getElementById("fcProfileName").value = p ? p.name : "";
  document.getElementById("fcMode").value = p ? (p.mode || "native_quic") : "native_quic";
  document.getElementById("fcRelay").value = p ? (p.relay || "") : "";
  document.getElementById("fcKey").value = "";
  document.getElementById("fcKeyHint").textContent = (p && p.has_key)
    ? `已保存 Key：${p.key_masked}（留空则沿用）` : "未设置 Key";
  document.getElementById("fcUrl").value = p ? (p.url || "") : "";
  document.getElementById("fcModel").value = p ? (p.model || "") : "qwen4-35b-a3b";
  document.getElementById("fcApiKey").value = "";
  document.getElementById("fcApiKeyHint").textContent = (p && p.has_api_key)
    ? `已保存密钥：${p.api_key_masked}（留空则沿用）` : "未设置密钥";
  document.getElementById("fcBridgePort").value = p ? (p.bridge_port || 18765) : 18765;
  document.getElementById("fcEffort").value = p ? (p.reasoning_effort || "low") : "low";
  document.getElementById("fcMaxTurns").value = p ? (p.max_turns || 25) : 25;
  document.getElementById("fcThinking").checked = p ? (p.thinking !== false) : true;
  document.getElementById("fcSize").value = p ? (p.size || "1280x736") : "1280x736";
  document.getElementById("fcTickMs").value = p ? (p.tick_ms || 100) : 100;
  document.getElementById("fcPromptFile").value = p ? (p.prompt_file || "") : "";
  document.getElementById("fcKeepPointer").checked = p ? (p.keep_pointer !== false) : true;
  document.getElementById("fcOverlay").checked = p ? (p.overlay !== false) : true;
  onFlashModeChange();
}

function newVlmProfile() { fillVlmForm(null); document.getElementById("profileName").focus(); }
function newFlashProfile() { fillFlashForm(null); document.getElementById("fcProfileName").focus(); }

async function loadAll() {
  const [rv, rf] = await Promise.all([fetch("/vlm-config"), fetch("/flashcua-config")]);
  stateData = await rv.json();
  fcData = await rf.json();
  renderHeader();
  renderVlmProfiles();
  renderFlashProfiles();
  const activeVlm = (stateData.profiles || []).find(p => p.id === stateData.active_id) || (stateData.profiles || [])[0];
  if (activeVlm) fillVlmForm(activeVlm);
  const activeFc = (fcData.profiles || []).find(p => p.id === fcData.active_id) || (fcData.profiles || [])[0];
  if (activeFc) fillFlashForm(activeFc);
  showTab(stateData.execution_engine === "flashcua" ? "flashcua" : "classic");
}

async function testVlmConn() {
  const btn = document.getElementById("btnTest");
  btn.disabled = true;
  clearBox("statusBox");
  document.getElementById("discoveredModels").innerHTML = "";
  try {
    const body = {
      backend: document.getElementById("backend").value,
      url: document.getElementById("baseUrl").value.trim(),
      model: document.getElementById("modelId").value.trim(),
      api_key: document.getElementById("apiKey").value.trim() || null,
      profile_id: document.getElementById("profileId").value || null,
    };
    const res = await fetch("/vlm-config/test", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await res.json();
    showBox("statusBox", !!data.ok, data.message || (data.ok ? "连接成功" : "连接失败"));
    const chips = document.getElementById("discoveredModels");
    if (Array.isArray(data.models) && body.backend !== "mlx") {
      for (const m of [...new Set(data.models)]) {
        const span = document.createElement("span");
        span.className = "chip";
        span.textContent = m;
        span.onclick = () => { document.getElementById("modelId").value = m; };
        chips.appendChild(span);
      }
      if (!document.getElementById("modelId").value.trim() && data.models[0]) {
        document.getElementById("modelId").value = data.models[0];
      }
    }
  } catch (e) {
    showBox("statusBox", false, "请求失败：" + e);
  } finally { btn.disabled = false; }
}

async function saveAndActivateVlm() {
  const btn = document.getElementById("btnSave");
  btn.disabled = true;
  clearBox("statusBox");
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
    const res = await fetch("/vlm-config", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await res.json();
    if (!res.ok || !data.ok) { showBox("statusBox", false, data.detail || "保存失败"); return; }
    stateData = data;
    renderHeader(); renderVlmProfiles();
    const active = (stateData.profiles || []).find(p => p.id === stateData.active_id);
    if (active) fillVlmForm(active);
    showBox("statusBox", true, "Classic VLM 配置已保存并热生效");
  } catch (e) { showBox("statusBox", false, "保存失败：" + e); }
  finally { btn.disabled = false; }
}

async function activateVlmProfile(id) {
  const res = await fetch("/vlm-config", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ profile_id: id, activate_only: true }) });
  const data = await res.json();
  if (!res.ok || !data.ok) { showBox("statusBox", false, data.detail || "切换失败"); return; }
  stateData = data;
  renderHeader(); renderVlmProfiles();
  const active = (stateData.profiles || []).find(p => p.id === stateData.active_id);
  if (active) fillVlmForm(active);
  showBox("statusBox", true, `已热切换 Classic 预设：${active ? active.name : id}`);
}

async function deleteVlmProfile(id) {
  if (!confirm("确定删除该 Classic VLM 预设吗？")) return;
  const res = await fetch(`/vlm-config/profiles/${encodeURIComponent(id)}`, { method: "DELETE" });
  const data = await res.json();
  if (res.ok && data.ok) { stateData = data; renderHeader(); renderVlmProfiles(); showBox("statusBox", true, "已删除预设"); }
  else { showBox("statusBox", false, data.detail || "删除失败"); }
}

async function testFlashConn() {
  const btn = document.getElementById("btnFcTest");
  btn.disabled = true;
  clearBox("fcStatusBox");
  document.getElementById("fcDiscoveredModels").innerHTML = "";
  try {
    const mode = document.getElementById("fcMode").value;
    const body = {
      mode,
      relay: document.getElementById("fcRelay").value.trim(),
      key: document.getElementById("fcKey").value || null,
      url: document.getElementById("fcUrl").value.trim(),
      model: document.getElementById("fcModel").value.trim(),
      api_key: document.getElementById("fcApiKey").value.trim() || null,
      profile_id: document.getElementById("fcProfileId").value || null,
    };
    const res = await fetch("/flashcua-config/test", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await res.json();
    showBox("fcStatusBox", !!data.ok, data.message || (data.ok ? "探测成功" : "探测失败"));
    const chips = document.getElementById("fcDiscoveredModels");
    if (Array.isArray(data.models) && mode === "openai_bridge") {
      for (const m of [...new Set(data.models)]) {
        const span = document.createElement("span");
        span.className = "chip";
        span.textContent = m;
        span.onclick = () => { document.getElementById("fcModel").value = m; };
        chips.appendChild(span);
      }
      if (!document.getElementById("fcModel").value.trim() && data.models[0]) {
        document.getElementById("fcModel").value = data.models[0];
      }
    }
  } catch (e) { showBox("fcStatusBox", false, "探测异常：" + e); }
  finally { btn.disabled = false; }
}

async function saveAndActivateFlash() {
  const btn = document.getElementById("btnFcSave");
  btn.disabled = true;
  clearBox("fcStatusBox");
  try {
    const body = {
      profile_id: document.getElementById("fcProfileId").value || null,
      profile_name: document.getElementById("fcProfileName").value.trim() || null,
      mode: document.getElementById("fcMode").value,
      relay: document.getElementById("fcRelay").value.trim(),
      key: document.getElementById("fcKey").value !== "" ? document.getElementById("fcKey").value : null,
      url: document.getElementById("fcUrl").value.trim(),
      model: document.getElementById("fcModel").value.trim(),
      api_key: document.getElementById("fcApiKey").value.trim() || null,
      bridge_port: parseInt(document.getElementById("fcBridgePort").value || "18765", 10),
      thinking: document.getElementById("fcThinking").checked,
      reasoning_effort: document.getElementById("fcEffort").value,
      max_turns: parseInt(document.getElementById("fcMaxTurns").value || "25", 10),
      size: document.getElementById("fcSize").value.trim() || "1280x736",
      tick_ms: parseInt(document.getElementById("fcTickMs").value || "100", 10),
      keep_pointer: document.getElementById("fcKeepPointer").checked,
      overlay: document.getElementById("fcOverlay").checked,
      prompt_file: document.getElementById("fcPromptFile").value.trim(),
      save_profile: true,
    };
    const res = await fetch("/flashcua-config", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await res.json();
    if (!res.ok || !data.ok) { showBox("fcStatusBox", false, data.detail || "保存失败"); return; }
    fcData = data;
    renderHeader(); renderFlashProfiles();
    const active = (fcData.profiles || []).find(p => p.id === fcData.active_id);
    if (active) fillFlashForm(active);
    showBox("fcStatusBox", true, "FlashCUA 配置已保存（未影响 Classic VLM 预设）");
  } catch (e) { showBox("fcStatusBox", false, "保存失败：" + e); }
  finally { btn.disabled = false; }
}

async function activateFlashProfile(id) {
  const res = await fetch("/flashcua-config", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ profile_id: id, activate_only: true }) });
  const data = await res.json();
  if (!res.ok || !data.ok) { showBox("fcStatusBox", false, data.detail || "切换失败"); return; }
  fcData = data;
  renderHeader(); renderFlashProfiles();
  const active = (fcData.profiles || []).find(p => p.id === fcData.active_id);
  if (active) fillFlashForm(active);
  showBox("fcStatusBox", true, `已切换 FlashCUA 预设：${active ? active.name : id}`);
}

async function deleteFlashProfile(id) {
  if (!confirm("确定删除该 FlashCUA 预设吗？")) return;
  const res = await fetch(`/flashcua-config/profiles/${encodeURIComponent(id)}`, { method: "DELETE" });
  const data = await res.json();
  if (res.ok && data.ok) { fcData = data; renderHeader(); renderFlashProfiles(); showBox("fcStatusBox", true, "已删除预设"); }
  else { showBox("fcStatusBox", false, data.detail || "删除失败"); }
}

async function switchVoice(engine) {
  const res = await fetch("/mode", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ voice_engine: engine }) });
  const data = await res.json();
  if (res.ok && data.ok) {
    stateData.voice_engine = data.voice_engine;
    renderHeader();
  }
}

async function switchExecutionEngine(engine) {
  const res = await fetch("/mode", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ execution_engine: engine }) });
  const data = await res.json();
  if (!res.ok || !data.ok) {
    showBox(engine === "flashcua" ? "fcStatusBox" : "statusBox", false, data.detail || "切换操控引擎失败");
    return;
  }
  stateData.execution_engine = data.execution_engine;
  fcData.execution_engine = data.execution_engine;
  showTab(data.execution_engine === "flashcua" ? "flashcua" : "classic");
  renderHeader();
  const rf = await fetch("/flashcua-config");
  if (rf.ok) { fcData = await rf.json(); renderFlashProfiles(); renderHeader(); }
}

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
}
function escapeJs(s) {
  return String(s || "").replace(/['\\]/g, "\\$&");
}

loadAll();
</script>
</body>
</html>
"""
