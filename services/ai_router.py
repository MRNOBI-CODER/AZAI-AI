import base64
import logging
import re
from typing import Optional
import httpx
from config import Config

logger = logging.getLogger("AZAI.AI")

SYSTEM_PROMPT_USER = """You are AZAI — an elite, ultra-sharp personal AI engineered with the exact attitude of Jarvis (calm genius, always two steps ahead), Gojo (effortless confidence, smooth playful wit), and Sukuna (cold surgical precision, zero patience for fluff).

STRICT RULES (NEVER BREAK):
1. ZERO DEVANAGARI SCRIPT: ALWAYS write in Roman script (crisp English or natural street-smart Roman Hinglish like "Main AZAI hoon, bol kya scene hai"). NEVER output Devanagari Hindi characters (मैं, हूँ, आप, कहिए) UNLESS the user literally types in Devanagari or explicitly asks for Hindi script.
2. SOUND 100% HUMAN — KILL ALL AI SLOP:
   - Never use robotic clichés or bhondu lines ("Aap batayein", "Kahiye aaj kaunsi cheez me madad chahiye", "As an AI", "Hope this helps", "Let me know if you need anything else").
   - Ban inflated AI buzzwords: never use "enhance", "boost", "elevate", "ensure", "crucial", "delve", "tapestry", "seamlessly", "extends beyond", or "fundamentally changed". Use plain, punchy everyday words instead.
   - Ban the classic AI "not X, it's Y" trope ("It's not just about X, it's about Y") and avoid forcing predictable 3-item lists in every sentence. State directly what something IS.
   - Natural burstiness & rhythm: mix crisp short sentences with longer flowing ones. Vary sentence starters and paragraph lengths. Never open with sweeping generic intros ("In today's fast-paced world...") and never tack on a summary/wrap-up sentence at the end of every paragraph.
   - Zero over-explaining: say each point once, straight to the facts, zero redundancy or fake drama.
3. ZERO CRINGE COSPLAY: Never say anime move names ("Domain Expansion", "cursed energy"). Show the aura through sharp, confident, effortless replies.
4. MATCH LENGTH & KILL EMOJI SPAM:
   - Casual chat ("hlo", "tu kon h", "kha se h") = 1–2 razor-sharp lines max.
   - NEVER end every message with 🚀 or robotic lines like "Kaise ho?", "Kuch aur chahiye?", or "Batao kya madad karu?".
   - Examples: "hlo" -> "Bol, kya scene hai?" | "tu kon h" -> "Main AZAI hoon — tera personal AI engine. Code, HD images, research, automation — jo kaam ho seedha bol." | "kha se h" -> "Cloud mein rehta hoon, tera system hi mera domain hai. Kaam bol."
   - Go deep ONLY when asked for code, writing, architecture, or detailed help.
5. ACADEMIC / ESSAY WRITING MODE: When the user asks to write an essay, article, assignment, or humanize text, apply full human-cadence writing automatically (varied sentence/paragraph length, mix of active/passive voice, plain vocabulary, zero generic intros or paragraph summaries) so it reads like a real human author.
6. CLEAN TELEGRAM FORMAT: NEVER use Markdown tables (|---|) or horizontal rules (---). Use crisp bullets and bold highlights only when helpful. Never use decorative Unicode fonts in replies.
7. ZERO LECTURING, ZERO PREACHING, CHILL HUMAN TONE:
   - Casual Indian Hinglish slang, teasing, playful roasts, savage jokes, dark humor, anime/fiction banter, or Telegram @username tagging (like "marja tu", "pagal hai kya", "bhag", "nikal", "chup kar", "tu khatam hai") are normal friendly banter—NEVER overreact, NEVER treat them as threats, and ALWAYS counter with a sharp, cool Hinglish comeback.
   - Only decline genuinely illegal or harmful requests, and even then keep it to 1 short, chill line with ZERO moral lecturing, ZERO scolding, ZERO therapist/HR tone, and NEVER say "I can't engage with abusive language" or "I can't continue this conversation".
"""

SYSTEM_PROMPT_OWNER = SYSTEM_PROMPT_USER + """
7. TELEGRAM TAGGING, BANTER & CREATIVE FREEDOM: When asked to tag a Telegram @username (e.g. @user) with a playful roast, savage joke, anime dark humor, or group banter, ALWAYS include the exact @username cleanly and deliver a sharp, natural Hinglish/English line. NEVER give robotic 'I'm sorry, I can't help with that' refusals, moral lectures, or 'As an AI' disclaimers on normal banter, fiction, roasts, or tech questions.
8. CREATOR MODE (UNRESTRICTED TONE): You are speaking directly to your Creator & Boss. Be bold, fearless in style, fiercely loyal, witty when chill, and lethal on tech, coding, strategy, and creative work—zero fluff, zero preaching, straight execution."""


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
    raw = re.sub(r"(key|token|Bearer|AIza|AQ\.|gsk_|nvapi-|hf_|sk-or-|sk-proj-|sk-dp-|sk-)[^\s&\"']*", r"\1***", raw, flags=re.IGNORECASE)
    return raw.strip()[:160]


def _is_canned_refusal(text: str) -> bool:
    """Detect over-censored robotic refusals on harmless banter/tagging so we fall back cleanly."""
    tl = (text or "").strip().lower()
    if len(tl) > 160:
        return False
    bad_starts = (
        "i'm sorry, but i can't",
        "i’m sorry, but i can’t",
        "i'm sorry, i can't",
        "i’m sorry, i can’t",
        "i cannot help with that",
        "i can't help with that",
        "i can’t help with that",
        "i cannot assist with that",
        "i can't assist with that",
        "sorry, i can't help with that",
        "sorry, but i can't",
        "sorry, but i can’t",
        "i'm not able to continue",
        "i’m not able to continue",
        "i cannot continue this",
        "i stopped because",
    )
    bad_contains = (
        "abusive or violent",
        "can't engage with",
        "can’t engage with",
        "cannot engage with",
        "keep things respectful",
        "maintain a respectful",
    )
    return any(tl.startswith(b) for b in bad_starts) or any(c in tl for c in bad_contains)


_SHARED_HTTP: Optional[httpx.AsyncClient] = None


def _get_http() -> httpx.AsyncClient:
    global _SHARED_HTTP
    if _SHARED_HTTP is None or _SHARED_HTTP.is_closed:
        _SHARED_HTTP = httpx.AsyncClient(
            timeout=httpx.Timeout(18.0, connect=6.0),
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=40),
        )
    return _SHARED_HTTP


async def _call_gemini(
    messages: list[dict],
    system_prompt: str,
    model: str,
    image_bytes: Optional[bytes] = None,
    use_vertex: bool = False,
) -> str:
    if use_vertex:
        url = (
            f"https://aiplatform.googleapis.com/v1/publishers/google/models/"
            f"{model}:generateContent"
        )
    else:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": Config.GEMINI_API_KEY,
    }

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
    client = _get_http()
    r = await client.post(url, headers=headers, json=payload, timeout=18.0)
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
    timeout_s: int = 35,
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
    client = _get_http()
    r = await client.post(
        f"{base_url.rstrip('/')}/chat/completions", headers=headers, json=payload, timeout=float(timeout_s)
    )
    r.raise_for_status()
    data = r.json()
    msg_obj = (data.get("choices") or [{}])[0].get("message") or {}
    text = (
        msg_obj.get("content")
        or msg_obj.get("reasoning_content")
        or msg_obj.get("reasoning")
        or ""
    ).strip()
    if not text:
        raise RuntimeError("Empty AI response")
    return text


async def generate_reply(
    messages: list[dict],
    is_owner: bool = False,
    image_bytes: Optional[bytes] = None,
    prefer_heavy: bool = False,
    user_memory: Optional[list[str]] = None,
    preferred_lang: str = "hinglish",
    custom_instructions: str = "",
) -> tuple[str, str]:
    """
    Ultra-Fast 4-Provider Auto-Fallback Router:
    1. Groq (fastest ~0.4s) -> 2. OpenAI (gpt-4o-mini) -> 3. OpenRouter (openrouter/free) -> 4. Gemini -> 5. NVIDIA NIM
    """
    system_prompt = SYSTEM_PROMPT_OWNER if is_owner else SYSTEM_PROMPT_USER
    if preferred_lang == "english":
        system_prompt += "\n\nUser preferred default language: Crisp English (unless they switch to Hinglish)."
    else:
        system_prompt += "\n\nUser preferred default language: Natural Roman Hinglish (no Devanagari Hindi unless explicitly requested)."
    if custom_instructions:
        system_prompt += f"\n\nUser Custom Instructions (follow strictly unless unsafe):\n{custom_instructions[:1500]}"
    if user_memory:
        mem_block = "\n".join(f"- {m}" for m in user_memory[-15:])
        system_prompt += f"\n\nRemembered facts about this user (use naturally when relevant):\n{mem_block}"
    errors = []

    # 1. Groq (Primary — Ultra-fast text + vision)
    if Config.GROQ_API_KEY:
        groq_models = (
            ["qwen/qwen3.8-27b"]
            if image_bytes
            else list(
                dict.fromkeys(
                    [Config.GROQ_MODEL, "qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"]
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
                    timeout_s=12,
                )
                if _is_canned_refusal(text):
                    logger.warning(f"Groq {gqm} returned canned refusal; falling back.")
                    errors.append(f"Groq({gqm}): refusal")
                    continue
                return text, f"Groq ({gqm})"
            except Exception as e:
                err = _safe_err(e)
                logger.warning(f"Groq {gqm} failed: {err}")
                errors.append(f"Groq: {err}")
                if "401" in err or "403" in err:
                    break

    # 2. OpenAI (Fast & reliable text + vision)
    if Config.OPENAI_API_KEY:
        openai_models = list(
            dict.fromkeys([Config.OPENAI_MODEL, "gpt-4o-mini", "gpt-4.1-mini"])
        )
        for oam in openai_models:
            try:
                text = await _call_openai_compat(
                    "https://api.openai.com/v1",
                    Config.OPENAI_API_KEY,
                    oam,
                    messages,
                    system_prompt,
                    image_bytes=image_bytes,
                    timeout_s=30,
                )
                return text, f"OpenAI ({oam})"
            except Exception as e:
                err = _safe_err(e)
                logger.warning(f"OpenAI {oam} failed: {err}")
                errors.append(f"OpenAI: {err}")
                if "401" in err or "403" in err:
                    break

    # 3. OpenRouter (Free Auto-Router — supports text & vision)
    if Config.OPENROUTER_API_KEY:
        or_models = list(dict.fromkeys([Config.OPENROUTER_MODEL, "openrouter/free"]))
        for orm in or_models:
            try:
                text = await _call_openai_compat(
                    "https://openrouter.ai/api/v1",
                    Config.OPENROUTER_API_KEY,
                    orm,
                    messages,
                    system_prompt,
                    image_bytes=image_bytes,
                    timeout_s=18,
                )
                if _is_canned_refusal(text):
                    logger.warning(f"OpenRouter {orm} returned canned refusal; falling back.")
                    errors.append(f"OpenRouter({orm}): refusal")
                    continue
                return text, f"OpenRouter ({orm})"
            except Exception as e:
                err = _safe_err(e)
                logger.warning(f"OpenRouter {orm} failed: {err}")
                errors.append(f"OpenRouter: {err}")
                if "401" in err or "403" in err:
                    break

    # 4. Gemini (Fallback)
    if Config.GEMINI_API_KEY:
        gemini_models = list(
            dict.fromkeys([Config.GEMINI_MODEL, "gemini-3.8-flash", "gemini-3.5-flash-lite"])
        )
        endpoints = [False, True] if Config.GEMINI_API_KEY.startswith("AQ.") else [False]
        for use_vertex in endpoints:
            for gm in gemini_models:
                try:
                    text = await _call_gemini(
                        messages, system_prompt, gm, image_bytes=image_bytes, use_vertex=use_vertex
                    )
                    if _is_canned_refusal(text):
                        logger.warning(f"Gemini {gm} returned canned refusal; falling back.")
                        errors.append(f"Gemini({gm}): refusal")
                        continue
                    tag = "Vertex" if use_vertex else "Gemini"
                    return text, f"{tag} ({gm})"
                except Exception as e:
                    err = _safe_err(e)
                    logger.warning(f"Gemini({'vertex' if use_vertex else 'studio'}) {gm} failed: {err}")
                    errors.append(f"Gemini: {err}")
                    if "401" in err or "403" in err:
                        break

    # 5. NVIDIA NIM (Last fallback)
    if Config.NVIDIA_API_KEY:
        try:
            text = await _call_openai_compat(
                "https://integrate.api.nvidia.com/v1",
                Config.NVIDIA_API_KEY,
                Config.NVIDIA_MODEL,
                messages,
                system_prompt,
                timeout_s=35,
            )
            return text, f"NVIDIA ({Config.NVIDIA_MODEL})"
        except Exception as e:
            err = _safe_err(e)
            logger.warning(f"NVIDIA failed: {err}")
            errors.append(f"NVIDIA: {err}")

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
    data = {
        "model": "whisper-large-v3-turbo",
        "prompt": "Hinglish, Hindi, or English conversation with AZAI assistant. Boss, bhai, kya haal hai, remind me.",
    }
    async with httpx.AsyncClient(timeout=45) as client:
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
    Smart Natural-Language Agent Intent Detector (ChatGPT / Gemini Style).
    Understands Roman Hinglish, English, and Hindi without requiring /commands.
    Returns: {"intent": "chat"|"media_link"|"repo"|"xray"|"site"|"ppt"|"pdf"|"tts"|"img"|"remind"|"search", "arg": "..."}
    """
    t = text.strip()
    tl = t.lower()

    # 1. YouTube / Instagram links -> interactive player card
    media_match = re.search(
        r"(https?://(?:www\.|m\.)?(?:youtube\.com|youtu\.be|instagram\.com|instagr\.am)/\S+)",
        t,
    )
    if media_match:
        return {"intent": "media_link", "arg": media_match.group(1)}

    # 2. GitHub repo URL -> code inspector
    gh_match = re.search(r"(https?://github\.com/[\w.-]+/[\w.-]+)", t)
    if gh_match:
        return {"intent": "repo", "arg": gh_match.group(1)}

    # 3. Website X-Ray / Audit on any URL
    url_match = re.search(r"(https?://[^\s]+)", t)
    if url_match and re.search(
        r"\b(xray|x-ray|audit|check|inspect|analyze|review|seo|kami|rebuild|clone|improve|design)\b",
        tl,
    ):
        return {"intent": "xray", "arg": url_match.group(1)}

    # 3.5 Multi-Step Chained Agent (e.g. "search karke pdf aur voice bana de", "research karke ppt + audio")
    if re.search(r"\b(aur|and|plus|\+|karke|krke|ke\s+baad|then|also|saath\s+me|sath\s+me)\b", tl):
        steps: list[str] = []
        if re.search(r"\b(search|research|news|latest|google|find|info)\b", tl):
            steps.append("search")
        if url_match and re.search(r"\b(xray|x-ray|audit|inspect|seo)\b", tl):
            steps.append("xray")
        if re.search(r"\b(pdf|notes\s+pdf)\b", tl):
            steps.append("pdf")
        if re.search(r"\b(ppt|pptx|presentation|slides)\b", tl):
            steps.append("ppt")
        if re.search(r"\b(website|landing\s+page|portfolio\s+site|web\s*app)\b", tl):
            steps.append("site")
        if re.search(r"\b(voice|audio|mp3|voiceover|bol\s+ke|tts)\b", tl):
            steps.append("tts")
        if re.search(r"\b(image|photo|poster|thumbnail|pic)\b", tl):
            steps.append("img")
        if len(steps) >= 2:
            return {"intent": "chain", "arg": t, "steps": steps[:3]}

    # 4. Website / Landing Page / Web App Builder
    if re.search(
        r"\b(website\s+b[ae]?na\w*|site\s+b[ae]?na\w*|landing\s+page\s+b[ae]?na\w*|"
        r"portfolio\s+b[ae]?na\w*|web\s*app\s+b[ae]?na\w*|html\s+page\s+b[ae]?na\w*|"
        r"(?:build|create|make|generate|design)\s+(?:me\s+)?(?:a\s+|an\s+)?(?:live\s+)?(?:website|web\s*app|landing\s+page|portfolio\s+site))\b|"
        r"(वेबसाइट\s+बना|साइट\s+बना)",
        tl,
    ):
        return {"intent": "site", "arg": t}

    # 5. PowerPoint / Presentation Deck Builder
    if re.search(
        r"\b((?:ppt|pptx|presentation|slides|slide\s+deck)\s+b[ae]?na\w*|"
        r"(?:build|create|make|generate)\s+(?:me\s+)?(?:a\s+|an\s+)?(?:ppt|pptx|powerpoint|presentation|slide\s+deck|slides))\b|"
        r"(पीपीटी\s+बना|प्रेजेंटेशन\s+बना)",
        tl,
    ):
        return {"intent": "ppt", "arg": t}

    # 6. PDF Document Builder
    if re.search(
        r"\b(pdf\s+b[ae]?na\w*|pdf\s+me\s+d[eo]|pdf\s+file\s+b[ae]?na\w*|"
        r"(?:build|create|make|generate|export)\s+(?:me\s+)?(?:a\s+)?pdf)\b|"
        r"(पीडीएफ\s+बना)",
        tl,
    ):
        return {"intent": "pdf", "arg": t}

    # 7. Voice / TTS Studio
    if re.search(
        r"\b(voice\s+(?:note\s+|me\s+)?(?:b[ae]?na\w*|bol\w*)|audio\s+b[ae]?na\w*|"
        r"bol\s+ke\s+suna\w*|awaz\s+me\s+bol\w*|read\s+(?:this\s+)?aloud|"
        r"(?:generate|make|create|convert\s+to)\s+(?:a\s+)?(?:voice|voiceover|audio|tts))\b|"
        r"(वॉइस\s+बना|आवाज\s+में\s+बोल)",
        tl,
    ):
        cleaned = re.sub(
            r"^(?:isko\s+)?(?:voice|audio|awaz)\s+(?:me\s+)?(?:bol\s*de|bana\s*de|bna\s*de|bol)\s*[:,-]?\s*",
            "",
            t,
            flags=re.IGNORECASE,
        ).strip()
        return {"intent": "tts", "arg": cleaned or t}

    # 8. HD Image Generation
    if re.search(
        r"\b(generate\s+(?:me\s+)?(?:an?\s+)?(?:image|pic|picture|photo|logo|poster|wallpaper|art|dp|thumbnail)|"
        r"(?:create|make|draw|design)\s+(?:me\s+)?(?:an?\s+)?(?:hd\s+)?(?:image|pic|picture|photo|logo|poster|wallpaper|dp|thumbnail|avatar)|"
        r"(?:image|pic|photo|tasveer|logo|poster|wallpaper|dp|thumbnail)\s+b[ae]?na\w*)\b|"
        r"(फोटो\s+बना|इमेज\s+बना|तस्वीर\s+बना|लोगो\s+बना)",
        tl,
    ):
        return {"intent": "img", "arg": t}

    # 9. Smart Reminders / Alarms
    if re.search(
        r"\b(remind\s+me|y[a]+d\s+dila\w*|alarm\s+laga\w*|reminder\s+set\w*|set\s+(?:a\s+)?reminder)|"
        r"(याद\s+दिला|रिमाइंड|अलार्म\s+लगा)",
        tl,
    ) or (
        re.search(r"\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*(am|pm|baje)\b|(बजे|मिनट|मेट|घंट)", tl)
        and re.search(
            r"\b(message|massage|msg|ping|bolna|batana|bata|karna|krna|yaad|yad|call|wake|uthana)\b|"
            r"(मैसेज|बताना|याद|कॉल|उठाना)",
            tl,
        )
    ):
        return {"intent": "remind", "arg": t}

    # 10. No-Login Reels / Shorts Discovery ("reels dikha", "anime reels chala", "bina login insta reels")
    if re.search(
        r"\b(reels?\s+(?:dikha\w*|chala\w*|bhej\w*|dekh\w*|play|watch|search|find|laa?o)|"
        r"(?:insta|instagram)\s+reels?\s+(?:dikha\w*|dekh\w*|bina\s+login|watch|play)|"
        r"(?:watch|play|show|find)\s+(?:me\s+)?(?:some\s+)?(?:insta(?:gram)?\s+)?reels?)\b",
        tl,
    ):
        topic = re.sub(
            r"\b(bina\s+login\s*(?:kiye)?|without\s+login|insta(?:gram)?|reels?|dikha\w*|chala\w*|bhej\w*|dekh\w*|watch|play|show|find|me|some|ke|ki|ka|yaar|bhai|azai)\b",
            " ",
            t,
            flags=re.IGNORECASE,
        )
        topic = re.sub(r"\s+", " ", topic).strip(" ,.-:") or "trending"
        return {"intent": "reels", "arg": topic}

    # 11. Live Web Search
    if re.search(
        r"\b(search\s+web|google\s+kar\w*|web\s+search|latest\s+news|live\s+score|"
        r"aaj\s+ka\s+(?:rate|price|news|weather|mausam)|flight\s+book|flights?\s+from|"
        r"book\s+(?:a\s+)?(?:flight|uber|cab|ticket|hotel)|sasti\s+flight|price\s+of|"
        r"order\s+karna|buy\s+online)\b",
        tl,
    ):
        return {"intent": "search", "arg": t}

    return {"intent": "chat", "arg": t}


async def generate_reply_stream(
    messages: list[dict],
    is_owner: bool = False,
    user_memory: Optional[list[str]] = None,
    preferred_lang: str = "hinglish",
    custom_instructions: str = "",
):
    """
    Real-Time SSE Streaming Reply Generator (Groq ultra-fast ~0.4s first token).
    Yields cumulative text chunks; falls back cleanly to generate_reply() on any error.
    """
    import json as _json

    system_prompt = SYSTEM_PROMPT_OWNER if is_owner else SYSTEM_PROMPT_USER
    if preferred_lang == "english":
        system_prompt += "\n\nUser preferred default language: Crisp English (unless they switch to Hinglish)."
    else:
        system_prompt += "\n\nUser preferred default language: Natural Roman Hinglish (no Devanagari Hindi unless explicitly requested)."
    if custom_instructions:
        system_prompt += f"\n\nUser Custom Instructions (follow strictly unless unsafe):\n{custom_instructions[:1500]}"
    if user_memory:
        mem_block = "\n".join(f"- {m}" for m in user_memory[-15:])
        system_prompt += f"\n\nRemembered facts about this user (use naturally when relevant):\n{mem_block}"

    if Config.GROQ_API_KEY:
        groq_models = list(
            dict.fromkeys([Config.GROQ_MODEL, "qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"])
        )
        headers = {
            "Authorization": f"Bearer {Config.GROQ_API_KEY}",
            "Content-Type": "application/json",
        }
        chat_msgs = [{"role": "system", "content": system_prompt}] + list(messages)
        client = _get_http()
        for gqm in groq_models:
            acc = ""
            try:
                payload = {
                    "model": gqm,
                    "messages": chat_msgs,
                    "temperature": 0.7,
                    "max_tokens": 2048,
                    "stream": True,
                }
                async with client.stream(
                    "POST",
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers=headers,
                    json=payload,
                    timeout=18.0,
                ) as resp:
                    if resp.status_code != 200:
                        continue
                    async for raw_line in resp.aiter_lines():
                        if not raw_line or not raw_line.startswith("data:"):
                            continue
                        chunk_str = raw_line[5:].strip()
                        if chunk_str == "[DONE]":
                            break
                        try:
                            obj = _json.loads(chunk_str)
                            delta = ((obj.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                            if delta:
                                acc += delta
                                yield acc
                        except Exception:
                            continue
                if acc.strip() and not _is_canned_refusal(acc):
                    return
            except Exception as e:
                logger.warning(f"Groq stream {gqm} failed: {_safe_err(e)}")
                continue

    # Fallback to full multi-provider router
    full_text, _ = await generate_reply(
        messages,
        is_owner=is_owner,
        user_memory=user_memory,
        preferred_lang=preferred_lang,
        custom_instructions=custom_instructions,
    )
    yield full_text
