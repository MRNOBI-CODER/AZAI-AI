from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from config import Config
from database import db

web_app = FastAPI(title=f"{Config.APP_NAME} Verification Server")


class VerifyPayload(BaseModel):
    token: str
    fingerprint: str


@web_app.get("/")
async def health():
    return {
        "status": "online",
        "app": Config.APP_NAME,
        "version": Config.APP_VERSION,
        "providers": Config.active_providers(),
    }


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
