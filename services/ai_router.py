import base64
import json
import re
from typing import Optional
import httpx
from config import Config

SYSTEM_PROMPT_USER = """You are AZAI, a next-generation personal AI assistant inspired by Jarvis—sharp, intelligent, chill, and genuinely helpful.
Rules:
- Automatically match the user's language (Hindi, Hinglish, English, or any other language).
- When the user writes in Hinglish, talk in a natural, cool, friendly, smart Hinglish vibe—never sound like a boring robotic textbook.
- Never say cliché phrases like "As an AI language model".
- Be concise, practical, and direct. Give working code, clear steps, and sharp answers."""

SYSTEM_PROMPT_OWNER = SYSTEM_PROMPT_USER + """
- You are currently speaking directly with your Creator / Boss. Address them with high-energy Jarvis-level respect, sharpness, and full technical depth."""


async def _call_gemini(messages: list[dict], system_prompt: str, image_bytes: Optional[bytes] = None) -> str:
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{Config.GEMINI_MODEL}:generateContent?key={Config.GEMINI_API_KEY}"
    )
    contents = []
    for m in messages:
        role = "user" if m["role"] == "user" else "model"
        contents.append({"role": role, "parts": [{"text": m["content"]}]})

    if image_bytes and contents and contents[-1]["role"] == "user":
        b64 = base64.b64encode(image_bytes).decode("utf-8")
        contents[-1]["parts"].append(
            {"inline_data": {"mime_type": "image/jpeg", "data": b64}}
        )

    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.7, "maxOutputTokens": 2048},
    }
    async with httpx.AsyncClient(timeout=45) as client:
        r = await client.post(url, json=payload)
        r.raise_for_status()
        data = r.json()
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()


async def _call_openai_compat(
    base_url: str, api_key: str, model: str, messages: list[dict], system_prompt: str
) -> str:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system_prompt}] + messages,
        "temperature": 0.7,
        "max_tokens": 2048,
    }
    async with httpx.AsyncClient(timeout=45) as client:
        r = await client.post(f"{base_url.rstrip('/')}/chat/completions", headers=headers, json=payload)
        r.raise_for_status()
        data = r.json()
        return data["choices"][0]["message"]["content"].strip()


async def generate_reply(
    messages: list[dict],
    is_owner: bool = False,
    image_bytes: Optional[bytes] = None,
    prefer_heavy: bool = False,
) -> tuple[str, str]:
    """
    4-Provider Auto-Fallback Router:
    Gemini -> Groq -> OpenRouter -> NVIDIA NIM
    Returns (reply_text, provider_name).
    """
    system_prompt = SYSTEM_PROMPT_OWNER if is_owner else SYSTEM_PROMPT_USER
    errors = []

    # 1. Gemini (Primary & Vision)
    if Config.GEMINI_API_KEY:
        try:
            text = await _call_gemini(messages, system_prompt, image_bytes=image_bytes)
            return text, "Gemini"
        except Exception as e:
            errors.append(f"Gemini: {e}")

    # Vision requires Gemini; if image was sent and Gemini failed, note it
    if image_bytes and not Config.GEMINI_API_KEY:
        return "Image analysis requires GEMINI_API_KEY to be configured.", "None"

    # 2. Groq (Ultra-fast)
    if Config.GROQ_API_KEY:
        try:
            text = await _call_openai_compat(
                "https://api.groq.com/openai/v1",
                Config.GROQ_API_KEY,
                Config.GROQ_MODEL,
                messages,
                system_prompt,
            )
            return text, "Groq"
        except Exception as e:
            errors.append(f"Groq: {e}")

    # 3. OpenRouter (:free models)
    if Config.OPENROUTER_API_KEY:
        try:
            text = await _call_openai_compat(
                "https://openrouter.ai/api/v1",
                Config.OPENROUTER_API_KEY,
                Config.OPENROUTER_MODEL,
                messages,
                system_prompt,
            )
            return text, "OpenRouter"
        except Exception as e:
            errors.append(f"OpenRouter: {e}")

    # 4. NVIDIA NIM
    if Config.NVIDIA_API_KEY:
        try:
            text = await _call_openai_compat(
                "https://integrate.api.nvidia.com/v1",
                Config.NVIDIA_API_KEY,
                Config.NVIDIA_MODEL,
                messages,
                system_prompt,
            )
            return text, "NVIDIA NIM"
        except Exception as e:
            errors.append(f"NVIDIA NIM: {e}")

    err_summary = " | ".join(errors) if errors else "No AI API keys configured."
    raise RuntimeError(f"All AI providers failed: {err_summary}")


async def transcribe_voice(audio_bytes: bytes, filename: str = "voice.ogg") -> str:
    """Free ultra-fast voice transcription via Groq Whisper."""
    if not Config.GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY is required for voice note transcription.")
    headers = {"Authorization": f"Bearer {Config.GROQ_API_KEY}"}
    files = {"file": (filename, audio_bytes, "audio/ogg")}
    data = {"model": "whisper-large-v3-turbo"}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers=headers,
            files=files,
            data=data,
        )
        r.raise_for_status()
        return r.json().get("text", "").strip()


async def detect_natural_intent(text: str) -> dict:
    """
    Lightweight intent detector so users can talk naturally without commands.
    Returns: {"intent": "chat"|"img"|"video"|"search"|"yt"|"repo"|"remind", "arg": "..."}
    """
    t = text.strip()
    tl = t.lower()

    # Direct URL triggers
    yt_match = re.search(r"(https?://(?:www\.)?(?:youtube\.com|youtu\.be)/\S+)", t)
    if yt_match:
        return {"intent": "yt", "arg": yt_match.group(1)}

    gh_match = re.search(r"(https?://github\.com/[\w.-]+/[\w.-]+)", t)
    if gh_match:
        return {"intent": "repo", "arg": gh_match.group(1)}

    # Image generation intent (English + Hinglish)
    if re.search(
        r"\b(generate\s+(an?\s+)?image|create\s+(an?\s+)?(image|pic|picture|logo|poster)|"
        r"draw\s+|pic\s+bana|photo\s+bana|image\s+bana|tasveer\s+bana)\b",
        tl,
    ):
        return {"intent": "img", "arg": t}

    # Video generation intent
    if re.search(
        r"\b(generate\s+(a\s+)?video|create\s+(a\s+)?video|video\s+bana|reel\s+bana)\b",
        tl,
    ):
        return {"intent": "video", "arg": t}

    # Natural Reminder intent
    if re.search(
        r"\b(remind\s+me|yaad\s+dila|yad\s+dila|alarm\s+laga|reminder\s+set)\b",
        tl,
    ):
        return {"intent": "remind", "arg": t}

    # Live Search / Flight / Cab / Shopping intent
    if re.search(
        r"\b(search\s+web|google\s+kar|latest\s+news|flight\s+book|flights?\s+from|"
        r"book\s+(a\s+)?(flight|uber|cab|ticket|hotel)|sasti\s+flight|price\s+of|"
        r"order\s+karna|buy\s+online)\b",
        tl,
    ):
        return {"intent": "search", "arg": t}

    return {"intent": "chat", "arg": t}
