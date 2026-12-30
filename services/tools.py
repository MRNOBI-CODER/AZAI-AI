import asyncio
import html
import io
import json
import random
import re
import urllib.parse
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from duckduckgo_search import DDGS
from youtube_transcript_api import YouTubeTranscriptApi

from config import Config
from services.ai_router import generate_reply, _safe_err

LOCAL_TZ = timezone(timedelta(minutes=Config.TZ_OFFSET_MINUTES))


# ---------------- Prompt Enhancer (Hinglish/Short -> Crisp English Visual Prompt) ----------------
async def _enhance_visual_prompt(raw_prompt: str, mode: str = "image") -> str:
    """Translates Hinglish/short user prompts into accurate, high-detail English visual prompts."""
    raw = raw_prompt.strip()
    try:
        sys_msg = (
            f"Rewrite the user's {mode} request (which may be in Roman Hinglish, Hindi, or short English) "
            f"into ONE vivid, ultra-detailed English {mode} generation prompt (max 60 words). "
            "CRITICAL STYLE RULES: "
            "1) Strip filler command words like 'ek ... ka photo bana de' or 'generate an image of'. "
            "2) If it mentions ANY anime, manga, cartoon, superhero, or game character (like Sukuna, Gojo, Goku, Naruto, Luffy, Spider-Man), "
            "use crisp high-budget 2D anime / digital illustration style and explicitly describe their EXACT iconic look "
            "(e.g. for Sukuna: Ryomen Sukuna from Jujutsu Kaisen, spiky pink hair, black facial tattoo markings on cheeks and forehead, glowing crimson eyes, white-and-black kimono, smug grin, dark cursed energy aura, MAPPA anime art style)—NEVER turn anime characters into realistic horned monsters. "
            "3) For real-world people, scenes, cars, or Indian food, use sharp cinematic DSLR photography with natural lighting. "
            "Return ONLY the final English prompt with zero quotes or commentary."
        )
        enhanced, _ = await generate_reply(
            [{"role": "user", "content": f"{sys_msg}\n\nRequest: {raw}"}],
            is_owner=False,
        )
        cleaned = enhanced.strip().strip('"').strip("'")
        if 4 <= len(cleaned) <= 480:
            return cleaned
    except Exception:
        pass
    return raw


# ---------------- 1. HD AI Image Generation (Zero-Watermark Multi-Tier) ----------------
def _strip_bottom_watermark(img_bytes: bytes, crop_px: int = 96) -> bytes:
    """Crops the bottom watermark strip cleanly so Pollinations fallback has ZERO logo."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        w, h = im.size
        if h > crop_px + 256:
            im = im.crop((0, 0, w, h - crop_px))
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=94)
            return out.getvalue()
    except Exception:
        pass
    return img_bytes



# ---------------- deAPI v2 Helper (Free $5 Credit: LTX-2.5 Video + FLUX Images) ----------------
async def _deapi_poll_result(client: httpx.AsyncClient, request_id: str, headers: dict, max_wait: int = 120) -> str:
    """Polls deAPI v2 /api/v2/jobs/{id} until completed and returns the output media URL."""
    elapsed = 0
    step = 3
    while elapsed < max_wait:
        await asyncio.sleep(step)
        elapsed += step
        r = await client.get(f"https://api.deapi.ai/api/v2/jobs/{request_id}", headers=headers)
        if r.status_code != 200:
            continue
        payload = r.json() or {}
        node = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        status = str(node.get("status") or payload.get("status") or "").lower()
        if status in ("done", "completed", "succeeded", "success"):
            for k in ("result_url", "url", "output_url"):
                if node.get(k):
                    return str(node[k])
            res = node.get("result") or node.get("output")
            if isinstance(res, str) and res.startswith("http"):
                return res
            if isinstance(res, list) and res:
                first = res[0]
                if isinstance(first, str) and first.startswith("http"):
                    return first
                if isinstance(first, dict) and first.get("url"):
                    return str(first["url"])
            if isinstance(res, dict):
                for k in ("url", "result_url", "video_url", "image_url"):
                    if res.get(k):
                        return str(res[k])
            raise RuntimeError("deAPI job finished without media URL.")
        if status in ("failed", "error", "cancelled"):
            err_msg = node.get("error") or payload.get("message") or "Job failed"
            raise RuntimeError(f"deAPI failed: {err_msg}")
    raise RuntimeError("deAPI generation timed out.")


async def _deapi_image_async(clean_prompt: str) -> bytes:
    headers = {
        "Authorization": f"Bearer {Config.DEAPI_API_KEY}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    seed = random.randint(1, 2147483640)
    async with httpx.AsyncClient(timeout=90, follow_redirects=True) as client:
        for model_slug in ("Flux1schnell", "ZImageTurbo_INT8"):
            try:
                r = await client.post(
                    "https://api.deapi.ai/api/v2/images/generations",
                    headers=headers,
                    json={
                        "prompt": clean_prompt,
                        "model": model_slug,
                        "width": 1024,
                        "height": 1024,
                        "steps": 4,
                        "seed": seed,
                    },
                )
                if r.status_code == 422:
                    try:
                        err_data = r.json() or {}
                        if err_data.get("code") == "insufficient_balance":
                            raise RuntimeError(
                                "deAPI $5 free bonus is locked. Open app.deapi.ai/billing/verify-card to unlock it."
                            )
                    except RuntimeError:
                        raise
                    except Exception:
                        pass
                    continue
                if r.status_code not in (200, 201, 202):
                    continue
                data = r.json() or {}
                node = data.get("data") if isinstance(data.get("data"), dict) else data
                req_id = node.get("request_id") or data.get("request_id") or node.get("id")
                if not req_id:
                    continue
                media_url = await _deapi_poll_result(client, str(req_id), headers, max_wait=75)
                img_r = await client.get(media_url)
                img_r.raise_for_status()
                if len(img_r.content) > 3000:
                    return img_r.content
            except Exception:
                continue
    raise RuntimeError("deAPI image failed")


async def _deapi_video_async(clean_prompt: str) -> bytes:
    headers = {
        "Authorization": f"Bearer {Config.DEAPI_API_KEY}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    seed = random.randint(1, 2147483640)
    async with httpx.AsyncClient(timeout=150, follow_redirects=True) as client:
        for model_slug in ("Ltx2_5_22B_Dist_INT8", "Ltx2_3_22B_Dist_INT8"):
            try:
                r = await client.post(
                    "https://api.deapi.ai/api/v2/videos/generations",
                    headers=headers,
                    json={
                        "prompt": clean_prompt,
                        "model": model_slug,
                        "width": 768,
                        "height": 768,
                        "frames": 97,
                        "fps": 24,
                        "seed": seed,
                    },
                )
                if r.status_code not in (200, 201, 202):
                    continue
                data = r.json() or {}
                node = data.get("data") if isinstance(data.get("data"), dict) else data
                req_id = node.get("request_id") or data.get("request_id") or node.get("id")
                if not req_id:
                    continue
                vid_url = await _deapi_poll_result(client, str(req_id), headers, max_wait=135)
                vr = await client.get(vid_url)
                vr.raise_for_status()
                if len(vr.content) > 5000:
                    return vr.content
            except RuntimeError as re_err:
                if "verify-card" in str(re_err):
                    raise
                continue
            except Exception:
                continue
    raise RuntimeError("deAPI video failed")


async def generate_image(prompt: str) -> bytes:
    """Generates a clean HD image without watermarks across Cloudflare, HF FLUX, and Pollinations."""
    clean_prompt = await _enhance_visual_prompt(prompt, mode="image")
    browser_headers = {"User-Agent": "Mozilla/5.0 (compatible; AZAI/2.1)"}

    async with httpx.AsyncClient(timeout=75, follow_redirects=True) as client:
        # Tier 1: Cloudflare Workers AI Next-Gen Stack (FLUX.2 [dev] -> FLUX.2 [klein-9b] -> Leonardo Lucid Origin -> FLUX.1-schnell)
        if Config.CLOUDFLARE_ACCOUNT_ID and Config.CLOUDFLARE_API_TOKEN:
            import base64 as _b64
            cf_headers = {"Authorization": f"Bearer {Config.CLOUDFLARE_API_TOKEN}"}
            cf_base = f"https://api.cloudflare.com/client/v4/accounts/{Config.CLOUDFLARE_ACCOUNT_ID}/ai/run"
            cf_models = [
                (
                    "@cf/black-forest-labs/flux-2-dev",
                    "multipart",
                    {"prompt": clean_prompt, "steps": "20", "width": "1024", "height": "1024"},
                ),
                (
                    "@cf/black-forest-labs/flux-2-klein-9b",
                    "multipart",
                    {"prompt": clean_prompt, "width": "1024", "height": "1024"},
                ),
                (
                    "@cf/leonardo/lucid-origin",
                    "json",
                    {"prompt": clean_prompt, "width": 1024, "height": 1024, "num_steps": 20, "guidance": 4.5},
                ),
                (
                    "@cf/black-forest-labs/flux-1-schnell",
                    "json",
                    {"prompt": clean_prompt, "steps": 8},
                ),
            ]
            for cf_model, cf_mode, cf_payload in cf_models:
                try:
                    if cf_mode == "multipart":
                        files = {k: (None, str(v)) for k, v in cf_payload.items()}
                        r = await client.post(f"{cf_base}/{cf_model}", headers=cf_headers, files=files)
                    else:
                        r = await client.post(f"{cf_base}/{cf_model}", headers=cf_headers, json=cf_payload)
                    if r.status_code == 200:
                        ct = r.headers.get("content-type", "")
                        if ct.startswith("image") and len(r.content) > 3000:
                            return r.content
                        data = r.json()
                        b64_img = (data.get("result") or {}).get("image")
                        if b64_img:
                            raw_img = _b64.b64decode(b64_img)
                            if len(raw_img) > 3000:
                                return raw_img
                except Exception:
                    continue

        # Tier 2: deAPI HD FLUX (Free $5 credit, zero watermark)
        if Config.DEAPI_API_KEY:
            try:
                return await _deapi_image_async(clean_prompt)
            except Exception:
                pass

        # Tier 3: Hugging Face Router (FLUX.1-schnell -> SDXL)
        if Config.HF_API_KEY:
            for hf_model in (
                "black-forest-labs/FLUX.1-schnell",
                "stabilityai/stable-diffusion-xl-base-1.0",
            ):
                hf_url = f"https://router.huggingface.co/hf-inference/models/{hf_model}"
                try:
                    r = await client.post(
                        hf_url,
                        headers={"Authorization": f"Bearer {Config.HF_API_KEY}"},
                        json={"inputs": clean_prompt},
                    )
                    if r.status_code == 200 and len(r.content) > 3000:
                        return r.content
                except Exception:
                    pass

        # Tier 3: Pollinations Flux HD (1024x1120 -> auto-cropped to clean 1024x1024, ZERO watermark)
        encoded = urllib.parse.quote(clean_prompt + ", ultra detailed, 8k sharp photography")
        seed = random.randint(1, 999999)
        for poll_url in (
            f"https://image.pollinations.ai/prompt/{encoded}?model=flux&width=1024&height=1120&enhance=true&nologo=true&seed={seed}",
            f"https://image.pollinations.ai/prompt/{encoded}?width=1024&height=1120&nologo=true&seed={seed}",
        ):
            try:
                r = await client.get(poll_url, headers=browser_headers)
                if r.status_code == 200 and r.headers.get("content-type", "").startswith("image") and len(r.content) > 2000:
                    return _strip_bottom_watermark(r.content, crop_px=96)
            except Exception:
                pass

    raise RuntimeError("Image servers are temporarily busy. Please try again in a moment.")


def _prep_ref_image_jpeg(img_bytes: bytes, max_side: int = 1024) -> bytes:
    """Normalizes input photo to RGB JPEG <= 1024px for fast FLUX.2 editing."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        w, h = im.size
        if max(w, h) > max_side:
            im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=92)
        return out.getvalue()
    except Exception:
        return img_bytes


async def _enhance_edit_prompt(raw_prompt: str) -> str:
    """Converts Hinglish/short photo edit instructions into a crisp FLUX.2 edit prompt."""
    raw = raw_prompt.strip()
    try:
        sys_msg = (
            "Rewrite this photo editing request (may be Roman Hinglish, Hindi, or short English) "
            "into ONE clear, vivid English image-editing instruction (max 55 words) for FLUX.2 image-to-image editing. "
            "Preserve the person/subject's core identity, pose, and framing from input image 0 unless asked to change them. "
            "For anime/Ghibli/cyberpunk/cartoon edits, explicitly specify the exact art style, lighting, and clean details. "
            "Strip filler command words like 'isko ... bana de' or 'edit this photo'. "
            "Return ONLY the final English edit prompt with zero quotes or extra commentary."
        )
        enhanced, _ = await generate_reply(
            [{"role": "user", "content": f"{sys_msg}\n\nEdit Request: {raw}"}],
            is_owner=False,
        )
        cleaned = enhanced.strip().strip('"').strip("'")
        if 4 <= len(cleaned) <= 450:
            return cleaned
    except Exception:
        pass
    return raw


async def edit_image_flux2(
    image_bytes: bytes,
    prompt: str,
    extra_images: Optional[list[bytes]] = None,
) -> bytes:
    """
    FLUX.2 Multi-Reference Photo Editor & Photo-to-Anime Engine via Cloudflare Workers AI.
    Supports up to 4 reference images (input_image_0 .. input_image_3).
    """
    if not (Config.CLOUDFLARE_ACCOUNT_ID and Config.CLOUDFLARE_API_TOKEN):
        raise RuntimeError("Cloudflare FLUX.2 is not configured yet.")

    import base64 as _b64

    clean_prompt = await _enhance_edit_prompt(prompt)
    refs = [_prep_ref_image_jpeg(image_bytes)]
    if extra_images:
        for extra in extra_images[:3]:
            if extra:
                refs.append(_prep_ref_image_jpeg(extra))

    cf_headers = {"Authorization": f"Bearer {Config.CLOUDFLARE_API_TOKEN}"}
    cf_base = f"https://api.cloudflare.com/client/v4/accounts/{Config.CLOUDFLARE_ACCOUNT_ID}/ai/run"
    cf_edit_models = [
        ("@cf/black-forest-labs/flux-2-dev", {"prompt": clean_prompt, "steps": "20", "width": "1024", "height": "1024"}),
        ("@cf/black-forest-labs/flux-2-klein-9b", {"prompt": clean_prompt, "width": "1024", "height": "1024"}),
    ]

    async with httpx.AsyncClient(timeout=90, follow_redirects=True) as client:
        for cf_model, fields in cf_edit_models:
            try:
                files = [(k, (None, str(v))) for k, v in fields.items()]
                for idx, ref_bytes in enumerate(refs):
                    files.append((f"input_image_{idx}", (f"ref_{idx}.jpg", ref_bytes, "image/jpeg")))
                r = await client.post(f"{cf_base}/{cf_model}", headers=cf_headers, files=files)
                if r.status_code == 200:
                    ct = r.headers.get("content-type", "")
                    if ct.startswith("image") and len(r.content) > 3000:
                        return r.content
                    data = r.json()
                    b64_img = (data.get("result") or {}).get("image")
                    if b64_img:
                        raw_img = _b64.b64decode(b64_img)
                        if len(raw_img) > 3000:
                            return raw_img
            except Exception:
                continue

    raise RuntimeError("FLUX.2 Photo Editor is temporarily busy. Please try again in a moment.")


# ---------------- 2. AI Video Generation (fal.ai / HF InferenceClient) ----------------
def _hf_video_sync(clean_prompt: str) -> bytes:
    from huggingface_hub import InferenceClient

    client = InferenceClient(provider="auto", api_key=Config.HF_API_KEY)
    last_err = None
    for model in ("Wan-AI/Wan2.2-TI2V-5B", "Wan-AI/Wan2.1-T2V-14B"):
        try:
            video_bytes = client.text_to_video(clean_prompt, model=model)
            if video_bytes and len(video_bytes) > 5000:
                return video_bytes
        except Exception as e:
            last_err = e
    raise RuntimeError(_safe_err(last_err) if last_err else "HF video unavailable")


async def _fal_video_async(clean_prompt: str) -> bytes:
    headers = {
        "Authorization": f"Key {Config.FAL_API_KEY}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
        r = await client.post(
            "https://fal.run/fal-ai/ltx-video",
            headers=headers,
            json={"prompt": clean_prompt},
        )
        r.raise_for_status()
        data = r.json()
        vid_url = (data.get("video") or {}).get("url")
        if not vid_url:
            raise RuntimeError("No video URL returned.")
        vr = await client.get(vid_url)
        vr.raise_for_status()
        return vr.content


async def _replicate_video_async(clean_prompt: str) -> bytes:
    headers = {
        "Authorization": f"Bearer {Config.REPLICATE_API_TOKEN}",
        "Content-Type": "application/json",
        "Prefer": "wait=60",
    }
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
        r = await client.post(
            "https://api.replicate.com/v1/models/wan-video/wan-2.2-t2v-fast/predictions",
            headers=headers,
            json={"input": {"prompt": clean_prompt}},
        )
        r.raise_for_status()
        data = r.json()
        out = data.get("output")
        vid_url = out[0] if isinstance(out, list) and out else (out if isinstance(out, str) else None)
        if not vid_url:
            raise RuntimeError("No video URL returned.")
        vr = await client.get(vid_url)
        vr.raise_for_status()
        return vr.content


async def generate_video(prompt: str) -> bytes:
    """Generates a short AI video via deAPI (LTX-2.5), fal.ai, Replicate, or HF."""
    clean_prompt = await _enhance_visual_prompt(prompt, mode="video")

    deapi_note = ""
    if Config.DEAPI_API_KEY:
        try:
            return await _deapi_video_async(clean_prompt)
        except Exception as e:
            if "verify-card" in str(e):
                deapi_note = str(e)

    if Config.FAL_API_KEY:
        try:
            return await _fal_video_async(clean_prompt)
        except Exception:
            pass

    if Config.REPLICATE_API_TOKEN:
        try:
            return await _replicate_video_async(clean_prompt)
        except Exception:
            pass

    if Config.HF_API_KEY:
        try:
            return await asyncio.to_thread(_hf_video_sync, clean_prompt)
        except Exception as e:
            err = _safe_err(e)
            if "402" in err or "credit" in err.lower() or "quota" in err.lower():
                if deapi_note:
                    raise RuntimeError(deapi_note)
                raise RuntimeError("AI Video monthly quota reached. Please try again later.")
            if "401" in err or "403" in err:
                raise RuntimeError("AI Video provider token needs Inference Providers permission.")

    raise RuntimeError(
        "AI Video generator is currently busy or not activated. Your credits were not deducted."
    )


# ---------------- 3. Live Web Search + Pre-Filled Booking Deep Links ----------------
def _ddgs_search_sync(query: str) -> list[str]:
    results = []
    with DDGS() as ddgs:
        for item in ddgs.text(query, max_results=5):
            results.append(
                f"- {item.get('title', '')}: {item.get('body', '')} ({item.get('href', '')})"
            )
    return results


async def web_search_and_links(query: str, is_owner: bool = False) -> tuple[str, list[tuple[str, str]]]:
    """Runs DuckDuckGo search, summarizes with AI, and builds 1-tap booking deep links."""
    results = []
    try:
        results = await asyncio.to_thread(_ddgs_search_sync, query)
    except Exception:
        pass

    context = "\n".join(results) if results else "No live snippets returned."
    prompt = (
        f"User Query: {query}\n\nWeb Results:\n{context}\n\n"
        "Give a sharp, helpful summary with exact options, prices, or steps found."
    )
    reply, _ = await generate_reply([{"role": "user", "content": prompt}], is_owner=is_owner)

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


# ---------------- 4. YouTube Summarizer (v1.2+ API + Metadata Fallback) ----------------
def _extract_yt_id(url: str) -> Optional[str]:
    m = re.search(r"(?:v=|/shorts/|youtu\.be/|/embed/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def _fetch_yt_transcript_sync(vid: str) -> str:
    api = YouTubeTranscriptApi()
    if hasattr(api, "fetch"):
        fetched = api.fetch(vid, languages=["en", "hi", "en-IN"])
        return " ".join(getattr(chunk, "text", "") for chunk in fetched)[:12000]
    transcript_list = YouTubeTranscriptApi.get_transcript(vid, languages=["en", "hi", "en-IN"])
    return " ".join(chunk.get("text", "") for chunk in transcript_list)[:12000]


async def _fetch_yt_metadata_fallback(vid: str) -> str:
    """Fallback when captions are disabled (common on Shorts)."""
    watch_url = f"https://www.youtube.com/watch?v={vid}"
    title, author, desc = "", "", ""
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        try:
            o = await client.get(
                f"https://www.youtube.com/oembed?url={urllib.parse.quote(watch_url)}&format=json"
            )
            if o.status_code == 200:
                od = o.json()
                title = od.get("title", "")
                author = od.get("author_name", "")
        except Exception:
            pass
        try:
            p = await client.get(watch_url, headers={"Accept-Language": "en-US,en;q=0.9"})
            if p.status_code == 200:
                dm = re.search(r'<meta\s+name="description"\s+content="([^"]*)"', p.text)
                if dm:
                    desc = html.unescape(dm.group(1))
        except Exception:
            pass
    if not (title or desc):
        raise RuntimeError("Could not read this YouTube video. Make sure it is public.")
    return f"Title: {title}\nChannel: {author}\nDescription: {desc}\n(Note: Captions were disabled on this video.)"


async def analyze_youtube(url: str, is_owner: bool = False) -> str:
    vid = _extract_yt_id(url)
    if not vid:
        raise RuntimeError("Invalid YouTube URL. Please send a valid YouTube or Shorts link.")
    try:
        content = await asyncio.to_thread(_fetch_yt_transcript_sync, vid)
        if not content.strip():
            raise ValueError("Empty transcript")
    except Exception:
        content = await _fetch_yt_metadata_fallback(vid)

    prompt = (
        f"YouTube Video Content:\n{content}\n\n"
        "Provide:\n1. Concise Summary (3-5 bullets)\n"
        "2. Key Takeaways\n"
        "3. Viral Title Ideas & SEO Tags"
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
        tree_r = await client.get(f"https://api.github.com/repos/{owner}/{repo}/contents")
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
    prompt = (
        f"Create a complete, clean, runnable project for this request:\n{idea}\n\n"
        "Return ONLY valid JSON (no markdown fences) with this exact structure:\n"
        '{"project_name": "my-project", "files": {"README.md": "...", "main.py": "...", "requirements.txt": "..."}}\n'
        "Include real, working, syntax-valid code in every file."
    )
    raw, _ = await generate_reply([{"role": "user", "content": prompt}], is_owner=is_owner)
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


# ---------------- 7. Smart Reminder Parser (IST Clock Time + Relative Time) ----------------
_HI_NUMS = {
    "एक": "1", "दो": "2", "तीन": "3", "चार": "4", "पांच": "5", "पाँच": "5",
    "छह": "6", "छः": "6", "सात": "7", "आठ": "8", "नौ": "9", "दस": "10",
    "ग्यारह": "11", "बारह": "12", "पंद्रह": "15", "बीस": "20", "पच्चीस": "25",
    "तीस": "30", "पैंतालीस": "45", "साठ": "60",
}
_DEV_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


def _normalize_hindi_time_tokens(text: str) -> str:
    """Normalizes Devanagari digits, Hindi number words, and time units for parsing."""
    s = text.translate(_DEV_DIGITS)
    for hi, num in _HI_NUMS.items():
        s = re.sub(rf"(?<!\S){hi}(?!\S)", num, s)
    s = re.sub(r"(?:मिनट|मिनिट|मेट|मिंट)", "min", s)
    s = re.sub(r"(?:सेकंड|सेकेंड|सेकण्ड)", "sec", s)
    s = re.sub(r"(?:घंटा|घंटे|घण्टे|घण्टा)", "hr", s)
    s = re.sub(r"(?:बजे)", "baje", s)
    return s


def _clean_reminder_task(raw: str) -> str:
    """Strip Hinglish, Devanagari Hindi, & English reminder filler words so only the actual task remains."""
    s = re.sub(r"\s+", " ", raw).strip(" :-,.।")
    # Strip Devanagari Hindi reminder filler phrases
    hi_patterns = [
        r"(?:मेरे\s+को|मुझे|मुझको|भाई|यार|प्लीज|सुनो|सुन|समझा|समझे|ओके)",
        r"(?:याद\s+दिला\s*(?:देना|ना|दो|दे)?|याद\s+दिलाना|रिमाइंड\s+कर\s*(?:देना|ना)?|अलार्म\s+लगा\s*(?:देना|दो)?)",
        r"(?:के\s+बाद|बाद\s+में|बाद|पर|पे|को|कि|की|सुबह|शाम|रात|आज|कल)",
    ]
    for pat in hi_patterns:
        s = re.sub(pat, " ", s)
    # Remove common multi-word Hinglish/English reminder trigger phrases
    patterns = [
        r"\b(?:please|pls|plz|bhai|bro|yaar|yar|hey|azai|sun|suno)\b",
        r"\b(?:remind\s+me|set\s+(?:a\s+)?reminder|reminder\s+set\s*(?:kar\s*dena|kr\s*dena|karna|krna|karo|kro)?|alarm\s+laga\s*(?:dena|do|na)?)\b",
        r"\b(?:mere\s+ko|mujhe|mujhko|merko|muje|hmko|humko)\b",
        r"\b(?:yaad\s+dila\s*(?:dena|na|do|de)?|yad\s+dila\s*(?:dena|na|do|de)?|yaad\s+dilana|yad\s+dilana)\b",
        r"\b(?:message\s+(?:kar\s*dena|kr\s*dena|karna|krna|bhej\s*dena)|msg\s+(?:kar\s*dena|kr\s*dena|karna|krna)|massage\s+(?:kar\s*dena|kr\s*dena|karna|krna))\b",
        r"\b(?:subah|shaam|sham|raat|rat|dopahar|morning|evening|night|today|aaj|aj|tomorrow|kal)\b",
        r"\b(?:ke\s+baad|ke\s+bad|baad\s+me|bad\s+me|baad|bad)\b",
    ]
    for pat in patterns:
        s = re.sub(pat, " ", s, flags=re.IGNORECASE)

    # Remove dangling connectors left behind around where the time token used to be
    s = re.sub(r"\s+", " ", s).strip(" :-,.")
    prev = None
    while prev != s:
        prev = s
        s = re.sub(
            r"^(?:at|in|on|to|for|that|of|pr|par|pe|ko|ki|ke|me|mein|se|baje|bj|after)\b[\s,:;-]*",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip(" :-,.")
        s = re.sub(
            r"[\s,:;-]*\b(?:at|in|on|to|for|pr|par|pe|ko|ki|ke|me|mein|baje|bj|after|dena|kar\s+dena|kr\s+dena)$",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip(" :-,.")
    # Collapse any stray isolated connector left in the middle like "  pr  "
    s = re.sub(r"\b(?:pr|par|pe)\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip(" :-,.")
    if not s:
        return raw.strip() or "Scheduled Reminder"
    if s.isupper():
        s = s.lower()
    return s[0].upper() + s[1:]


def parse_reminder_time(text: str) -> tuple[datetime, str]:
    now_local = datetime.now(LOCAL_TZ)
    text = _normalize_hindi_time_tokens(text)
    tl = text.lower()
    is_evening = any(k in tl for k in ("shaam", "sham", "raat", "rat", "evening", "night", "शाम", "रात"))

    cm = re.search(r"\b(\d{1,2}):(\d{2})\s*(am|pm|baje)?\b", tl)
    if cm:
        hour, minute = int(cm.group(1)), int(cm.group(2))
        ampm = cm.group(3)
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        elif not ampm or ampm == "baje":
            if is_evening and 1 <= hour <= 11:
                hour += 12
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            target = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now_local and not ampm and 1 <= hour <= 11:
                pm_target = target.replace(hour=hour + 12)
                if pm_target > now_local:
                    target = pm_target
            if target <= now_local:
                target += timedelta(days=1)
            raw_clean = (text[: cm.start()] + " " + text[cm.end() :]).strip()
            return target.astimezone(timezone.utc), _clean_reminder_task(raw_clean)

    hm = re.search(r"\b(\d{1,2})\s*(am|pm|baje)\b", tl)
    if hm:
        hour = int(hm.group(1))
        marker = hm.group(2)
        if marker == "pm" and hour < 12:
            hour += 12
        elif marker == "am" and hour == 12:
            hour = 0
        elif marker == "baje" and is_evening and 1 <= hour <= 11:
            hour += 12
        if 0 <= hour <= 23:
            target = now_local.replace(hour=hour, minute=0, second=0, microsecond=0)
            if target <= now_local and marker == "baje" and 1 <= hour <= 11:
                pm_target = target.replace(hour=hour + 12)
                if pm_target > now_local:
                    target = pm_target
            if target <= now_local:
                target += timedelta(days=1)
            raw_clean = (text[: hm.start()] + " " + text[hm.end() :]).strip()
            return target.astimezone(timezone.utc), _clean_reminder_task(raw_clean)

    rm = re.search(r"\b(?:in\s+)?(\d+)\s*(s|sec|second|m|min|minute|h|hr|hour|d|day)s?\b", tl)
    if rm:
        val = int(rm.group(1))
        unit = rm.group(2)[0]
        delta = {
            "s": timedelta(seconds=val),
            "m": timedelta(minutes=val),
            "h": timedelta(hours=val),
            "d": timedelta(days=val),
        }[unit]
        raw_clean = (text[: rm.start()] + " " + text[rm.end() :]).strip()
        return (now_local + delta).astimezone(timezone.utc), _clean_reminder_task(raw_clean)

    if any(k in tl for k in ("tomorrow", "kal")):
        return (now_local + timedelta(hours=24)).astimezone(timezone.utc), _clean_reminder_task(text)

    return (now_local + timedelta(minutes=30)).astimezone(timezone.utc), _clean_reminder_task(text)


# ---------------- 8. Owner Live Diagnostics (/diag) ----------------
async def run_diagnostics() -> list[str]:
    """Tests all configured providers live without leaking any keys."""
    from database import db
    lines = [
        f"• <b>Database:</b> {'✅ MongoDB Atlas' if db.use_mongo else '⚠️ Local JSON'}"
    ]
    async with httpx.AsyncClient(timeout=18) as client:
        # Gemini
        if Config.GEMINI_API_KEY:
            ok = False
            notes = []
            gem_headers = {
                "Content-Type": "application/json",
                "x-goog-api-key": Config.GEMINI_API_KEY,
            }
            gem_models = list(dict.fromkeys([Config.GEMINI_MODEL, "gemini-3.5-flash-lite"]))
            endpoints = [
                ("Studio", "https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"),
            ]
            if Config.GEMINI_API_KEY.startswith("AQ."):
                endpoints.append(
                    ("Vertex", "https://aiplatform.googleapis.com/v1/publishers/google/models/{m}:generateContent")
                )
            for tag, tmpl in endpoints:
                last_note = ""
                for m in gem_models:
                    try:
                        r = await client.post(
                            tmpl.format(m=m),
                            headers=gem_headers,
                            json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
                        )
                        if r.status_code == 200:
                            lines.append(f"• <b>Gemini ({tag}):</b> ✅ Working ({m})")
                            ok = True
                            break
                        reason = ""
                        try:
                            err_obj = (r.json() or {}).get("error") or {}
                            reason = err_obj.get("status") or ""
                        except Exception:
                            pass
                        last_note = f"{tag} {r.status_code}" + (f" {reason}" if reason else "")
                        if r.status_code in (400, 401, 403):
                            break
                    except Exception as e:
                        last_note = f"{tag} {type(e).__name__}"
                if ok:
                    break
                if last_note:
                    notes.append(last_note)
            if not ok:
                lines.append(f"• <b>Gemini:</b> ❌ Failed ({' | '.join(notes)})")
        else:
            lines.append("• <b>Gemini:</b> ⚪ Not set")

        # Groq
        if Config.GROQ_API_KEY:
            try:
                r = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {Config.GROQ_API_KEY}"},
                    json={"model": Config.GROQ_MODEL, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
                )
                if r.status_code == 200:
                    lines.append(f"• <b>Groq:</b> ✅ Working ({Config.GROQ_MODEL})")
                else:
                    lines.append(f"• <b>Groq:</b> ❌ HTTP {r.status_code} (check GROQ_API_KEY)")
            except Exception as e:
                lines.append(f"• <b>Groq:</b> ❌ {type(e).__name__}")
        else:
            lines.append("• <b>Groq:</b> ⚪ Not set")

        # OpenAI
        if Config.OPENAI_API_KEY:
            try:
                r = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {Config.OPENAI_API_KEY}"},
                    json={"model": Config.OPENAI_MODEL, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
                )
                if r.status_code == 200:
                    lines.append(f"• <b>OpenAI:</b> ✅ Working ({Config.OPENAI_MODEL})")
                else:
                    reason = ""
                    try:
                        err_obj = (r.json() or {}).get("error") or {}
                        reason = err_obj.get("code") or err_obj.get("type") or ""
                    except Exception:
                        pass
                    lines.append(f"• <b>OpenAI:</b> ❌ HTTP {r.status_code}" + (f" ({reason})" if reason else ""))
            except Exception as e:
                lines.append(f"• <b>OpenAI:</b> ❌ {type(e).__name__}")
        else:
            lines.append("• <b>OpenAI:</b> ⚪ Not set")

        # NVIDIA NIM
        if Config.NVIDIA_API_KEY:
            try:
                r = await client.post(
                    "https://integrate.api.nvidia.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {Config.NVIDIA_API_KEY}"},
                    json={"model": Config.NVIDIA_MODEL, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
                )
                if r.status_code == 200:
                    lines.append(f"• <b>NVIDIA NIM:</b> ✅ Working ({Config.NVIDIA_MODEL})")
                else:
                    lines.append(f"• <b>NVIDIA NIM:</b> ❌ HTTP {r.status_code}")
            except Exception as e:
                lines.append(f"• <b>NVIDIA NIM:</b> ❌ {type(e).__name__}")
        else:
            lines.append("• <b>NVIDIA NIM:</b> ⚪ Not set")

        # OpenRouter
        if Config.OPENROUTER_API_KEY:
            try:
                r = await client.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={"Authorization": f"Bearer {Config.OPENROUTER_API_KEY}"},
                    json={"model": Config.OPENROUTER_MODEL, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
                )
                if r.status_code == 200:
                    lines.append("• <b>OpenRouter:</b> ✅ Working")
                else:
                    lines.append(f"• <b>OpenRouter:</b> ❌ HTTP {r.status_code}")
            except Exception as e:
                lines.append(f"• <b>OpenRouter:</b> ❌ {type(e).__name__}")
        else:
            lines.append("• <b>OpenRouter:</b> ⚪ Not set")

        # Hugging Face Token
        if Config.HF_API_KEY:
            try:
                r = await client.get(
                    "https://huggingface.co/api/whoami-v2",
                    headers={"Authorization": f"Bearer {Config.HF_API_KEY}"},
                )
                if r.status_code == 200:
                    lines.append("• <b>Hugging Face:</b> ✅ Token Valid (FLUX Image / Video)")
                else:
                    lines.append(f"• <b>Hugging Face:</b> ❌ HTTP {r.status_code}")
            except Exception as e:
                lines.append(f"• <b>Hugging Face:</b> ❌ {type(e).__name__}")
        else:
            lines.append("• <b>Hugging Face:</b> ⚪ Not set (Pollinations fallback active)")

        # Cloudflare Workers AI (HD FLUX Images)
        if Config.CLOUDFLARE_ACCOUNT_ID and Config.CLOUDFLARE_API_TOKEN:
            lines.append("• <b>Cloudflare FLUX:</b> ✅ Configured (Free HD Images)")
        else:
            lines.append("• <b>Cloudflare FLUX:</b> ⚪ Not set")

        # deAPI Video & Image
        if Config.DEAPI_API_KEY:
            lines.append("• <b>deAPI (LTX-2.5 Video):</b> ✅ Configured")
        else:
            lines.append("• <b>deAPI (LTX-2.5 Video):</b> ⚪ Not set")

        # fal.ai Video
        lines.append(
            "• <b>fal.ai Video:</b> ✅ Configured" if Config.FAL_API_KEY else "• <b>fal.ai Video:</b> ⚪ Optional (using HF)"
        )

        # Gmail SMTP
        lines.append(
            "• <b>Gmail OTP SMTP:</b> ✅ Configured"
            if (Config.SMTP_EMAIL and Config.SMTP_APP_PASSWORD)
            else "• <b>Gmail OTP SMTP:</b> ❌ Missing"
        )

    return lines


# ---------------- 9. PDF & Code/Text Document Extractor ----------------
ALLOWED_TEXT_EXTS = {
    ".txt", ".py", ".js", ".ts", ".jsx", ".tsx", ".json", ".md", ".html", ".css",
    ".java", ".c", ".cpp", ".h", ".go", ".rs", ".php", ".rb", ".sh", ".yml",
    ".yaml", ".toml", ".ini", ".cfg", ".csv", ".sql", ".xml", ".log", ".env",
}


def extract_document_text(file_bytes: bytes, filename: str) -> str:
    """Extracts readable text from uploaded PDFs or code/text files (up to 14,000 chars)."""
    lower = (filename or "").lower()
    if lower.endswith(".pdf"):
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(file_bytes))
            pages = []
            for p in reader.pages[:25]:
                txt = p.extract_text() or ""
                if txt.strip():
                    pages.append(txt.strip())
            joined = "\n\n".join(pages).strip()
            if not joined:
                raise RuntimeError("This PDF appears to be scanned/image-only and has no readable text.")
            return joined[:14000]
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError("Could not read this PDF file. Please make sure it is not password-protected.")

    ext = "." + lower.rsplit(".", 1)[-1] if "." in lower else ""
    if ext in ALLOWED_TEXT_EXTS or not ext:
        try:
            text = file_bytes.decode("utf-8", errors="replace").strip()
            if not text:
                raise RuntimeError("The uploaded file is empty.")
            return text[:14000]
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError("Could not decode this text/code file.")

    raise RuntimeError(
        "Unsupported file type. Send a PDF or text/code file (.txt, .py, .js, .json, .md, .csv, .html)."
    )


# ---------------- 9. Instagram & YouTube In-Chat Video / MP3 Downloader (yt-dlp) ----------------
def _ytdlp_download_sync(url: str, audio_only: bool = False) -> tuple[bytes, str, str]:
    import os
    import tempfile
    import yt_dlp

    with tempfile.TemporaryDirectory() as tmpdir:
        outtmpl = os.path.join(tmpdir, "media.%(ext)s")
        if audio_only:
            ydl_opts = {
                "format": "bestaudio[filesize<45M]/bestaudio/best",
                "outtmpl": outtmpl,
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "max_filesize": 47 * 1024 * 1024,
                "http_headers": {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            }
        else:
            ydl_opts = {
                "format": "best[ext=mp4][filesize<45M]/bestvideo[ext=mp4][height<=720]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                "merge_output_format": "mp4",
                "outtmpl": outtmpl,
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "max_filesize": 47 * 1024 * 1024,
                "http_headers": {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = (info.get("title") or "AZAI Media")[:80]
            fname = ydl.prepare_filename(info)
            if not os.path.exists(fname):
                files = [os.path.join(tmpdir, f) for f in os.listdir(tmpdir)]
                if not files:
                    raise RuntimeError("Could not download media file.")
                fname = max(files, key=os.path.getsize)
            size = os.path.getsize(fname)
            if size > 49 * 1024 * 1024:
                raise RuntimeError("Video exceeds Telegram 50 MB limit. Try Audio (MP3) instead.")
            with open(fname, "rb") as fh:
                return fh.read(), os.path.basename(fname), title


async def _resolve_share_url(url: str) -> str:
    """Resolves Instagram /share/... shortlinks to canonical /reel/... or /p/... URLs."""
    u = url.strip()
    if "instagram.com/share/" in u.lower():
        try:
            async with httpx.AsyncClient(timeout=12, follow_redirects=True) as client:
                r = await client.get(
                    u,
                    headers={
                        "User-Agent": (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/124.0.0.0 Safari/537.36"
                        )
                    },
                )
                final_u = str(r.url)
                if "instagram.com/" in final_u and "/login" not in final_u:
                    u = final_u.split("?", 1)[0]
        except Exception:
            pass
    elif "instagram.com/" in u.lower() and "?" in u:
        u = u.split("?", 1)[0]
    return u


def _extract_ig_shortcode(url: str) -> Optional[str]:
    m = re.search(r"(?:instagram\.com|instagr\.am)/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{5,})", url, flags=re.IGNORECASE)
    return m.group(1) if m else None


async def _convert_mp4_to_mp3(video_bytes: bytes) -> bytes:
    """Converts downloaded MP4 video bytes into clean MP3 audio via ffmpeg."""
    import os
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        in_p = os.path.join(tmpdir, "in.mp4")
        out_p = os.path.join(tmpdir, "out.mp3")
        with open(in_p, "wb") as fh:
            fh.write(video_bytes)
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-i", in_p, "-vn", "-ab", "128k", "-f", "mp3", out_p,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=30)
        if os.path.exists(out_p) and os.path.getsize(out_p) > 2000:
            with open(out_p, "rb") as fh:
                return fh.read()
    raise RuntimeError("Audio extraction failed.")


async def get_reel_stream_info(url: str) -> dict:
    """
    No-Login Instagram Reel Extractor (Multi-Tier):
    1) Public Embed Page (/embed/captioned/)
    2) Public Mirror OG-Video (ddinstagram / kkinstagram / vxinstagram)
    3) Public Instagram Web GraphQL
    4) yt-dlp Direct URL Extraction
    Returns: {"video_url": str, "title": str, "shortcode": str, "embed_url": str}
    """
    clean_url = await _resolve_share_url(url)
    shortcode = _extract_ig_shortcode(clean_url) or ""
    embed_url = f"https://www.instagram.com/reel/{shortcode}/embed/" if shortcode else clean_url
    desktop_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
    tg_ua = "TelegramBot (like TwitterBot)"

    async with httpx.AsyncClient(timeout=18, follow_redirects=True) as client:
        # Tier 1: Instagram Public Embed Page (zero login required)
        if shortcode:
            for path_type in ("reel", "p"):
                try:
                    r = await client.get(
                        f"https://www.instagram.com/{path_type}/{shortcode}/embed/captioned/",
                        headers={"User-Agent": desktop_ua, "Accept-Language": "en-US,en;q=0.9"},
                    )
                    if r.status_code == 200 and r.text:
                        body = r.text
                        # Look for escaped or raw video_url in embed JSON
                        vm = re.search(r'"video_url"\s*:\s*"([^"]+)"', body)
                        if not vm:
                            vm = re.search(r'\\"video_url\\"\s*:\s*\\"([^\\"]+)\\"', body)
                        if not vm:
                            vm = re.search(r'<video[^>]+src="([^"]+)"', body)
                        if vm:
                            vurl = (
                                vm.group(1)
                                .replace("\\u0026", "&")
                                .replace("\u0026", "&")
                                .replace("\/", "/")
                                .replace("&amp;", "&")
                            )
                            if vurl.startswith("http"):
                                tm = re.search(r'<div class="Caption"[^>]*>(.*?)</div>', body, flags=re.S)
                                title = re.sub(r"<[^>]+>", " ", tm.group(1)).strip()[:80] if tm else f"Instagram Reel ({shortcode})"
                                return {
                                    "video_url": vurl,
                                    "title": html.unescape(title) or f"Instagram Reel ({shortcode})",
                                    "shortcode": shortcode,
                                    "embed_url": embed_url,
                                }
                except Exception:
                    continue

        # Tier 2: Public Embed Mirrors (ddinstagram / kkinstagram / vxinstagram -> TelegramBot OG video)
        if shortcode:
            for mirror_host in ("www.kkinstagram.com", "d.ddinstagram.com", "www.vxinstagram.com"):
                try:
                    r = await client.get(
                        f"https://{mirror_host}/reel/{shortcode}/",
                        headers={"User-Agent": tg_ua, "Accept": "text/html,application/xhtml+xml"},
                    )
                    if r.status_code == 200:
                        ct = r.headers.get("content-type", "").lower()
                        if "video" in ct:
                            return {
                                "video_url": str(r.url),
                                "title": f"Instagram Reel ({shortcode})",
                                "shortcode": shortcode,
                                "embed_url": embed_url,
                            }
                        og_v = re.search(r'<meta[^>]+property="og:video(?::secure_url)?"[^>]+content="([^"]+)"', r.text)
                        if og_v:
                            vurl = html.unescape(og_v.group(1))
                            if vurl.startswith("/"):
                                vurl = f"https://{mirror_host}{vurl}"
                            og_t = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', r.text)
                            title = html.unescape(og_t.group(1))[:80] if og_t else f"Instagram Reel ({shortcode})"
                            return {
                                "video_url": vurl,
                                "title": title,
                                "shortcode": shortcode,
                                "embed_url": embed_url,
                            }
                except Exception:
                    continue

        # Tier 3: Instagram Public GraphQL Web API (anonymous x-ig-app-id)
        if shortcode:
            try:
                gql_vars = json.dumps({"shortcode": shortcode})
                r = await client.get(
                    "https://www.instagram.com/graphql/query/",
                    params={"doc_id": "10015901848480474", "variables": gql_vars},
                    headers={
                        "User-Agent": desktop_ua,
                        "x-ig-app-id": "936619743392459",
                        "Referer": f"https://www.instagram.com/reel/{shortcode}/",
                    },
                )
                if r.status_code == 200:
                    jdata = r.json() or {}
                    media = (jdata.get("data") or {}).get("xdt_shortcode_media") or {}
                    vurl = media.get("video_url")
                    if vurl:
                        owner_u = ((media.get("owner") or {}).get("username") or "").strip()
                        title = f"@{owner_u} — Reel" if owner_u else f"Instagram Reel ({shortcode})"
                        return {
                            "video_url": vurl,
                            "title": title[:80],
                            "shortcode": shortcode,
                            "embed_url": embed_url,
                        }
            except Exception:
                pass

    # Tier 4: yt-dlp direct URL extraction fallback
    def _ytdlp_info_sync(target_u: str) -> dict:
        import yt_dlp
        opts = {
            "quiet": True,
            "no_warnings": True,
            "format": "best[ext=mp4]/best",
            "skip_download": True,
            "http_headers": {"User-Agent": desktop_ua},
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target_u, download=False)
            return {
                "video_url": info.get("url") or "",
                "title": (info.get("title") or "AZAI Reel")[:80],
                "shortcode": shortcode,
                "embed_url": embed_url,
            }

    try:
        info = await asyncio.to_thread(_ytdlp_info_sync, clean_url)
        if info.get("video_url"):
            return info
    except Exception:
        pass

    return {"video_url": "", "title": f"Instagram Reel ({shortcode})" if shortcode else "Reel", "shortcode": shortcode, "embed_url": embed_url}


async def download_social_media(url: str, audio_only: bool = False) -> tuple[bytes, str, str]:
    """
    Downloads an Instagram Reel/Post (ZERO Instagram login required!) or YouTube Video/Short
    for direct in-chat playback.
    """
    clean_url = await _resolve_share_url(url)
    is_insta = any(h in clean_url.lower() for h in ("instagram.com", "instagr.am"))

    # For Instagram: try No-Login Multi-Tier Extractor first before yt-dlp
    if is_insta:
        try:
            info = await get_reel_stream_info(clean_url)
            vurl = info.get("video_url") or ""
            title = info.get("title") or "Instagram Reel"
            if vurl.startswith("http"):
                async with httpx.AsyncClient(timeout=45, follow_redirects=True) as client:
                    vr = await client.get(
                        vurl,
                        headers={
                            "User-Agent": (
                                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                            ),
                            "Referer": "https://www.instagram.com/",
                        },
                    )
                    if vr.status_code == 200 and len(vr.content) > 15000:
                        if len(vr.content) > 49 * 1024 * 1024:
                            raise RuntimeError("Video exceeds Telegram 50 MB limit. Try Audio (MP3) instead.")
                        if audio_only:
                            mp3 = await _convert_mp4_to_mp3(vr.content)
                            return mp3, "azai_reel_audio.mp3", title
                        return vr.content, "azai_reel.mp4", title
        except RuntimeError:
            raise
        except Exception:
            pass

    # Standard yt-dlp path (YouTube, Shorts, and IG fallback)
    return await asyncio.to_thread(_ytdlp_download_sync, clean_url, audio_only)


# ---------------- 10. No-Login Reels / Shorts Discovery Feed (/reels <topic>) ----------------
def _search_reels_sync(topic: str, limit: int = 8) -> list[dict]:
    import yt_dlp

    q = f"{topic.strip()} #shorts" if topic.strip() and topic.strip().lower() != "trending" else "trending viral reels shorts india"
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "playlistend": limit,
    }
    items: list[dict] = []
    with yt_dlp.YoutubeDL(opts) as ydl:
        res = ydl.extract_info(f"ytsearch{limit}:{q}", download=False) or {}
        for entry in res.get("entries") or []:
            if not entry:
                continue
            vid = entry.get("id")
            dur = entry.get("duration") or 0
            # Keep short vertical/reel-length clips (<= 95s or unknown)
            if dur and dur > 95:
                continue
            url = entry.get("url") or (f"https://www.youtube.com/shorts/{vid}" if vid else "")
            if url and not url.startswith("http"):
                url = f"https://www.youtube.com/shorts/{url}"
            if url:
                items.append({
                    "title": (entry.get("title") or "Trending Reel")[:80],
                    "url": url,
                    "uploader": (entry.get("uploader") or entry.get("channel") or "Creator")[:40],
                })
    return items


async def search_reels_nologin(topic: str = "trending", limit: int = 8) -> list[dict]:
    """Finds playable vertical short reels/shorts by topic — zero Instagram login required."""
    return await asyncio.to_thread(_search_reels_sync, topic, limit)
