from urllib.parse import quote as _url_quote

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from config import Config
from database import db
from services.ai_router import generate_reply
import base64 as _b64
from services.tools import generate_image, get_reel_stream_info

web_app = FastAPI(title=f"{Config.APP_NAME} Studio & Verification Server")


class VerifyPayload(BaseModel):
    token: str
    fingerprint: str


class InstructionsPayload(BaseModel):
    uid: int
    instructions: str


class ChatPayload(BaseModel):
    uid: int
    message: str


class ReelPayload(BaseModel):
    url: str


@web_app.get("/")
async def health():
    return {
        "status": "online",
        "app": Config.APP_NAME,
        "version": Config.APP_VERSION,
        "providers": Config.active_providers(),
    }


# ===========================================================================
# 1. Live Hosted AI Websites (/s/{slug})
# ===========================================================================
@web_app.get("/s/{slug}", response_class=HTMLResponse)
async def serve_hosted_site(slug: str):
    site = await db.get_site(slug)
    if not site:
        return HTMLResponse(
            "<h2 style='font-family:sans-serif;text-align:center;margin-top:60px;color:#94a3b8;background:#07090f;padding:40px;'>"
            "404 — AZAI Site Not Found or Deleted.</h2>",
            status_code=404,
        )
    return HTMLResponse(site["html"])


# ===========================================================================
# 2. Jarvis HUD Command Center — Dark Telegram Mini App (/studio)
# ===========================================================================
@web_app.get("/studio", response_class=HTMLResponse)
async def azai_studio_page(uid: int = Query(default=0)):
    providers_js = ", ".join(f'"{p}"' for p in Config.active_providers())
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
<title>{Config.APP_NAME} Command Center</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  :root {{
    --bg: #05070d; --card: rgba(15, 21, 36, 0.88); --border: rgba(56, 189, 248, 0.18);
    --text: #f8fafc; --muted: #94a3b8; --cyan: #38bdf8; --indigo: #818cf8; --green: #34d399;
  }}
  * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
  body {{
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, sans-serif;
    background: radial-gradient(circle at top right, rgba(56,189,248,0.12), transparent 45%),
                radial-gradient(circle at bottom left, rgba(129,140,248,0.12), transparent 45%), var(--bg);
    color: var(--text); padding: 16px 14px 88px; min-height: 100vh;
  }}
  .header {{
    display: flex; align-items: center; justify-content: space-between;
    margin-bottom: 16px; padding-bottom: 12px; border-bottom: 1px solid var(--border);
  }}
  .brand {{ font-size: 20px; font-weight: 800; letter-spacing: 1.2px; background: linear-gradient(90deg, var(--cyan), var(--indigo)); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }}
  .pill {{ font-size: 11px; font-weight: 700; padding: 4px 10px; border-radius: 999px; background: rgba(56,189,248,0.14); color: var(--cyan); border: 1px solid rgba(56,189,248,0.35); }}
  .card {{
    background: var(--card); border: 1px solid var(--border); border-radius: 18px;
    padding: 16px; margin-bottom: 14px; backdrop-filter: blur(14px);
    box-shadow: 0 10px 30px rgba(0,0,0,0.45);
  }}
  .card h3 {{ margin: 0 0 12px; font-size: 12px; color: var(--cyan); text-transform: uppercase; letter-spacing: 1.1px; }}
  .hud-row {{ display: flex; align-items: center; gap: 16px; }}
  .ring-wrap {{ position: relative; width: 88px; height: 88px; flex-shrink: 0; }}
  .ring-wrap svg {{ transform: rotate(-90deg); width: 88px; height: 88px; }}
  .ring-center {{ position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; font-size: 15px; font-weight: 800; }}
  .ring-sub {{ font-size: 9px; color: var(--muted); text-transform: uppercase; }}
  .hud-info {{ flex: 1; }}
  .hud-name {{ font-size: 16px; font-weight: 700; margin-bottom: 4px; }}
  .hud-meta {{ font-size: 12px; color: var(--muted); line-height: 1.5; }}
  .engine-chips {{ display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }}
  .chip {{ font-size: 11px; padding: 4px 9px; border-radius: 99px; background: rgba(52,211,153,0.12); color: var(--green); border: 1px solid rgba(52,211,153,0.28); }}
  .tool-grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; }}
  .tool-card {{
    background: rgba(10, 14, 26, 0.9); border: 1px solid var(--border); border-radius: 14px;
    padding: 13px; cursor: pointer; transition: transform 0.15s, border-color 0.15s;
  }}
  .tool-card:active {{ transform: scale(0.97); border-color: var(--cyan); }}
  .tool-ico {{ font-size: 20px; margin-bottom: 6px; }}
  .tool-title {{ font-size: 13px; font-weight: 700; color: var(--text); }}
  .tool-cmd {{ font-size: 11px; color: var(--cyan); margin-top: 2px; font-family: monospace; }}
  .site-item {{
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 12px; border-radius: 12px; background: rgba(10,14,26,0.9); border: 1px solid var(--border); margin-bottom: 8px;
  }}
  .site-title {{ font-size: 14px; font-weight: 600; }}
  .site-sub {{ font-size: 11px; color: var(--muted); margin-top: 2px; }}
  .btn-row {{ display: flex; gap: 6px; }}
  .btn {{
    padding: 7px 12px; border-radius: 10px; border: none; font-size: 12px; font-weight: 600;
    cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; justify-content: center;
  }}
  .btn-primary {{ background: linear-gradient(135deg, #0284c7, #4f46e5); color: #fff; }}
  .btn-ghost {{ background: rgba(56,189,248,0.12); color: var(--cyan); border: 1px solid rgba(56,189,248,0.3); }}
  .btn-danger {{ background: rgba(239,68,68,0.15); color: #f87171; border: 1px solid rgba(239,68,68,0.3); }}
  textarea {{
    width: 100%; min-height: 120px; background: rgba(10,14,26,0.95); color: var(--text);
    border: 1px solid var(--border); border-radius: 12px; padding: 12px; font-size: 13px; resize: vertical;
  }}
  .fact {{ padding: 9px 11px; border-radius: 10px; background: rgba(10,14,26,0.9); border: 1px solid var(--border); font-size: 13px; margin-bottom: 6px; }}
  .preview-modal {{
    position: fixed; inset: 0; background: rgba(5,7,13,0.96); z-index: 100; display: none;
    flex-direction: column; padding: 12px;
  }}
  .preview-bar {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }}
  .preview-frame {{ flex: 1; width: 100%; border: 1px solid var(--border); border-radius: 14px; background: #fff; }}
  .tabs {{
    position: fixed; bottom: 0; left: 0; right: 0; background: rgba(7,10,18,0.95); backdrop-filter: blur(14px);
    border-top: 1px solid var(--border); display: flex; justify-content: space-around; padding: 10px 6px;
  }}
  .tab {{ color: var(--muted); font-size: 11px; font-weight: 700; padding: 7px 11px; border-radius: 10px; cursor: pointer; }}
  .tab.active {{ color: var(--cyan); background: rgba(56,189,248,0.14); }}
  .panel {{ display: none; }}
  .panel.active {{ display: block; }}
  #toast {{ position: fixed; top: 14px; left: 50%; transform: translateX(-50%); background: #0f172a; color: #fff; padding: 8px 16px; border-radius: 99px; font-size: 12px; display: none; border: 1px solid var(--cyan); z-index: 120; }}
  .chat-box {{ max-height: 52vh; overflow-y: auto; display: flex; flex-direction: column; gap: 8px; margin-bottom: 10px; padding-right: 4px; }}
  .msg {{ padding: 10px 12px; border-radius: 13px; font-size: 13px; line-height: 1.45; white-space: pre-wrap; max-width: 88%; }}
  .msg-user {{ align-self: flex-end; background: linear-gradient(135deg, #0284c7, #4f46e5); color: #fff; }}
  .msg-ai {{ align-self: flex-start; background: rgba(15,23,42,0.95); border: 1px solid var(--border); color: var(--text); }}
  .input-row {{ display: flex; gap: 8px; }}
  input[type="text"], input[type="url"] {{
    flex: 1; background: rgba(10,14,26,0.95); color: var(--text);
    border: 1px solid var(--border); border-radius: 12px; padding: 11px 12px; font-size: 13px; outline: none;
  }}
  video.reel-video {{ width: 100%; max-height: 62vh; border-radius: 14px; background: #000; border: 1px solid var(--border); margin-top: 12px; }}
</style>
</head>
<body>
<div id="toast"></div>
<div class="header">
  <div class="brand">𝐀𝐙𝐀𝐈 HUD</div>
  <div class="pill" id="planBadge">v{Config.APP_VERSION}</div>
</div>

<!-- TAB 1: JARVIS HUD + 1-TAP TOOL LAUNCHER -->
<div id="panel-hud" class="panel active">
  <div class="card">
    <h3>⚡ Live Core Telemetry</h3>
    <div class="hud-row">
      <div class="ring-wrap">
        <svg viewBox="0 0 88 88">
          <circle cx="44" cy="44" r="36" stroke="#1e293b" stroke-width="7" fill="none"/>
          <circle id="ringArc" cx="44" cy="44" r="36" stroke="url(#grad)" stroke-width="7" fill="none"
                  stroke-linecap="round" stroke-dasharray="226.2" stroke-dashoffset="226.2" style="transition: stroke-dashoffset 0.6s ease;"/>
          <defs><linearGradient id="grad" x1="0%" y1="0%" x2="100%" y2="0%"><stop offset="0%" stop-color="#38bdf8"/><stop offset="100%" stop-color="#818cf8"/></linearGradient></defs>
        </svg>
        <div class="ring-center"><span id="ringPct">—</span><span class="ring-sub">Credits</span></div>
      </div>
      <div class="hud-info">
        <div class="hud-name" id="userName">Connecting...</div>
        <div class="hud-meta" id="creditsDetail">Loading live quota...</div>
        <div class="hud-meta" id="refCount">Referrals: 0 • Sites: 0</div>
      </div>
    </div>
    <div class="engine-chips" id="enginesBox"></div>
  </div>

  <div class="card">
    <h3>🚀 1-Tap Tool Launcher (Tap to Copy Command)</h3>
    <div class="tool-grid">
      <div class="tool-card" onclick="copyCmd('/site neon gaming portfolio')"><div class="tool-ico">🌐</div><div class="tool-title">Live Site Builder</div><div class="tool-cmd">/site &lt;idea&gt;</div></div>
      <div class="tool-card" onclick="copyCmd('/xray https://example.com')"><div class="tool-ico">🧬</div><div class="tool-title">REA + SEO X-Ray</div><div class="tool-cmd">/xray &lt;url&gt;</div></div>
      <div class="tool-card" onclick="copyCmd('/voice Bhai aaj ka plan solid hai')"><div class="tool-ico">🎙️</div><div class="tool-title">Voice Studio MP3</div><div class="tool-cmd">/voice &lt;text&gt;</div></div>
      <div class="tool-card" onclick="copyCmd('/img cyberpunk wolf in rain')"><div class="tool-ico">🎨</div><div class="tool-title">HD FLUX Studio</div><div class="tool-cmd">/img &lt;prompt&gt;</div></div>
      <div class="tool-card" onclick="copyCmd('/ppt Cyber Security Basics')"><div class="tool-ico">📊</div><div class="tool-title">PowerPoint Deck</div><div class="tool-cmd">/ppt &lt;topic&gt;</div></div>
      <div class="tool-card" onclick="copyCmd('/pdf Python Cheat Sheet')"><div class="tool-ico">📄</div><div class="tool-title">PDF Notes Maker</div><div class="tool-cmd">/pdf &lt;topic&gt;</div></div>
      <div class="tool-card" onclick="copyCmd('/edit MAPPA anime style')"><div class="tool-ico">✨</div><div class="tool-title">FLUX.2 Photo Edit</div><div class="tool-cmd">/edit &lt;prompt&gt;</div></div>
      <div class="tool-card" onclick="copyCmd('/reels anime')"><div class="tool-ico">🎬</div><div class="tool-title">No-Login Reels</div><div class="tool-cmd">/reels &lt;topic&gt;</div></div>
    </div>
  </div>
</div>

<!-- TAB 2: LIVE AI CHAT -->
<div id="panel-chat" class="panel">
  <div class="card">
    <h3>💬 AZAI Live Chat</h3>
    <div id="chatBox" class="chat-box">
      <div class="msg msg-ai">Bol, kya scene hai? Seedha pooch — main yahin hoon.</div>
    </div>
    <div class="input-row">
      <input id="chatInput" type="text" placeholder="Ask AZAI anything... (or /img neon sukuna)" onkeydown="if(event.key==='Enter')sendChat()" />
      <button class="btn btn-primary" onclick="sendChat()">Send</button>
    </div>
  </div>
</div>

<!-- TAB 3: NO-LOGIN INSTAGRAM REELS PLAYER -->
<div id="panel-reels" class="panel">
  <div class="card">
    <h3>🎬 No-Login Instagram Reel Player</h3>
    <div class="site-sub" style="margin-bottom:10px;">Paste any public Instagram Reel link — watch or download with ZERO Instagram login.</div>
    <div class="input-row">
      <input id="reelUrlInput" type="url" placeholder="https://www.instagram.com/reel/..." />
      <button class="btn btn-primary" onclick="loadReel()">Watch</button>
    </div>
    <div id="reelStatus" class="site-sub" style="margin-top:10px;"></div>
    <div id="reelPlayerBox"></div>
  </div>
</div>

<!-- TAB 4: MY HOSTED SITES + BUILT-IN PREVIEWER -->
<div id="panel-sites" class="panel">
  <div class="card">
    <h3>🌐 My Live Hosted Sites</h3>
    <div id="sitesList"><div class="site-sub">Loading your sites...</div></div>
  </div>
</div>

<!-- TAB 3: CUSTOM INSTRUCTIONS + MEMORY -->
<div id="panel-brain" class="panel">
  <div class="card">
    <h3>⚙️ Custom AI Instructions</h3>
    <div class="site-sub" style="margin-bottom:10px;">Set personal rules AZAI follows automatically in every chat.</div>
    <textarea id="instInput" placeholder="Example: Always reply in crisp Hinglish under 4 lines, focus on Python & FastAPI..."></textarea>
    <div style="margin-top:10px; display:flex; gap:8px;">
      <button class="btn btn-primary" style="flex:1; padding:11px;" onclick="saveInst()">Save Rules</button>
      <button class="btn btn-danger" onclick="clearInst()">Clear</button>
    </div>
  </div>
  <div class="card">
    <h3>🧠 Permanent Memory</h3>
    <div id="memoryList"><div class="site-sub">No facts saved yet. Use /remember in chat.</div></div>
  </div>
</div>

<!-- BUILT-IN LIVE SITE PREVIEW MODAL -->
<div id="previewModal" class="preview-modal">
  <div class="preview-bar">
    <strong id="previewTitle" style="font-size:14px;color:var(--cyan);">Live Preview</strong>
    <div class="btn-row">
      <a id="previewOpenExt" class="btn btn-ghost" href="#" target="_blank">External ↗</a>
      <button class="btn btn-danger" onclick="closePreview()">Close ✕</button>
    </div>
  </div>
  <iframe id="previewFrame" class="preview-frame" sandbox="allow-scripts allow-forms allow-same-origin"></iframe>
</div>

<div class="tabs">
  <div class="tab active" onclick="switchTab('hud', this)">⚡ HUD</div>
  <div class="tab" onclick="switchTab('chat', this)">💬 Chat</div>
  <div class="tab" onclick="switchTab('reels', this)">🎬 Reels</div>
  <div class="tab" onclick="switchTab('sites', this)">🌐 Sites</div>
  <div class="tab" onclick="switchTab('brain', this)">🧠 Brain</div>
</div>

<script>
const tg = window.Telegram && window.Telegram.WebApp;
if (tg) {{ tg.ready(); tg.expand(); }}
const UID = (tg && tg.initDataUnsafe && tg.initDataUnsafe.user && tg.initDataUnsafe.user.id) || {uid};
const ENGINES = [{providers_js}];

document.getElementById('enginesBox').innerHTML = (ENGINES.length ? ENGINES : ['AZAI Core'])
  .map(e => `<span class="chip">● ${{e}}</span>`).join('');

function toast(msg) {{
  const t = document.getElementById('toast');
  t.textContent = msg; t.style.display = 'block';
  setTimeout(() => t.style.display = 'none', 2200);
}}

function copyCmd(cmd) {{
  if (navigator.clipboard) navigator.clipboard.writeText(cmd).catch(() => {{}});
  toast('Copied: ' + cmd);
}}

function switchTab(id, el) {{
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.getElementById('panel-' + id).classList.add('active');
  el.classList.add('active');
}}

function openPreview(slug, title) {{
  const url = '/s/' + slug;
  document.getElementById('previewTitle').textContent = title;
  document.getElementById('previewFrame').src = url;
  document.getElementById('previewOpenExt').href = url;
  document.getElementById('previewModal').style.display = 'flex';
}}

function closePreview() {{
  document.getElementById('previewModal').style.display = 'none';
  document.getElementById('previewFrame').src = 'about:blank';
}}

async function loadData() {{
  if (!UID) {{
    document.getElementById('userName').textContent = 'Open via Telegram Bot';
    document.getElementById('sitesList').innerHTML = '<div class="site-sub">Launch AZAI Studio from your Telegram bot to load your account.</div>';
    return;
  }}
  const res = await fetch('/api/studio/me?uid=' + UID);
  const d = await res.json();
  if (!d.ok) return;

  document.getElementById('planBadge').textContent = d.plan;
  const pct = d.unlimited ? 100 : Math.min(100, Math.round((d.credits / Math.max(1, d.credits_max)) * 100));
  document.getElementById('ringPct').textContent = d.unlimited ? '∞' : (pct + '%');
  document.getElementById('ringArc').style.strokeDashoffset = (226.2 * (1 - pct / 100)).toFixed(1);
  document.getElementById('userName').textContent = d.full_name || ('ID ' + UID);
  document.getElementById('creditsDetail').textContent = d.unlimited ? 'Unlimited VIP/Owner Access' : `${{d.credits}} / ${{d.credits_max}} Credits Left`;
  document.getElementById('refCount').textContent = `Referrals: ${{d.referrals || 0}} • Hosted Sites: ${{(d.sites || []).length}}`;
  document.getElementById('instInput').value = d.custom_instructions || '';

  const sl = document.getElementById('sitesList');
  if (!d.sites || d.sites.length === 0) {{
    sl.innerHTML = '<div class="site-sub">No hosted sites yet. Use <b>/site neon portfolio</b> in chat!</div>';
  }} else {{
    sl.innerHTML = d.sites.map(s => `
      <div class="site-item">
        <div>
          <div class="site-title">${{s.title}}</div>
          <div class="site-sub">/s/${{s.slug}} • ${{s.views || 0}} views</div>
        </div>
        <div class="btn-row">
          <button class="btn btn-primary" onclick="openPreview('${{s.slug}}', '${{s.title.replace(/'/g, '')}}')">Preview</button>
          <button class="btn btn-danger" onclick="delSite('${{s.slug}}')">✕</button>
        </div>
      </div>
    `).join('');
  }}

  const ml = document.getElementById('memoryList');
  if (d.facts && d.facts.length > 0) {{
    ml.innerHTML = d.facts.map(f => `<div class="fact">• ${{f}}</div>`).join('');
  }}
}}

async function saveInst() {{
  const val = document.getElementById('instInput').value.trim();
  const res = await fetch('/api/studio/instructions', {{
    method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
    body: JSON.stringify({{ uid: UID, instructions: val }})
  }});
  const d = await res.json();
  toast(d.ok ? 'Custom rules saved!' : 'Save failed');
}}

async function clearInst() {{
  document.getElementById('instInput').value = '';
  await saveInst();
}}

async function delSite(slug) {{
  const res = await fetch(`/api/studio/sites/${{slug}}?uid=${{UID}}`, {{ method: 'DELETE' }});
  const d = await res.json();
  if (d.ok) {{ toast('Site deleted'); loadData(); }}
}}

async function sendChat() {{
  const inp = document.getElementById('chatInput');
  const box = document.getElementById('chatBox');
  const text = inp.value.trim();
  if (!text) return;
  inp.value = '';
  const uDiv = document.createElement('div');
  uDiv.className = 'msg msg-user';
  uDiv.textContent = text;
  box.appendChild(uDiv);
  const aDiv = document.createElement('div');
  aDiv.className = 'msg msg-ai';
  aDiv.textContent = 'Thinking...';
  box.appendChild(aDiv);
  box.scrollTop = box.scrollHeight;
  try {{
    const res = await fetch('/api/studio/chat', {{
      method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ uid: UID, message: text }})
    }});
    const d = await res.json();
    if (d.ok && d.image_b64) {{
      aDiv.innerHTML = `<div style="margin-bottom:6px;">🎨 <b>FLUX HD Ready</b></div><img src="data:image/png;base64,${{d.image_b64}}" style="width:100%;border-radius:10px;border:1px solid var(--border);"/><div style="margin-top:6px;"><a class="btn btn-primary" href="data:image/png;base64,${{d.image_b64}}" download="azai_hd.png">⬇️ Download PNG</a></div>`;
    }} else {{
      aDiv.textContent = d.ok ? d.reply : (d.message || 'AI busy right now.');
    }}
  }} catch (e) {{
    aDiv.textContent = 'Network error. Please retry.';
  }}
  box.scrollTop = box.scrollHeight;
}}

async function loadReel() {{
  const url = document.getElementById('reelUrlInput').value.trim();
  const st = document.getElementById('reelStatus');
  const box = document.getElementById('reelPlayerBox');
  if (!url) {{ toast('Paste a Reel URL first'); return; }}
  st.textContent = 'Fetching Reel without login...';
  box.innerHTML = '';
  try {{
    const res = await fetch('/api/studio/reel', {{
      method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ url }})
    }});
    const d = await res.json();
    if (d.ok && d.proxy_url) {{
      st.textContent = d.title || 'Reel Ready';
      box.innerHTML = `
        <video class="reel-video" controls autoplay playsinline src="${{d.proxy_url}}"></video>
        <div style="margin-top:10px;display:flex;gap:8px;">
          <a class="btn btn-primary" style="flex:1;padding:10px;" href="${{d.proxy_url}}" download="azai_reel.mp4">⬇️ Download MP4</a>
          <a class="btn btn-ghost" href="${{d.embed_url}}" target="_blank">Embed ↗</a>
        </div>`;
    }} else if (d.embed_url) {{
      st.textContent = 'Direct stream blocked — opening No-Login Embed fallback:';
      box.innerHTML = `<iframe src="${{d.embed_url}}" style="width:100%;height:520px;border:1px solid var(--border);border-radius:14px;background:#000;margin-top:10px;" allowfullscreen></iframe>`;
    }} else {{
      st.textContent = d.message || 'Could not load this Reel (private or invalid link).';
    }}
  }} catch (e) {{
    st.textContent = 'Network error while fetching Reel.';
  }}
}}

loadData();
</script>
</body>
</html>"""
    return HTMLResponse(html)


@web_app.get("/api/studio/me")
async def api_studio_me(uid: int = Query(...)):
    user = await db.get_user(uid)
    if not user:
        return JSONResponse({"ok": False, "message": "User not found"}, status_code=404)
    user = await db.check_and_reset_quota(user)
    unlimited = (uid == Config.OWNER_ID) or bool(user.get("is_vip"))
    plan = "OWNER" if uid == Config.OWNER_ID else ("VIP" if user.get("is_vip") else str(user.get("plan", "free")).upper())
    sites = await db.list_user_sites(uid, limit=25)
    return JSONResponse({
        "ok": True,
        "full_name": user.get("full_name", "AZAI User"),
        "plan": plan,
        "unlimited": unlimited,
        "credits": user.get("credits", 0),
        "credits_max": user.get("credits_max", 500),
        "referrals": user.get("referrals_count", 0),
        "custom_instructions": user.get("custom_instructions", ""),
        "facts": user.get("facts") or [],
        "sites": [
            {"slug": s["slug"], "title": s.get("title", "AZAI Site"), "views": s.get("views", 0)}
            for s in sites
        ],
    })


@web_app.post("/api/studio/instructions")
async def api_studio_instructions(payload: InstructionsPayload):
    await db.set_custom_instructions(payload.uid, payload.instructions[:2000])
    return JSONResponse({"ok": True})


@web_app.delete("/api/studio/sites/{slug}")
async def api_studio_delete_site(slug: str, uid: int = Query(...)):
    ok = await db.delete_site(uid, slug)
    return JSONResponse({"ok": ok})


@web_app.post("/api/studio/chat")
async def api_studio_chat(payload: ChatPayload):
    msg = (payload.message or "").strip()[:2000]
    if not msg:
        return JSONResponse({"ok": False, "message": "Empty message"}, status_code=400)
    if msg.lower().startswith("/img "):
        prompt = msg[5:].strip()
        if prompt:
            try:
                img_bytes = await generate_image(prompt)
                return JSONResponse({"ok": True, "image_b64": _b64.b64encode(img_bytes).decode("ascii")})
            except Exception:
                return JSONResponse({"ok": False, "message": "FLUX image engine is busy right now."}, status_code=503)
    user = await db.get_user(payload.uid) if payload.uid else None
    is_own = bool(payload.uid and payload.uid == Config.OWNER_ID)
    try:
        history = await db.get_history(payload.uid, limit=8) if user else []
        history.append({"role": "user", "content": msg})
        reply, _ = await generate_reply(
            history,
            is_owner=is_own,
            user_memory=(user.get("facts") or []) if user else [],
            preferred_lang=(user.get("preferred_lang") or "hinglish") if user else "hinglish",
            custom_instructions=(user.get("custom_instructions") or "") if user else "",
        )
        if user:
            await db.append_history(payload.uid, "user", msg)
            await db.append_history(payload.uid, "assistant", reply)
        return JSONResponse({"ok": True, "reply": reply})
    except Exception:
        return JSONResponse({"ok": False, "message": "AI servers are busy right now."}, status_code=503)


@web_app.post("/api/studio/reel")
async def api_studio_reel(payload: ReelPayload):
    url = (payload.url or "").strip()
    if not url.startswith("http"):
        return JSONResponse({"ok": False, "message": "Please paste a valid Instagram Reel URL."}, status_code=400)
    info = await get_reel_stream_info(url)
    vurl = info.get("video_url") or ""
    if vurl.startswith("http"):
        proxy_url = f"/api/studio/reel-proxy?src={_url_quote(vurl, safe='')}"
        return JSONResponse({
            "ok": True,
            "title": info.get("title") or "Instagram Reel",
            "proxy_url": proxy_url,
            "embed_url": info.get("embed_url") or url,
        })
    return JSONResponse({
        "ok": False,
        "embed_url": info.get("embed_url") or "",
        "message": "Direct stream unavailable. Showing embed fallback.",
    })


@web_app.get("/api/studio/reel-proxy")
async def api_studio_reel_proxy(src: str = Query(...)):
    if not src.startswith("http"):
        return JSONResponse({"ok": False}, status_code=400)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.instagram.com/",
    }

    async def _stream():
        async with httpx.AsyncClient(timeout=45, follow_redirects=True) as client:
            async with client.stream("GET", src, headers=headers) as resp:
                async for chunk in resp.aiter_bytes(65536):
                    yield chunk

    return StreamingResponse(_stream(), media_type="video/mp4")


# ===========================================================================
# 3. Anti-Abuse Device Verification (/verify/{token})
# ===========================================================================
@web_app.get("/verify/{token}", response_class=HTMLResponse)
async def verify_page(token: str):
    session = await db.get_otp_by_token(token)
    if not session:
        return HTMLResponse(
            "<h2 style='font-family:sans-serif;text-align:center;margin-top:60px;'>"
            "Invalid or expired verification link. Please run /verify again in Telegram.</h2>",
            status_code=404,
        )
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{Config.APP_NAME} Device Verification</title>
<style>
  body {{
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: #0b0d12; color: #f1f5f9; display: flex; align-items: center;
    justify-content: center; min-height: 100vh; padding: 20px;
  }}
  .card {{
    background: #141824; border: 1px solid #262d40; border-radius: 16px;
    padding: 32px; max-width: 420px; width: 100%; text-align: center;
    box-shadow: 0 20px 50px rgba(0,0,0,0.5);
  }}
  h1 {{ margin: 0 0 8px; font-size: 24px; letter-spacing: 1px; color: #38bdf8; }}
  p {{ color: #94a3b8; font-size: 14px; line-height: 1.5; }}
  button {{
    margin-top: 20px; width: 100%; padding: 14px; border: none; border-radius: 10px;
    background: linear-gradient(135deg, #2563eb, #06b6d4); color: white;
    font-size: 15px; font-weight: 600; cursor: pointer;
  }}
  button:disabled {{ opacity: 0.6; cursor: not-allowed; }}
  #status {{ margin-top: 16px; font-size: 14px; font-weight: 500; }}
  .ok {{ color: #4ade80; }}
  .err {{ color: #f87171; }}
</style>
</head>
<body>
  <div class="card">
    <h1>{Config.APP_NAME} Security Check</h1>
    <p>One-tap anti-abuse verification. No passwords or Google login required.</p>
    <button id="btn" onclick="runVerify()">Verify My Device</button>
    <div id="status"></div>
  </div>
<script>
async function getFingerprint() {{
  const canvas = document.createElement('canvas');
  const ctx = canvas.getContext('2d');
  ctx.textBaseline = 'top';
  ctx.font = '14px Arial';
  ctx.fillText('AZAI-FP-CHECK', 2, 2);
  const raw = [
    navigator.userAgent,
    navigator.language,
    screen.width + 'x' + screen.height + 'x' + screen.colorDepth,
    Intl.DateTimeFormat().resolvedOptions().timeZone,
    navigator.hardwareConcurrency || '',
    navigator.deviceMemory || '',
    canvas.toDataURL()
  ].join('|');
  const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(raw));
  return Array.from(new Uint8Array(buf)).map(b => b.toString(16).padStart(2, '0')).join('');
}}

async function runVerify() {{
  const btn = document.getElementById('btn');
  const status = document.getElementById('status');
  btn.disabled = true;
  status.className = '';
  status.textContent = 'Checking device integrity...';
  try {{
    const fp = await getFingerprint();
    const res = await fetch('/api/verify-device', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ token: '{token}', fingerprint: fp }})
    }});
    const data = await res.json();
    if (res.ok && data.ok) {{
      status.className = 'ok';
      status.textContent = 'Device verified! Return to Telegram and enter your 6-digit OTP.';
    }} else {{
      status.className = 'err';
      status.textContent = data.message || 'Verification blocked.';
    }}
  }} catch (e) {{
    status.className = 'err';
    status.textContent = 'Network error. Please try again.';
    btn.disabled = false;
  }}
}}
</script>
</body>
</html>"""
    return HTMLResponse(html)


@web_app.post("/api/verify-device")
async def api_verify_device(payload: VerifyPayload, request: Request):
    session = await db.get_otp_by_token(payload.token)
    if not session:
        return JSONResponse({"ok": False, "message": "Session expired."}, status_code=404)

    forwarded = request.headers.get("x-forwarded-for", "")
    ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "")

    allowed, reason = await db.check_and_register_device(
        session["user_id"], payload.fingerprint, ip
    )
    if not allowed:
        return JSONResponse({"ok": False, "message": reason}, status_code=403)

    await db.mark_otp_device_verified(payload.token)
    return JSONResponse({"ok": True, "message": "Device verified."})
