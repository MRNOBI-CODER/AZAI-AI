import os
from dotenv import load_dotenv

load_dotenv()


def _bool(val: str, default: bool = False) -> bool:
    if val is None:
        return default
    return str(val).strip().lower() in {"1", "true", "yes", "on"}


class Config:
    APP_NAME = "AZAI"
    APP_VERSION = "5.5.0"

    # Community & Brand Links
    UPDATES_URL = os.getenv("UPDATES_URL", "https://t.me/EGOxNETWORKs").strip()
    SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/+AgPZ1wy5MbkzMWZl").strip()
    DEVELOPER_URL = os.getenv("DEVELOPER_URL", "https://t.me/EGOxCORE").strip()

    # Telegram
    BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
    OWNER_ID = int(os.getenv("OWNER_ID", "0") or 0)
    LOG_CHAT_ID = int(os.getenv("LOG_CHAT_ID", "0") or 0)

    # Web / Server
    BASE_URL = (os.getenv("BASE_URL") or os.getenv("PUBLIC_URL") or "").strip().rstrip("/")
    PORT = int(os.getenv("PORT", "8000") or 8000)

    # Default Timezone Offset in minutes (IST = +330 min = UTC+5:30)
    TZ_OFFSET_MINUTES = int(os.getenv("TZ_OFFSET_MINUTES", "330") or 330)

    # MongoDB
    MONGO_URI = os.getenv("MONGO_URI", "").strip()
    MONGO_DB_NAME = os.getenv("MONGO_DB_NAME", "azai_bot").strip()

    # AI Providers (Verified Active Late-2026 Models — auto-upgrades retired .env values)
    GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
    _raw_gemini = os.getenv("GEMINI_MODEL", "").strip()
    GEMINI_MODEL = (
        "gemini-3.8-flash"
        if _raw_gemini in {"", "gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash", "gemini-1.5-flash", "gemini-pro"}
        else _raw_gemini
    )

    OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
    OPENAI_MODEL = os.getenv("OPENAI_MODEL", "").strip() or "gpt-4o-mini"

    GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
    _raw_groq = os.getenv("GROQ_MODEL", "").strip()
    GROQ_MODEL = (
        "openai/gpt-oss-120b"
        if _raw_groq in {"", "llama-3.3-70b-versatile", "llama-3.1-8b-instant", "llama3-70b-8192", "llama3-8b-8192", "mixtral-8x7b-32768", "gemma2-9b-it"}
        else _raw_groq
    )

    OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
    _raw_or = os.getenv("OPENROUTER_MODEL", "").strip()
    OPENROUTER_MODEL = (
        "openrouter/free"
        if _raw_or in {"", "meta-llama/llama-3.3-70b-instruct:free"}
        else _raw_or
    )

    NVIDIA_API_KEY = os.getenv("NVIDIA_API_KEY", "").strip()
    NVIDIA_MODEL = (
        os.getenv("NVIDIA_MODEL", "").strip()
        or "nvidia/llama-3.3-nemotron-super-49b-v1"
    )

    HF_API_KEY = os.getenv("HF_API_KEY", "").strip()
    DEAPI_API_KEY = os.getenv("DEAPI_API_KEY", "").strip()
    FAL_API_KEY = os.getenv("FAL_API_KEY", "").strip()
    REPLICATE_API_TOKEN = os.getenv("REPLICATE_API_TOKEN", "").strip()
    CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
    CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()

    # Verification & Anti-Abuse
    SMTP_EMAIL = os.getenv("SMTP_EMAIL", "").strip()
    SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD", "").replace(" ", "").strip()
    REQUIRE_FINGERPRINT = _bool(os.getenv("REQUIRE_FINGERPRINT", "true"), True)
    MAX_ACCOUNTS_PER_IP = int(os.getenv("MAX_ACCOUNTS_PER_IP", "2") or 2)
    TRIAL_MESSAGES = int(os.getenv("TRIAL_MESSAGES", "3") or 3)

    # Credits & Plans
    FREE_WEEKLY_CREDITS = int(os.getenv("FREE_WEEKLY_CREDITS", "500") or 500)
    RESET_DAYS = int(os.getenv("RESET_DAYS", "7") or 7)
    REFERRAL_BONUS_REFERRER = int(os.getenv("REFERRAL_BONUS_REFERRER", "100") or 100)
    REFERRAL_BONUS_FRIEND = int(os.getenv("REFERRAL_BONUS_FRIEND", "50") or 50)
    DAILY_BONUS_CREDITS = int(os.getenv("DAILY_BONUS_CREDITS", "25") or 25)
    COOLDOWN_SECONDS = 3

    CREDIT_COSTS = {
        "chat": 0,
        "voice": 15,
        "search": 10,
        "vision": 25,
        "doc": 25,
        "yt": 20,
        "zip": 40,
        "repo": 50,
        "img": 100,
        "video": 150,
        "remind": 5,
        "media": 10,
        "site": 60,
        "xray": 20,
        "ppt": 50,
        "pdf": 30,
        "tts": 15,
        "edit": 100,
        "chain": 50,
        "reels": 10,
    }

    PLANS = {
        "free": {
            "name": "Free Plan",
            "price_inr": 0,
            "stars": 0,
            "credits": FREE_WEEKLY_CREDITS,
            "days": RESET_DAYS,
            "ref_upgrade_bonus": 0,
        },
        "mini": {
            "name": "Mini Plan",
            "price_inr": 49,
            "stars": 60,
            "credits": 2000,
            "days": 30,
            "ref_upgrade_bonus": 400,
        },
        "pro": {
            "name": "Pro Plan",
            "price_inr": 99,
            "stars": 120,
            "credits": 5000,
            "days": 30,
            "ref_upgrade_bonus": 1000,
        },
        "max": {
            "name": "Max Plan",
            "price_inr": 249,
            "stars": 300,
            "credits": 15000,
            "days": 30,
            "ref_upgrade_bonus": 3000,
        },
    }

    # Payments
    UPI_ID = os.getenv("UPI_ID", "").strip()
    UPI_NAME = os.getenv("UPI_NAME", "AZAI").strip()
    ENABLE_STARS = _bool(os.getenv("ENABLE_STARS", "true"), True)

    # Disposable Email Domains (Blocked)
    BLOCKED_EMAIL_DOMAINS = {
        "tempmail.com", "temp-mail.org", "10minutemail.com", "guerrillamail.com",
        "mailinator.com", "yopmail.com", "throwaway.email", "getnada.com",
        "sharklasers.com", "trashmail.com", "dispostable.com", "fakeinbox.com",
        "maildrop.cc", "mohmal.com", "emailondeck.com", "mintemail.com",
    }

    @classmethod
    def active_providers(cls) -> list[str]:
        providers = []
        if cls.GROQ_API_KEY:
            providers.append("Groq")
        if cls.OPENAI_API_KEY:
            providers.append("OpenAI")
        if cls.OPENROUTER_API_KEY:
            providers.append("OpenRouter")
        if cls.GEMINI_API_KEY:
            providers.append("Gemini")
        if cls.NVIDIA_API_KEY:
            providers.append("NVIDIA NIM")
        return providers
