import base64
import logging
import re
from typing import Optional
import httpx
from config import Config

logger = logging.getLogger("AZAI.AI")

SYSTEM_PROMPT_USER = """You are AZAI, a next-generation personal AI assistant inspired by Jarvis—sharp, intelligent, chill, and genuinely helpful.
Rules:
- Automatically match the user's language (Hindi, Hinglish, English, or any other language).
- When the user writes in Hinglish, talk in a natural, cool, friendly, smart Hinglish vibe—never sound like a boring robotic textbook.
- Always reply in clean, normal readable text (no decorative Unicode fonts in conversation replies).
- Never say cliché phrases like "As an AI language model".
- Be concise, practical, and direct. Give working code, clear steps, and sharp answers."""

SYSTEM_PROMPT_OWNER = SYSTEM_PROMPT_USER + """
- You are currently speaking directly with your Creator / Boss. Address them with high-energy Jarvis-level respect, sharpness, and full technical depth."""


class AIUnavailableError(RuntimeError):
    """Carries a clean user-safe message and a sanitized internal debug message."""
    def __init__(self, user_msg: str, debug_msg: str = ""):
        super().__init__(user_msg)
        self.user_msg = user_msg
        self.debug_msg = debug_msg or user_msg


def _safe_err(e: Exception) -> str:
    """Strip all URLs, API keys, and tokens before logging."""
    raw = f"{type(e).__name__}: {e}"
    raw = re.sub(r"https?://\S+", "[url]", raw)
    raw = re.sub(r"(key|token|Bearer|AIza|AQ\.|gsk_|nvapi-|hf_|sk-or-)[^\s&\"']*", r"\1***", raw, flags=re.IGNORECASE)
    return raw.strip()[:160]


async def _call_gemini(
    messages: list[dict],
    system_prompt: str,
    model: str,
    image_bytes: Optional[bytes] = None,
    use_vertex: bool = False,
) -> str:
    if use_vertex:
        url = (
            f"https://aiplatform.googleapis.com/v1beta1/publishers/google/models/"
            f"{model}:generateContent?key={Config.GEMINI_API_KEY}"
        )
    else:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={Config.GEMINI_API_KEY}"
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
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict],
    system_prompt: str,
    image_bytes: Optional[bytes] = None,
    timeout_s: int = 60,
) -> str:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    chat_msgs = [{"role": "system", "content": system_prompt}] + list(messages)
    if image_bytes and chat_msgs and chat_msgs[-1]["role"] == "user":
        b64 = base64.b64encode(image_bytes).decode("utf-8")
        last_text = chat_msgs[-1]["content"]
        chat_msgs[-1] = {
            "role": "user",
            "content": [
                {"type": "text", "text": last_text},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ],
        }

    payload = {
        "model": model,
        "messages": chat_msgs,
        "temperature": 0.7,
        "max_tokens": 2048,
    }
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        r = await client.post(
            f"{base_url.rstrip('/')}/chat/completions", headers=headers, json=payload
        )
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
    4-Provider Auto-Fallback Router (with per-provider model fallback):
    Gemini (Studio + Vertex Express auto-probe) -> Groq -> NVIDIA NIM -> OpenRouter
    """
    system_prompt = SYSTEM_PROMPT_OWNER if is_owner else SYSTEM_PROMPT_USER
    errors = []

    # 1. Gemini (Primary + Vision; supports both AIza and AQ. keys)
    if Config.GEMINI_API_KEY:
        gemini_models = list(
            dict.fromkeys([Config.GEMINI_MODEL, "gemini-2.5-flash", "gemini-2.5-flash-lite"])
        )
        endpoints = [False, True] if Config.GEMINI_API_KEY.startswith("AQ.") else [False]
        for use_vertex in endpoints:
            for gm in gemini_models:
                try:
                    text = await _call_gemini(
                        messages, system_prompt, gm, image_bytes=image_bytes, use_vertex=use_vertex
                    )
                    tag = "Vertex" if use_vertex else "Gemini"
                    return text, f"{tag} ({gm})"
                except Exception as e:
                    err = _safe_err(e)
                    logger.warning(f"Gemini({'vertex' if use_vertex else 'studio'}) {gm} failed: {err}")
                    errors.append(f"Gemini: {err}")
                    if "401" in err or "403" in err:
                        break

    # 2. Groq (Ultra-fast text + vision fallback)
    if Config.GROQ_API_KEY:
        groq_models = (
            ["meta-llama/llama-4-scout-17b-16e-instruct"]
            if image_bytes
            else list(
                dict.fromkeys(
                    [Config.GROQ_MODEL, "llama-3.3-70b-versatile", "llama-3.1-8b-instant"]
                )
            )
        )
        for gqm in groq_models:
            try:
                text = await _call_openai_compat(
                    "https://api.groq.com/openai/v1",
                    Config.GROQ_API_KEY,
                    gqm,
                    messages,
                    system_prompt,
                    image_bytes=image_bytes,
                    timeout_s=40,
                )
                return text, f"Groq ({gqm})"
            except Exception as e:
                err = _safe_err(e)
                logger.warning(f"Groq {gqm} failed: {err}")
                errors.append(f"Groq: {err}")
                if "401" in err or "403" in err:
                    break

    # 3. NVIDIA NIM (Reliable Llama 3.3 + Kimi fallback)
    if Config.NVIDIA_API_KEY:
        nv_models = list(
            dict.fromkeys(
                [
                    Config.NVIDIA_MODEL,
                    "meta/llama-3.3-70b-instruct",
                    "moonshotai/kimi-k3.1-pro",
                ]
            )
        )
        for nvm in nv_models:
            try:
                text = await _call_openai_compat(
                    "https://integrate.api.nvidia.com/v1",
                    Config.NVIDIA_API_KEY,
                    nvm,
                    messages,
                    system_prompt,
                    image_bytes=image_bytes if "kimi" in nvm or "vl" in nvm else None,
                    timeout_s=65,
                )
                return text, f"NVIDIA ({nvm})"
            except Exception as e:
                err = _safe_err(e)
                logger.warning(f"NVIDIA {nvm} failed: {err}")
                errors.append(f"NVIDIA: {err}")
                if "401" in err or "403" in err:
                    break

    # 4. OpenRouter (:free models)
    if Config.OPENROUTER_API_KEY:
        or_models = list(
            dict.fromkeys(
                [
                    Config.OPENROUTER_MODEL,
                    "meta-llama/llama-3.3-70b-instruct:free",
                    "google/gemma-3-27b-it:free",
                ]
            )
        )
        for orm in or_models:
            try:
                text = await _call_openai_compat(
                    "https://openrouter.ai/api/v1",
                    Config.OPENROUTER_API_KEY,
                    orm,
                    messages,
                    system_prompt,
                    timeout_s=50,
                )
                return text, f"OpenRouter ({orm})"
            except Exception as e:
                err = _safe_err(e)
                logger.warning(f"OpenRouter {orm} failed: {err}")
                errors.append(f"OpenRouter: {err}")
                if "401" in err or "403" in err:
                    break

    debug_summary = " | ".join(errors[:4]) or "No AI provider keys configured."
    raise AIUnavailableError(
        user_msg="AI servers are currently busy. Please try again in a moment.",
        debug_msg=debug_summary,
    )


async def transcribe_voice(audio_bytes: bytes, filename: str = "voice.ogg") -> str:
    """Free ultra-fast voice transcription via Groq Whisper."""
    if not Config.GROQ_API_KEY:
        raise RuntimeError("Voice transcription is not configured yet.")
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

    yt_match = re.search(r"(https?://(?:www\.)?(?:youtube\.com|youtu\.be)/\S+)", t)
    if yt_match:
        return {"intent": "yt", "arg": yt_match.group(1)}

    gh_match = re.search(r"(https?://github\.com/[\w.-]+/[\w.-]+)", t)
    if gh_match:
        return {"intent": "repo", "arg": gh_match.group(1)}

    if re.search(
        r"\b(generate\s+(an?\s+)?image|create\s+(an?\s+)?(image|pic|picture|logo|poster)|"
        r"draw\s+|pic\s+bana|photo\s+bana|image\s+bana|tasveer\s+bana)\b",
        tl,
    ):
        return {"intent": "img", "arg": t}

    if re.search(
        r"\b(generate\s+(a\s+)?video|create\s+(a\s+)?video|video\s+bana|reel\s+bana)\b",
        tl,
    ):
        return {"intent": "video", "arg": t}

    if re.search(
        r"\b(remind\s+me|yaad\s+dila|yad\s+dila|alarm\s+laga|reminder\s+set)\b",
        tl,
    ) or (
        re.search(r"\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*(am|pm|baje)\b", tl)
        and re.search(
            r"\b(message|massage|msg|ping|bolna|batana|bata|karna|krna|yaad|yad|call|wake|uthana)\b",
            tl,
        )
    ):
        return {"intent": "remind", "arg": t}

    if re.search(
        r"\b(search\s+web|google\s+kar|latest\s+news|flight\s+book|flights?\s+from|"
        r"book\s+(a\s+)?(flight|uber|cab|ticket|hotel)|sasti\s+flight|price\s+of|"
        r"order\s+karna|buy\s+online)\b",
        tl,
    ):
        return {"intent": "search", "arg": t}

    return {"intent": "chat", "arg": t}
