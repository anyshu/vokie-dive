package settings

import "net/http"

// Handler serves the 2027 Spatial Neural Control Center SPA at GET /settings.
func Handler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write([]byte(spaHTML))
}

const spaHTML = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Vokie Dive v3 · Neural Control Center</title>
<style>
  :root {
    --bg: #06080E;
    --glass: rgba(15, 20, 34, 0.72);
    --glass-hi: rgba(24, 32, 54, 0.84);
    --line: rgba(148, 163, 184, 0.14);
    --line-hi: rgba(56, 189, 248, 0.42);
    --text: #F1F5F9;
    --muted: #8FA0B8;
    --cyan: #38BDF8;
    --indigo: #818CF8;
    --mint: #34D399;
    --amber: #FBBF24;
    --rose: #FB7185;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "PingFang SC", sans-serif;
    background: var(--bg);
    color: var(--text);
    overflow-x: hidden;
    background-image:
      radial-gradient(640px 380px at 14% -8%, rgba(56,189,248,0.16), transparent 65%),
      radial-gradient(560px 360px at 88% 4%, rgba(129,140,248,0.16), transparent 62%),
      radial-gradient(520px 360px at 52% 108%, rgba(52,211,153,0.10), transparent 65%);
  }
  .dragbar {
    -webkit-app-region: drag;
    height: 36px;
    padding: 0 20px 0 82px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    border-bottom: 1px solid rgba(255,255,255,0.05);
    background: rgba(6,8,14,0.45);
    backdrop-filter: blur(18px);
    position: sticky;
    top: 0;
    z-index: 20;
  }
  .dragbar button, .dragbar a { -webkit-app-region: no-drag; }
  .shell {
    max-width: 1060px;
    margin: 0 auto;
    padding: 20px 24px 56px;
  }
  .hero {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    margin-bottom: 18px;
  }
  .brand { display: flex; align-items: center; gap: 14px; }
  .orb {
    width: 34px; height: 34px; border-radius: 50%;
    background: radial-gradient(circle at 35% 35%, #7DD3FC, #38BDF8 45%, #4F46E5 95%);
    box-shadow: 0 0 24px rgba(56,189,248,0.55), inset 0 0 8px rgba(255,255,255,0.4);
    animation: breathe 3.4s ease-in-out infinite;
  }
  @keyframes breathe {
    0%, 100% { transform: scale(1); box-shadow: 0 0 20px rgba(56,189,248,0.45); }
    50% { transform: scale(1.07); box-shadow: 0 0 32px rgba(129,140,248,0.72); }
  }
  h1 { margin: 0; font-size: 20px; font-weight: 650; letter-spacing: -0.02em; }
  .subtitle { color: var(--muted); font-size: 12px; margin-top: 2px; }
  .pills { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .pill {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 5px 11px; border-radius: 999px;
    background: var(--glass); border: 1px solid var(--line);
    font-size: 11.5px; color: var(--muted); backdrop-filter: blur(18px);
  }
  .pill.safe { border-color: rgba(52,211,153,0.42); color: var(--mint); background: rgba(52,211,153,0.09); }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--mint); box-shadow: 0 0 8px var(--mint); }
  .bento {
    display: grid;
    grid-template-columns: repeat(12, 1fr);
    gap: 14px;
  }
  .card {
    background: var(--glass);
    border: 1px solid var(--line);
    border-radius: 18px;
    padding: 16px 18px;
    backdrop-filter: blur(22px);
    box-shadow: 0 10px 30px rgba(0,0,0,0.28), inset 0 1px 0 rgba(255,255,255,0.05);
  }
  .col-4 { grid-column: span 4; }
  .col-6 { grid-column: span 6; }
  .col-8 { grid-column: span 8; }
  .col-12 { grid-column: span 12; }
  @media (max-width: 820px) { .col-4, .col-6, .col-8 { grid-column: span 12; } }
  .card h2 {
    margin: 0 0 12px; font-size: 13px; font-weight: 600;
    color: #CBD5E1; letter-spacing: 0.02em; text-transform: uppercase;
    display: flex; align-items: center; justify-content: space-between;
  }
  .brain-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
  @media (max-width: 820px) { .brain-grid { grid-template-columns: 1fr; } }
  .brain {
    background: var(--glass-hi);
    border: 1px solid var(--line);
    border-radius: 14px;
    padding: 12px;
  }
  .brain .role { font-size: 10.5px; color: var(--cyan); font-weight: 600; letter-spacing: 0.04em; text-transform: uppercase; }
  .brain .model { font-size: 14px; font-weight: 650; margin: 4px 0 2px; font-family: "SF Mono", ui-monospace, monospace; }
  .brain .meta { font-size: 11px; color: var(--muted); }
  .metric-row { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }
  .metric { background: rgba(255,255,255,0.03); border: 1px solid var(--line); border-radius: 12px; padding: 10px 12px; }
  .metric .k { font-size: 11px; color: var(--muted); }
  .metric .v { font-size: 19px; font-weight: 680; margin-top: 2px; font-variant-numeric: tabular-nums; }
  label { display: block; font-size: 11.5px; color: var(--muted); margin: 8px 0 4px; }
  input, select, textarea {
    width: 100%; border-radius: 10px; border: 1px solid var(--line);
    background: rgba(6, 9, 18, 0.78); color: var(--text);
    padding: 8px 10px; font-size: 12.5px; outline: none;
    transition: border-color .15s, box-shadow .15s;
  }
  input:focus, select:focus, textarea:focus {
    border-color: var(--line-hi);
    box-shadow: 0 0 0 3px rgba(56,189,248,0.14);
  }
  .row { display: flex; gap: 8px; align-items: center; margin-top: 10px; flex-wrap: wrap; }
  button {
    cursor: pointer; border-radius: 10px; border: 1px solid var(--line);
    background: rgba(255,255,255,0.06); color: var(--text);
    padding: 7px 13px; font-size: 12px; font-weight: 550;
    transition: all .15s ease;
  }
  button:hover { background: rgba(255,255,255,0.11); border-color: rgba(255,255,255,0.22); }
  button.primary {
    background: linear-gradient(135deg, rgba(56,189,248,0.88), rgba(99,102,241,0.88));
    border-color: transparent; color: #050811; font-weight: 650;
  }
  button.danger { background: rgba(251,113,133,0.14); border-color: rgba(251,113,133,0.36); color: var(--rose); }
  .toggle-row { display: flex; gap: 8px; flex-wrap: wrap; }
  .chip-btn.on { background: rgba(56,189,248,0.18); border-color: var(--cyan); color: #BAE6FD; }
  .list { display: flex; flex-direction: column; gap: 6px; margin-top: 8px; max-height: 180px; overflow-y: auto; }
  .item {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    background: rgba(255,255,255,0.03); border: 1px solid var(--line);
    border-radius: 10px; padding: 7px 10px; font-size: 12px;
  }
  .toast {
    position: fixed; bottom: 18px; right: 20px;
    padding: 9px 14px; border-radius: 12px;
    background: rgba(15,23,42,0.92); border: 1px solid var(--line-hi);
    font-size: 12px; display: none; z-index: 50;
  }
</style>
</head>
<body>
  <div class="dragbar">
    <span style="font-size:11.5px;color:#8FA0B8;">Vokie Dive v3.0 · Virtual Live Gateway (:18762)</span>
    <span id="connPill" style="font-size:11px;color:#34D399;">● Connected</span>
  </div>
  <div class="shell">
    <div class="hero">
      <div class="brand">
        <div class="orb"></div>
        <div>
          <h1>Neural Control Center</h1>
          <div class="subtitle">2027 Spatial Live Multimodal Architecture · Swift + Go 1.24 Direct SSE</div>
        </div>
      </div>
      <div class="pills">
        <span class="pill safe"><span class="dot"></span>Non-OpenAI Verified</span>
        <span class="pill" id="modeBadge">Mode: command</span>
        <button class="danger" onclick="resetMemory()">Reset Memory</button>
      </div>
    </div>

    <div class="bento">
      <div class="card col-12">
        <h2>Tri-Brain Live Routing <span style="font-size:11px;color:#38BDF8;text-transform:none;">HTTP/2 + SSE Direct · Zero Python Proxy</span></h2>
        <div class="brain-grid">
          <div class="brain">
            <div class="role">LiveDirector · Router</div>
            <div class="model" id="bDirector">qwen4-35b-a3b</div>
            <div class="meta">enable_thinking: false · JSON Mode · Prefix Cache</div>
          </div>
          <div class="brain">
            <div class="role">Composer · HA Failover</div>
            <div class="model" id="bComposer">Qwen3.8-27B</div>
            <div class="meta">Rewrite Selection · Long-Form Compose · Auto Backup</div>
          </div>
          <div class="brain">
            <div class="role">Visual Actor · Capability Glasses</div>
            <div class="model" id="bVisual">deepseek-v4.1-flash</div>
            <div class="meta" id="bVisualStatus">Capability Glasses Active · Live Screen + 2× Retina ROI (Hot-Plug 5090 Slot Ready)</div>
            <div class="meta" style="color:var(--rose);margin-top:4px;" id="bVisualBlocked">Quarantined: qwen3-vl 已隔离禁用</div>
          </div>
        </div>
      </div>

      <div class="card col-12">
        <h2>Live Telemetry (Doherty Thresholds)</h2>
        <div class="metric-row">
          <div class="metric"><div class="k">Director P50</div><div class="v" id="mP50">-- ms</div></div>
          <div class="metric"><div class="k">Director P95</div><div class="v" id="mP95">-- ms</div></div>
          <div class="metric"><div class="k">Session Turns</div><div class="v" id="mTurns">0</div></div>
          <div class="metric"><div class="k">SkillCache Hits</div><div class="v" id="mSkills">0</div></div>
        </div>
      </div>

      <div class="card col-7" style="grid-column: span 7;">
        <h2>Model Gateway Configuration</h2>
        <label>Endpoint Base URL (blocks openai.com)</label>
        <input id="cfgUrl" placeholder="https://next-api.fazhiplus.com/v1" />
        <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;">
          <div><label>Director Model</label><input id="cfgDirector" placeholder="qwen4-35b-a3b" /></div>
          <div><label>Composer Model</label><input id="cfgComposer" placeholder="Qwen3.8-27B" /></div>
          <div><label>Visual Model (qwen3-vl blocked)</label><input id="cfgVisual" placeholder="deepseek-v4.1-flash" /></div>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1.6fr;gap:8px;">
          <div>
            <label>Visual Module Mode</label>
            <select id="cfgVisualEnabled">
              <option value="auto">Capability Glasses Pixel VLM (Auto · Recommended)</option>
              <option value="enabled">Force Pixel VLM Enabled</option>
              <option value="disabled">AX+OCR Semantic Fallback Only</option>
            </select>
          </div>
          <div>
            <label>Visual Module URL (Hot-Plug 5090 holo4-27b-nvfp4, optional)</label>
            <input id="cfgVisualUrl" placeholder="Blank = Capability Glasses Default · or http://5090-host:8000/v1 (holo4-27b-nvfp4)" />
          </div>
        </div>
        <label>API Key (leave blank to keep existing; never displayed in plain text)</label>
        <input id="cfgKey" type="password" placeholder="••••••••" />
        <div class="row">
          <button class="primary" onclick="saveConfig()">Save & Apply Hot</button>
          <button onclick="testConfig()">Test Latency (TTFT)</button>
          <span id="testOut" style="font-size:11.5px;color:var(--muted);"></span>
        </div>
      </div>

      <div class="card col-5" style="grid-column: span 5;">
        <h2>Session & Execution Modes</h2>
        <div class="toggle-row" style="margin-bottom:10px;">
          <button class="chip-btn" id="btnSpeedDefault" onclick="setSpeed('default')">Default Glide</button>
          <button class="chip-btn" id="btnSpeedFastest" onclick="setSpeed('fastest')">Fastest AX</button>
        </div>
        <div class="toggle-row" style="margin-bottom:10px;">
          <button class="chip-btn" id="btnCursorless" onclick="toggleMode('cursorless')">Cursorless</button>
          <button class="chip-btn" id="btnDryRun" onclick="toggleMode('dry_run')">Dry-Run</button>
          <button class="chip-btn" id="btnContinuous" onclick="toggleMode('continuous_execution')">Continuous</button>
        </div>
        <div class="toggle-row">
          <button class="chip-btn" id="btnVokie" onclick="setVoice('vokie')">☁️ Vokie QUIC</button>
          <button class="chip-btn" id="btnLocal" onclick="setVoice('local_duplex')">⚡️ Local Duplex</button>
        </div>
      </div>

      <div class="card col-6">
        <h2>Custom Instructions (Global Memory)</h2>
        <div class="row" style="margin-top:0;">
          <input id="prefInput" placeholder="e.g. 输出文档保持简洁专业中文" style="flex:1;" />
          <button class="primary" onclick="addPref()">Add</button>
        </div>
        <div class="list" id="prefList"></div>
      </div>

      <div class="card col-6">
        <h2>Per-App Notes (.app_notes.json)</h2>
        <div class="row" style="margin-top:0;">
          <input id="noteApp" placeholder="App (e.g. Mail)" style="width:120px;" />
          <input id="noteText" placeholder="Short rule (max 240 chars)" style="flex:1;" />
          <button class="primary" onclick="addAppNote()">Add</button>
        </div>
        <div class="list" id="noteList"></div>
      </div>
    </div>
  </div>
  <div class="toast" id="toast"></div>
<script>
const state = { cursorless:false, dry_run:false, continuous_execution:true, speed:'default', voice:'vokie' };
function toast(msg, isErr=false){
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.borderColor = isErr ? 'rgba(251,113,133,0.65)' : 'rgba(56,189,248,0.55)';
  el.style.display = 'block';
  setTimeout(()=> el.style.display='none', 2800);
}
async function refresh(){
  try {
    const [cfg, st, met, prefs, notes] = await Promise.all([
      fetch('/vlm-config').then(r=>r.json()),
      fetch('/status').then(r=>r.json()),
      fetch('/metrics').then(r=>r.json()),
      fetch('/preferences').then(r=>r.json()),
      fetch('/app-notes').then(r=>r.json()),
    ]);
    document.getElementById('cfgUrl').value = cfg.director_url || cfg.url || '';
    document.getElementById('cfgDirector').value = cfg.director_model || 'qwen4-35b-a3b';
    document.getElementById('cfgComposer').value = cfg.composer_model || 'Qwen3.8-27B';
    document.getElementById('cfgVisual').value = cfg.visual_model || 'deepseek-v4.1-flash';
    document.getElementById('cfgVisualEnabled').value = cfg.visual_enabled || 'auto';
    document.getElementById('cfgVisualUrl').value = cfg.visual_explicit_url ? (cfg.visual_url || '') : '';
    document.getElementById('bDirector').textContent = cfg.director_model || 'qwen4-35b-a3b';
    document.getElementById('bComposer').textContent = cfg.composer_model || 'Qwen3.8-27B';
    const vReady = (cfg.visual_module_status === 'capability_glasses_pixel_vlm_active' || cfg.visual_module_status === 'external_pixel_vlm_ready');
    document.getElementById('bVisual').textContent = vReady ? (cfg.visual_model || 'deepseek-v4.1-flash') : 'AX+OCR Semantic (' + (cfg.director_model || 'qwen4-35b-a3b') + ')';
    if (cfg.visual_module_status === 'external_pixel_vlm_ready') {
      document.getElementById('bVisualStatus').textContent = 'External Pixel VLM Ready · Clean Screen + 2× Retina ROI';
    } else if (cfg.visual_module_status === 'capability_glasses_pixel_vlm_active') {
      document.getElementById('bVisualStatus').textContent = 'Capability Glasses Active · Live Screen + 2× Retina ROI';
    } else {
      document.getElementById('bVisualStatus').textContent = 'AX+OCR Semantic Engine Active · Plug-in Slot Ready for 5090 Visual Module';
    }
    document.getElementById('bVisualStatus').style.color = vReady ? 'var(--mint)' : 'var(--cyan)';
    const blocked = (cfg.blocked_models || ['qwen3-vl']).join(', ');
    document.getElementById('bVisualBlocked').textContent = 'Isolated / Blocked: ' + blocked + ' 已隔离禁用';
    document.getElementById('modeBadge').textContent = 'Mode: ' + (st.session_mode || 'command');
    document.getElementById('mP50').textContent = (met.director_p50_ms || 0) + ' ms';
    document.getElementById('mP95').textContent = (met.director_p95_ms || 0) + ' ms';
    document.getElementById('mTurns').textContent = st.timeline_count || 0;
    document.getElementById('mSkills').textContent = met.skill_hits || 0;
    state.cursorless = !!st.cursorless;
    state.dry_run = !!st.dry_run;
    state.continuous_execution = st.continuous_execution !== false;
    state.speed = st.speed_profile || 'default';
    state.voice = st.voice_engine || 'vokie';
    renderToggles();
    renderPrefs(prefs.custom_instructions || []);
    renderNotes(notes.notes || {});
  } catch(e){
    document.getElementById('connPill').textContent = '● Offline';
    document.getElementById('connPill').style.color = '#FB7185';
  }
}
function renderToggles(){
  document.getElementById('btnCursorless').classList.toggle('on', state.cursorless);
  document.getElementById('btnDryRun').classList.toggle('on', state.dry_run);
  document.getElementById('btnContinuous').classList.toggle('on', state.continuous_execution);
  document.getElementById('btnSpeedDefault').classList.toggle('on', state.speed === 'default');
  document.getElementById('btnSpeedFastest').classList.toggle('on', state.speed === 'fastest');
  document.getElementById('btnVokie').classList.toggle('on', state.voice === 'vokie');
  document.getElementById('btnLocal').classList.toggle('on', state.voice === 'local_duplex');
}
function renderPrefs(list){
  const el = document.getElementById('prefList');
  el.innerHTML = list.length ? '' : '<div style="color:var(--muted);font-size:12px;">No custom instructions yet.</div>';
  list.forEach(p=>{
    const d = document.createElement('div'); d.className='item';
    d.innerHTML = '<span></span><button onclick="delPref('+JSON.stringify(p)+')">×</button>';
    d.querySelector('span').textContent = p;
    el.appendChild(d);
  });
}
function renderNotes(map){
  const el = document.getElementById('noteList');
  const keys = Object.keys(map || {});
  el.innerHTML = keys.length ? '' : '<div style="color:var(--muted);font-size:12px;">No per-app notes yet.</div>';
  keys.forEach(app=>{
    (map[app] || []).forEach((n, idx)=>{
      const d = document.createElement('div'); d.className='item';
      d.innerHTML = '<span></span><button onclick="delNote('+JSON.stringify(app)+','+idx+')">×</button>';
      d.querySelector('span').textContent = '['+app+'] ' + n;
      el.appendChild(d);
    });
  });
}
async function saveConfig(){
  const body = {
    url: document.getElementById('cfgUrl').value.trim(),
    director_url: document.getElementById('cfgUrl').value.trim(),
    director_model: document.getElementById('cfgDirector').value.trim(),
    composer_model: document.getElementById('cfgComposer').value.trim(),
    visual_model: document.getElementById('cfgVisual').value.trim(),
    visual_enabled: document.getElementById('cfgVisualEnabled').value,
    visual_url: document.getElementById('cfgVisualUrl').value.trim(),
    api_key: document.getElementById('cfgKey').value.trim(),
  };
  const r = await fetch('/vlm-config', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
  const j = await r.json();
  if(!r.ok){ toast(j.error || 'Save failed', true); return; }
  document.getElementById('cfgKey').value = '';
  toast('Saved & applied live');
  refresh();
}
async function testConfig(){
  document.getElementById('testOut').textContent = 'Testing...';
  const body = {
    url: document.getElementById('cfgUrl').value.trim(),
    model: document.getElementById('cfgDirector').value.trim(),
    api_key: document.getElementById('cfgKey').value.trim(),
  };
  const r = await fetch('/vlm-config/test', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
  const j = await r.json();
  document.getElementById('testOut').textContent = r.ok ? ('OK · TTFT ' + j.ttft_ms + 'ms / Total ' + j.total_ms + 'ms') : ('ERR: ' + (j.error || r.status));
}
async function toggleMode(k){
  const body = {}; body[k] = !state[k];
  await fetch('/mode', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
  refresh();
}
async function setSpeed(sp){
  await fetch('/mode', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({speed_profile: sp})});
  refresh();
}
async function setVoice(v){
  await fetch('/mode', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({voice_engine: v})});
  refresh();
}
async function resetMemory(){
  await fetch('/session/reset', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({clear_preferences:false})});
  toast('Short-term session memory reset');
  refresh();
}
async function addPref(){
  const v = document.getElementById('prefInput').value.trim();
  if(!v) return;
  await fetch('/preferences', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({instruction: v})});
  document.getElementById('prefInput').value = '';
  refresh();
}
async function delPref(p){
  await fetch('/preferences?instruction=' + encodeURIComponent(p), {method:'DELETE'});
  refresh();
}
async function addAppNote(){
  const app = document.getElementById('noteApp').value.trim();
  const note = document.getElementById('noteText').value.trim();
  if(!app || !note) return;
  const r = await fetch('/app-notes', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({app, note})});
  if(!r.ok){ const j = await r.json(); toast(j.error || 'Failed', true); return; }
  document.getElementById('noteText').value = '';
  refresh();
}
async function delNote(app, idx){
  await fetch('/app-notes?app=' + encodeURIComponent(app) + '&index=' + idx, {method:'DELETE'});
  refresh();
}
refresh();
setInterval(refresh, 4000);
</script>
</body>
</html>`
