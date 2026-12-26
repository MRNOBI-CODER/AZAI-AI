# AZAI v1.0 — Personal AI Agent Platform

AZAI is a production-ready, multi-provider Telegram AI Agent built with **Python (Aiogram 3 + FastAPI + Async MongoDB)** designed for **Heroku, VPS, Render, Koyeb, and Docker**.

## Key Features
- **4-Provider Auto-Fallback AI Router:** Gemini -> Groq -> OpenRouter (`:free`) -> NVIDIA NIM.
- **Natural Chat + Action Modes (`/mode`):** Works without commands (images, reminders, web search, YouTube, GitHub) with user-selectable **Auto Mode** or **Ask Mode**.
- **Anti-Abuse Verification:** 3 free trial messages -> Free Gmail SMTP 6-digit OTP + 1-Tap Device Fingerprint & IP check + Gmail alias normalization + disposable email blocking.
- **7-Day Rolling Free Credits & Plans:** Free (500/wk), Mini (₹49), Pro (₹99), Max (₹249), plus Unlimited Owner & VIP (`/addvip`).
- **Billing:** Dynamic UPI QR with **Owner-only DM approval** + optional **Telegram Stars**.
- **Viral Group Marketing:** Non-owner group adds trigger one sleek referral promo card, then ignore non-owners (Owner retains full GC control).
- **Hidden Owner Panel & Custom Media:** `/setstartpic`, `/setlimitpic`, `/setupgradepic`, `/setverifypic`, `/buildzip`, `/broadcast`, `/stats` — completely hidden from normal user menus.

## Quick Setup (.env)
1. Copy `.env.example` to `.env`.
2. Fill your free keys:
   - `BOT_TOKEN` from `@BotFather`
   - `OWNER_ID` from `@userinfobot`
   - `LOG_CHAT_ID` (your private Telegram logger group ID)
   - `MONGO_URI` from MongoDB Atlas (Free 512MB cluster)
   - `GEMINI_API_KEY` (`aistudio.google.com`) & `GROQ_API_KEY` (`console.groq.com`)
   - `SMTP_EMAIL` & `SMTP_APP_PASSWORD` (Google Account -> Security -> 2-Step Verification -> App Passwords — 100% Free)
   - `UPI_ID` (your UPI address for QR generation)
   - `BASE_URL` (your Heroku/Render/VPS public HTTPS URL for 1-Tap Device Fingerprint verification)

## Deploy Anywhere
- **Heroku:** Push repo to GitHub -> Connect in Heroku -> Set Config Vars -> Enable `web` dyno (`Procfile` runs both Telegram Bot + FastAPI Verification Server on 1 dyno!).
- **Docker / VPS:** `docker compose up -d --build`
- **Local PC / Ubuntu VPS:** `chmod +x start.sh && ./start.sh`
