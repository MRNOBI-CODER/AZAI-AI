import io
import json
import re
import urllib.parse
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from duckduckgo_search import DDGS
from youtube_transcript_api import YouTubeTranscriptApi

from config import Config
from services.ai_router import generate_reply


# ---------------- 1. Free AI Image Generation ----------------
async def generate_image(prompt: str) -> bytes:
    """Generates an image using free Pollinations AI with optional Hugging Face fallback."""
    encoded = urllib.parse.quote(prompt.strip())
    poll_url = f"https://image.pollinations.ai/prompt/{encoded}?width=1024&height=1024&nologo=true"
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        try:
            r = await client.get(poll_url)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image"):
                return r.content
        except Exception:
            pass

        if Config.HF_API_KEY:
            hf_url = "https://api-inference.huggingface.co/models/black-forest-labs/FLUX.1-schnell"
            r = await client.post(
                hf_url,
                headers={"Authorization": f"Bearer {Config.HF_API_KEY}"},
                json={"inputs": prompt},
            )
            if r.status_code == 200:
                return r.content

    raise RuntimeError("Image generation is temporarily busy. Please try again in a moment.")


# ---------------- 2. AI Video Generation ----------------
async def generate_video(prompt: str) -> bytes:
    """Generates a short AI video via Hugging Face Inference (free tier) or fal.ai."""
    if not Config.HF_API_KEY:
        raise RuntimeError(
            "AI Video requires HF_API_KEY in .env (free signup at huggingface.co)."
        )
    hf_url = "https://api-inference.huggingface.co/models/ali-vilab/text-to-video-ms-1.7b"
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.post(
            hf_url,
            headers={"Authorization": f"Bearer {Config.HF_API_KEY}"},
            json={"inputs": prompt},
        )
        if r.status_code == 200 and len(r.content) > 5000:
            return r.content
        raise RuntimeError(
            f"Free video queue is currently busy (HTTP {r.status_code}). Try again shortly or connect a paid fal.ai key."
        )


# ---------------- 3. Live Web Search + Pre-Filled Booking Deep Links ----------------
async def web_search_and_links(query: str, is_owner: bool = False) -> tuple[str, list[tuple[str, str]]]:
    """Runs DuckDuckGo search, summarizes with AI, and builds 1-tap booking deep links."""
    results = []
    try:
        with DDGS() as ddgs:
            for item in ddgs.text(query, max_results=5):
                results.append(
                    f"- {item.get('title', '')}: {item.get('body', '')} ({item.get('href', '')})"
                )
    except Exception:
        pass

    context = "\n".join(results) if results else "No live snippets returned."
    prompt = (
        f"User Query: {query}\n\nWeb Results:\n{context}\n\n"
        "Give a sharp, helpful summary with exact options, prices, or steps found."
    )
    reply, _ = await generate_reply([{"role": "user", "content": prompt}], is_owner=is_owner)

    # Smart 1-tap deep links for Flights / Uber / Shopping
    buttons: list[tuple[str, str]] = []
    ql = query.lower()
    q_enc = urllib.parse.quote(query)
    if any(k in ql for k in ("flight", "fly", "airport", "ticket", "skyscanner")):
        buttons.append(("✈️ Google Flights", f"https://www.google.com/travel/flights?q={q_enc}"))
        buttons.append(("🛫 Skyscanner", f"https://www.skyscanner.co.in/transport/flights/?q={q_enc}"))
    if any(k in ql for k in ("uber", "cab", "taxi", "ride")):
        buttons.append(("🚕 Open Uber Ride", "https://m.uber.com/looking"))
    if any(k in ql for k in ("buy", "order", "amazon", "flipkart", "price", "shop")):
        buttons.append(("🛒 Amazon India", f"https://www.amazon.in/s?k={q_enc}"))
        buttons.append(("🛍️ Flipkart", f"https://www.flipkart.com/search?q={q_enc}"))
    if any(k in ql for k in ("food", "pizza", "biryani", "zomato", "swiggy")):
        buttons.append(("🍔 Zomato Search", f"https://www.zomato.com/search?q={q_enc}"))

    return reply, buttons


# ---------------- 4. YouTube Summarizer & Viral Script Tool ----------------
def _extract_yt_id(url: str) -> Optional[str]:
    patterns = [
        r"(?:v=|/shorts/|youtu\.be/|/embed/)([A-Za-z0-9_-]{11})",
    ]
    for p in patterns:
        m = re.search(p, url)
        if m:
            return m.group(1)
    return None


async def analyze_youtube(url: str, is_owner: bool = False) -> str:
    vid = _extract_yt_id(url)
    if not vid:
        raise RuntimeError("Invalid YouTube URL. Please send a valid YouTube or Shorts link.")
    try:
        transcript_list = YouTubeTranscriptApi.get_transcript(vid, languages=["en", "hi", "en-IN"])
        text = " ".join(chunk["text"] for chunk in transcript_list)[:12000]
    except Exception as e:
        raise RuntimeError(f"Could not fetch transcript for this video ({e}).")

    prompt = (
        f"YouTube Video Transcript:\n{text}\n\n"
        "Provide:\n1. Concise Summary (3-5 bullets)\n"
        "2. Key Takeaways\n"
        "3. Viral Title Ideas & SEO Tags (if creator wants to cover this topic)"
    )
    reply, _ = await generate_reply([{"role": "user", "content": prompt}], is_owner=is_owner)
    return reply


# ---------------- 5. GitHub Public Repo Analyzer ----------------
async def analyze_github_repo(url: str, is_owner: bool = False) -> str:
    m = re.search(r"github\.com/([\w.-]+)/([\w.-]+)", url)
    if not m:
        raise RuntimeError("Invalid GitHub URL. Example: https://github.com/user/repo")
    owner, repo = m.group(1), m.group(2).removesuffix(".git")
    async with httpx.AsyncClient(timeout=30) as client:
        meta_r = await client.get(f"https://api.github.com/repos/{owner}/{repo}")
        if meta_r.status_code != 200:
            raise RuntimeError("Repository not found or is private.")
        meta = meta_r.json()
        tree_r = await client.get(
            f"https://api.github.com/repos/{owner}/{repo}/contents"
        )
        files = [f["name"] for f in tree_r.json()] if tree_r.status_code == 200 else []
        readme_r = await client.get(
            f"https://raw.githubusercontent.com/{owner}/{repo}/{meta.get('default_branch', 'main')}/README.md"
        )
        readme = readme_r.text[:6000] if readme_r.status_code == 200 else "No README found."

    prompt = (
        f"GitHub Repo: {owner}/{repo}\n"
        f"Language: {meta.get('language')} | Stars: {meta.get('stargazers_count')}\n"
        f"Description: {meta.get('description')}\n"
        f"Root Files: {', '.join(files[:30])}\n\n"
        f"README excerpt:\n{readme}\n\n"
        "Give a sharp technical breakdown: what this repo does, architecture, strengths, potential issues, and how to deploy/upgrade it."
    )
    reply, _ = await generate_reply([{"role": "user", "content": prompt}], is_owner=is_owner)
    return reply


# ---------------- 6. Project ZIP Builder (/buildzip) ----------------
async def build_project_zip(idea: str, is_owner: bool = False) -> tuple[bytes, str]:
    """Generates a multi-file original project from an idea/spec and returns (zip_bytes, filename)."""
    prompt = (
        f"Create a complete, clean, runnable project for this request:\n{idea}\n\n"
        "Return ONLY valid JSON (no markdown fences) with this exact structure:\n"
        '{"project_name": "my-project", "files": {"README.md": "...", "main.py": "...", "requirements.txt": "..."}}\n'
        "Include real, working, syntax-valid code in every file."
    )
    raw, _ = await generate_reply([{"role": "user", "content": prompt}], is_owner=is_owner)

    # Extract JSON safely
    cleaned = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end == -1:
        raise RuntimeError("AI did not return a structured project bundle. Try adding more details.")
    data = json.loads(cleaned[start : end + 1])
    proj_name = re.sub(r"[^a-zA-Z0-9_-]", "_", data.get("project_name", "azai_project"))[:32]
    files: dict[str, str] = data.get("files", {})
    if not files:
        raise RuntimeError("Generated project had no files.")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path, content in files.items():
            safe_path = path.lstrip("/").replace("..", "")
            zf.writestr(f"{proj_name}/{safe_path}", str(content))
    return buf.getvalue(), f"{proj_name}.zip"


# ---------------- 7. Natural Language Reminder Parser ----------------
def parse_reminder_time(text: str) -> tuple[datetime, str]:
    """
    Parses simple relative times like '10m', '2h', '20 min', '1 day'
    and falls back to +1 hour if unspecified.
    """
    now = datetime.now(timezone.utc)
    m = re.search(r"(\d+)\s*(s|sec|second|m|min|minute|h|hr|hour|d|day)s?\b", text.lower())
    if m:
        val = int(m.group(1))
        unit = m.group(2)[0]
        delta = {
            "s": timedelta(seconds=val),
            "m": timedelta(minutes=val),
            "h": timedelta(hours=val),
            "d": timedelta(days=val),
        }[unit]
        clean_task = text[: m.start()].strip() + " " + text[m.end() :].strip()
        clean_task = clean_task.strip(" :-,") or text
        return now + delta, clean_task

    # Handle "tomorrow" / "kal"
    if any(k in text.lower() for k in ("tomorrow", "kal")):
        return now + timedelta(hours=24), text

    return now + timedelta(minutes=30), text
