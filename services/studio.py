import io
import json
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

import httpx

from services.ai_router import generate_reply


# ===========================================================================
# 1. AI Website Builder (/site) — Single-File Responsive HTML/CSS/JS
# ===========================================================================
async def generate_website_html(prompt: str, reference_context: str = "") -> tuple[str, str]:
    """Generates a complete, production-ready single-file HTML/CSS/JS website."""
    ref_block = f"\n\nDesign/Structure Inspiration (build 100% original code, never copy text/brand):\n{reference_context}" if reference_context else ""
    sys_msg = (
        "Build a complete, stunning, single-file responsive HTML5 website/web app for the request below.\n"
        "RULES:\n"
        "1. Output ONLY raw valid HTML starting with <!DOCTYPE html> and ending with </html>. No markdown fences, no commentary.\n"
        "2. Embed all CSS inside <style> and all JavaScript inside <script>. Use modern dark or sleek UI, smooth animations, Google Fonts, mobile-first responsiveness, and real working interactivity.\n"
        "3. Include a clean <title> tag matching the project.\n"
        f"REQUEST: {prompt}{ref_block}"
    )
    raw, _ = await generate_reply(
        [{"role": "user", "content": sys_msg}],
        is_owner=False,
        preferred_lang="english",
    )
    # Strip markdown fences if model wrapped output
    cleaned = raw.strip()
    fence = re.search(r"```(?:html)?\s*(<!DOCTYPE[\s\S]*?</html>)\s*```", cleaned, re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    else:
        doc_match = re.search(r"(<!DOCTYPE[\s\S]*?</html>|<html[\s\S]*?</html>)", cleaned, re.IGNORECASE)
        if doc_match:
            cleaned = doc_match.group(1).strip()

    if "<html" not in cleaned.lower():
        raise RuntimeError("AI could not generate valid HTML for this prompt. Please try a clearer description.")

    title_m = re.search(r"<title[^>]*>(.*?)</title>", cleaned, re.IGNORECASE | re.DOTALL)
    title = re.sub(r"\s+", " ", title_m.group(1)).strip()[:60] if title_m else prompt[:50].strip()
    return title or "AZAI Site", cleaned


# ===========================================================================
# 2. REA + OpenSEO Hybrid Website Inspector (/xray <url>)
# ===========================================================================
class _XRayParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_title = False
        self.in_h1 = False
        self.in_h2 = False
        self.title = ""
        self.meta: dict[str, str] = {}
        self.h1s: list[str] = []
        self.h2_count = 0
        self.scripts: list[str] = []
        self.links: list[str] = []
        self.img_total = 0
        self.img_missing_alt = 0
        self._buf = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        t = tag.lower()
        ad = {k.lower(): (v or "") for k, v in attrs}
        if t == "title":
            self.in_title = True
            self._buf = ""
        elif t == "h1":
            self.in_h1 = True
            self._buf = ""
        elif t == "h2":
            self.h2_count += 1
        elif t == "meta":
            key = (ad.get("name") or ad.get("property") or "").lower().strip()
            val = ad.get("content", "").strip()
            if key and val:
                self.meta[key] = val
        elif t == "script":
            src = ad.get("src", "").strip()
            if src:
                self.scripts.append(src)
        elif t == "link":
            href = ad.get("href", "").strip()
            if href:
                self.links.append(href)
        elif t == "img":
            self.img_total += 1
            if not ad.get("alt", "").strip():
                self.img_missing_alt += 1

    def handle_data(self, data: str):
        if self.in_title or self.in_h1:
            self._buf += data

    def handle_endtag(self, tag: str):
        t = tag.lower()
        if t == "title" and self.in_title:
            self.in_title = False
            self.title = re.sub(r"\s+", " ", self._buf).strip()[:120]
        elif t == "h1" and self.in_h1:
            self.in_h1 = False
            txt = re.sub(r"\s+", " ", self._buf).strip()[:100]
            if txt:
                self.h1s.append(txt)


async def xray_website(url: str) -> dict[str, Any]:
    """Inspects a public webpage for tech stack, colors, fonts, and SEO audit score."""
    clean_url = url.strip()
    if not clean_url.startswith(("http://", "https://")):
        clean_url = "https://" + clean_url
    parsed = urlparse(clean_url)
    if not parsed.netloc or "." not in parsed.netloc:
        raise RuntimeError("Invalid URL. Send a full public link like https://example.com")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    async with httpx.AsyncClient(timeout=18, follow_redirects=True) as client:
        r = await client.get(clean_url, headers=headers)
        r.raise_for_status()
        html = r.text[:350000]
        final_url = str(r.url)
        resp_headers = {k.lower(): v for k, v in r.headers.items()}

    p = _XRayParser()
    p.feed(html)

    low_html = html.lower()
    all_assets = " ".join(p.scripts + p.links).lower()

    # Tech Stack Detection (evidence-based)
    stack = []
    checks = [
        ("Next.js", "__next_data__" in low_html or "/_next/" in all_assets),
        ("React", "react" in all_assets or "data-reactroot" in low_html),
        ("Vue.js", "vue" in all_assets or "data-v-" in low_html),
        ("Tailwind CSS", "tailwind" in all_assets or "tw-" in low_html or ("bg-" in low_html and "flex" in low_html and "rounded-" in low_html)),
        ("Bootstrap", "bootstrap" in all_assets),
        ("GSAP Animations", "gsap" in all_assets),
        ("Three.js / WebGL", "three.min.js" in all_assets or "three.module" in all_assets),
        ("Rough.js (Hand-Drawn)", "rough.js" in all_assets or "roughjs" in low_html),
        ("jQuery", "jquery" in all_assets),
        ("Font Awesome", "font-awesome" in all_assets or "fontawesome" in all_assets),
        ("Cloudflare", "cloudflare" in resp_headers.get("server", "").lower() or "cf-ray" in resp_headers),
        ("Vercel", "vercel" in resp_headers.get("server", "").lower() or "x-vercel-id" in resp_headers),
    ]
    for name, hit in checks:
        if hit:
            stack.append(name)

    # Google Fonts detection
    fonts = list(dict.fromkeys(re.findall(r"fonts\.googleapis\.com/css2?\?family=([A-Za-z0-9+]+)", html)))
    fonts = [f.replace("+", " ") for f in fonts[:5]]

    # Hex color palette extraction
    raw_colors = re.findall(r"#(?:[0-9a-fA-F]{6})\b", html)
    freq: dict[str, int] = {}
    for c in raw_colors:
        cu = c.upper()
        freq[cu] = freq.get(cu, 0) + 1
    top_colors = [c for c, _ in sorted(freq.items(), key=lambda x: x[1], reverse=True)[:6]]

    # OpenSEO-style Audit Score (/100)
    score = 0
    issues = []
    if p.title:
        score += 20
        if len(p.title) < 15 or len(p.title) > 65:
            issues.append(f"Title length ({len(p.title)} chars) — ideal is 30–60 chars")
    else:
        issues.append("Missing <title> tag")

    desc = p.meta.get("description", "")
    if desc:
        score += 20
        if len(desc) < 50 or len(desc) > 165:
            issues.append(f"Meta description length ({len(desc)} chars) — ideal is 120–160 chars")
    else:
        issues.append("Missing meta description")

    if p.meta.get("viewport"):
        score += 15
    else:
        issues.append("Missing mobile viewport meta tag")

    if len(p.h1s) == 1:
        score += 15
    elif len(p.h1s) == 0:
        issues.append("No <h1> heading found")
    else:
        score += 8
        issues.append(f"Multiple <h1> tags ({len(p.h1s)}) — keep only 1 primary H1")

    if p.meta.get("og:title") and p.meta.get("og:image"):
        score += 15
    else:
        issues.append("Incomplete OpenGraph social tags (og:title / og:image)")

    if p.img_total == 0 or p.img_missing_alt == 0:
        score += 15
    else:
        ratio = max(0.0, 1.0 - (p.img_missing_alt / max(p.img_total, 1)))
        score += int(15 * ratio)
        issues.append(f"{p.img_missing_alt}/{p.img_total} images missing alt text")

    rebuild_ctx = (
        f"Inspired by layout & visual theme of {parsed.netloc}: "
        f"Colors={', '.join(top_colors) or 'dark neon'}, "
        f"Fonts={', '.join(fonts) or 'Inter'}, "
        f"Stack={', '.join(stack) or 'Modern HTML/CSS/JS'}, "
        f"Topic/Heading={p.title or (p.h1s[0] if p.h1s else parsed.netloc)}"
    )

    return {
        "url": final_url,
        "domain": parsed.netloc,
        "title": p.title or "—",
        "description": desc[:140] or "—",
        "stack": stack or ["Custom HTML/CSS/JS"],
        "fonts": fonts or ["System / Custom"],
        "colors": top_colors or ["(External CSS)"],
        "h1_count": len(p.h1s),
        "h2_count": p.h2_count,
        "img_total": p.img_total,
        "img_missing_alt": p.img_missing_alt,
        "seo_score": min(100, score),
        "issues": issues[:5],
        "rebuild_context": rebuild_ctx,
    }


# ===========================================================================
# 3. Studio Neural Voiceover (/voice — Free Unlimited Edge-TTS)
# ===========================================================================
VOICE_MAP = {
    "hi_m": (["en-IN-PrabhatNeural", "hi-IN-MadhurNeural"], "Indian Male (Prabhat/Madhur)"),
    "hi_f": (["en-IN-NeerjaNeural", "hi-IN-SwaraNeural"], "Indian Female (Neerja/Swara)"),
    "en_m": (["en-US-AndrewNeural", "en-US-GuyNeural"], "US Male (Andrew)"),
    "en_f": (["en-US-AriaNeural", "en-US-JennyNeural"], "US Female (Aria)"),
}


def _auto_pick_voice(text: str) -> str:
    if re.search(r"[\u0900-\u097F]", text):
        return "hi_m"
    low = text.lower()
    hinglish_words = {"hai", "hoon", "bhai", "kya", "nahi", "tum", "mera", "tera", "karo", "batao", "yaar", "dost", "aaj", "mast", "scene", "bol"}
    tokens = set(re.findall(r"[a-z]+", low))
    if len(tokens & hinglish_words) >= 1:
        return "hi_m"
    return "en_m"


async def generate_tts_mp3(text: str, voice_key: str = "") -> tuple[bytes, str]:
    """Generates a studio MP3 voiceover via Microsoft Neural Edge-TTS with automatic voice fallback."""
    import edge_tts

    clean_text = text.strip()[:2500]
    vk = voice_key if voice_key in VOICE_MAP else _auto_pick_voice(clean_text)
    candidates, label = VOICE_MAP[vk]
    # If text contains Devanagari, prefer hi-IN voice first
    if re.search(r"[\u0900-\u097F]", clean_text) and vk in ("hi_m", "hi_f"):
        candidates = list(reversed(candidates))

    last_err = None
    for voice_id in candidates:
        try:
            comm = edge_tts.Communicate(clean_text, voice_id)
            buf = io.BytesIO()
            async for chunk in comm.stream():
                if chunk.get("type") == "audio":
                    buf.write(chunk["data"])
            audio_bytes = buf.getvalue()
            if len(audio_bytes) >= 500:
                return audio_bytes, f"{label}"
        except Exception as e:
            last_err = e
            continue
    raise RuntimeError(f"Voice synthesis failed ({last_err or 'empty audio'}). Please try again.")


# ===========================================================================
# 4. Instant PowerPoint Deck Generator (/ppt <topic>)
# ===========================================================================
async def generate_pptx_deck(topic: str) -> tuple[bytes, str]:
    """Generates a sleek dark-themed PowerPoint (.pptx) presentation."""
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.util import Inches, Pt

    prompt = (
        f"Create a clean 6-slide presentation outline on: {topic}\n"
        "Return ONLY valid JSON (no markdown fences) with this exact schema:\n"
        '{"title": "Deck Title", "subtitle": "Short crisp subtitle", '
        '"slides": [{"heading": "Slide Title", "bullets": ["Point 1", "Point 2", "Point 3", "Point 4"]}]}'
    )
    raw, _ = await generate_reply([{"role": "user", "content": prompt}], preferred_lang="english")
    m = re.search(r"\{[\s\S]*\}", raw)
    if not m:
        raise RuntimeError("Could not structure slides for this topic.")
    data = json.loads(m.group(0))

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[6]

    bg_dark = RGBColor(15, 23, 42)
    accent = RGBColor(56, 189, 248)
    white = RGBColor(248, 250, 252)
    muted = RGBColor(148, 163, 184)

    def _style_bg(slide):
        fill = slide.background.fill
        fill.solid()
        fill.fore_color.rgb = bg_dark
        bar = slide.shapes.add_shape(1, Inches(0), Inches(0), Inches(13.333), Inches(0.14))
        bar.fill.solid()
        bar.fill.fore_color.rgb = accent
        bar.line.fill.background()

    # Cover Slide
    s0 = prs.slides.add_slide(blank)
    _style_bg(s0)
    tb = s0.shapes.add_textbox(Inches(1.0), Inches(2.2), Inches(11.3), Inches(1.8))
    tf = tb.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = (data.get("title") or topic)[:80]
    p.font.size = Pt(44)
    p.font.bold = True
    p.font.color.rgb = white

    sb = s0.shapes.add_textbox(Inches(1.0), Inches(4.1), Inches(11.3), Inches(1.0))
    stf = sb.text_frame
    stf.word_wrap = True
    sp = stf.paragraphs[0]
    sp.text = (data.get("subtitle") or "Generated by AZAI Studio")[:140]
    sp.font.size = Pt(22)
    sp.font.color.rgb = accent

    # Content Slides
    for idx, sl in enumerate((data.get("slides") or [])[:8], 1):
        s = prs.slides.add_slide(blank)
        _style_bg(s)
        hb = s.shapes.add_textbox(Inches(0.9), Inches(0.65), Inches(11.5), Inches(0.9))
        htf = hb.text_frame
        htf.word_wrap = True
        hp = htf.paragraphs[0]
        hp.text = f"{idx:02d}. {(sl.get('heading') or 'Key Point')[:70]}"
        hp.font.size = Pt(30)
        hp.font.bold = True
        hp.font.color.rgb = accent

        bb = s.shapes.add_textbox(Inches(1.0), Inches(1.8), Inches(11.3), Inches(4.8))
        btf = bb.text_frame
        btf.word_wrap = True
        for b_idx, bullet in enumerate((sl.get("bullets") or [])[:5]):
            bp = btf.paragraphs[0] if b_idx == 0 else btf.add_paragraph()
            bp.text = f"▸  {str(bullet)[:180]}"
            bp.font.size = Pt(20)
            bp.font.color.rgb = white
            bp.space_after = Pt(14)

        fb = s.shapes.add_textbox(Inches(0.9), Inches(6.85), Inches(11.5), Inches(0.4))
        fp = fb.text_frame.paragraphs[0]
        fp.text = f"AZAI Studio  |  Slide {idx + 1}"
        fp.font.size = Pt(11)
        fp.font.color.rgb = muted

    out = io.BytesIO()
    prs.save(out)
    safe_name = re.sub(r"[^a-zA-Z0-9]+", "_", (data.get("title") or topic)[:32]).strip("_") or "AZAI_Deck"
    return out.getvalue(), f"{safe_name}.pptx"


# ===========================================================================
# 5. Instant Formatted PDF Generator (/pdf <topic>)
# ===========================================================================
async def generate_pdf_doc(topic: str) -> tuple[bytes, str]:
    """Generates a clean, formatted PDF notes/report document via ReportLab."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    prompt = (
        f"Write structured, high-value study notes / executive brief on: {topic}\n"
        "Return ONLY valid JSON (no markdown fences) with this exact schema:\n"
        '{"title": "Document Title", "summary": "2-sentence overview", '
        '"sections": [{"heading": "Section Title", "points": ["Clear concrete point 1", "Point 2", "Point 3"]}]}'
    )
    raw, _ = await generate_reply([{"role": "user", "content": prompt}], preferred_lang="english")
    m = re.search(r"\{[\s\S]*\}", raw)
    if not m:
        raise RuntimeError("Could not structure PDF content for this topic.")
    data = json.loads(m.group(0))

    def _esc_xml(s: str) -> str:
        return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=48, rightMargin=48, topMargin=50, bottomMargin=50)
    styles = getSampleStyleSheet()
    title_st = ParagraphStyle("AzTitle", parent=styles["Title"], fontSize=22, textColor=colors.HexColor("#0F172A"), spaceAfter=10, alignment=0)
    sub_st = ParagraphStyle("AzSub", parent=styles["Normal"], fontSize=11, leading=16, textColor=colors.HexColor("#334155"), spaceAfter=16)
    h2_st = ParagraphStyle("AzH2", parent=styles["Heading2"], fontSize=14, textColor=colors.HexColor("#0284C7"), spaceBefore=12, spaceAfter=6)
    bul_st = ParagraphStyle("AzBul", parent=styles["Normal"], fontSize=11, leading=16, leftIndent=14, spaceAfter=5, textColor=colors.HexColor("#1E293B"))

    story = [
        Paragraph(_esc_xml(data.get("title") or topic), title_st),
        Paragraph(_esc_xml(data.get("summary") or ""), sub_st),
    ]
    for sec in (data.get("sections") or [])[:10]:
        story.append(Paragraph(_esc_xml(sec.get("heading") or "Section"), h2_st))
        for pt in (sec.get("points") or [])[:8]:
            story.append(Paragraph(f"• {_esc_xml(pt)}", bul_st))
        story.append(Spacer(1, 6))

    doc.build(story)
    safe_name = re.sub(r"[^a-zA-Z0-9]+", "_", (data.get("title") or topic)[:32]).strip("_") or "AZAI_Notes"
    return buf.getvalue(), f"{safe_name}.pdf"
