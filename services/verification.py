import asyncio
import random
import re
import smtplib
from email.message import EmailMessage
from config import Config
from database import normalize_email


def is_valid_email(email: str) -> tuple[bool, str]:
    email = email.strip().lower()
    if not re.match(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$", email):
        return False, "Please enter a valid email address (e.g., name@gmail.com)."
    domain = email.split("@", 1)[1]
    if domain in Config.BLOCKED_EMAIL_DOMAINS:
        return False, "Disposable or temporary email addresses are not allowed. Please use a real Gmail/Outlook address."
    return True, normalize_email(email)


def generate_otp() -> str:
    return f"{random.randint(100000, 999999)}"


def _send_smtp_sync(to_email: str, otp: str) -> None:
    if not Config.SMTP_EMAIL or not Config.SMTP_APP_PASSWORD:
        raise RuntimeError(
            "SMTP_EMAIL and SMTP_APP_PASSWORD are not configured in .env."
        )
    msg = EmailMessage()
    msg["Subject"] = f"{Config.APP_NAME} Verification Code: {otp}"
    msg["From"] = f"{Config.APP_NAME} Security <{Config.SMTP_EMAIL}>"
    msg["To"] = to_email
    msg.set_content(
        f"Hello,\n\n"
        f"Your {Config.APP_NAME} verification code is: {otp}\n\n"
        f"This code expires in 15 minutes. Never share this code with anyone.\n\n"
        f"— {Config.APP_NAME} Team"
    )
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as server:
        server.starttls()
        server.login(Config.SMTP_EMAIL, Config.SMTP_APP_PASSWORD)
        server.send_message(msg)


async def send_otp_email(to_email: str, otp: str) -> None:
    await asyncio.to_thread(_send_smtp_sync, to_email, otp)
