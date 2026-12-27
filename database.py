import asyncio
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from motor.motor_asyncio import AsyncIOMotorClient
from config import Config

LOCAL_DB_PATH = Path("data/local_db.json")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def normalize_email(email: str) -> str:
    """Normalize email and strip Gmail dot/+ aliases to prevent multi-account abuse."""
    email = email.strip().lower()
    if "@" not in email:
        return email
    local, domain = email.split("@", 1)
    if domain in ("gmail.com", "googlemail.com"):
        domain = "gmail.com"
        local = local.split("+", 1)[0].replace(".", "")
    return f"{local}@{domain}"


class Database:
    def __init__(self):
        self.use_mongo = bool(Config.MONGO_URI)
        self.client: Optional[AsyncIOMotorClient] = None
        self.db = None
        self._lock = asyncio.Lock()
        self._local: dict[str, Any] = {
            "users": {},
            "memories": {},
            "reminders": [],
            "payments": {},
            "settings": {},
            "devices": {},
            "otps": {},
            "promo_groups": [],
        }

    async def connect(self) -> str:
        if self.use_mongo:
            self.client = AsyncIOMotorClient(Config.MONGO_URI)
            self.db = self.client[Config.MONGO_DB_NAME]
            await self.db.users.create_index("user_id", unique=True)
            await self.db.users.create_index("email_norm", sparse=True)
            await self.db.devices.create_index("fingerprint", sparse=True)
            await self.db.devices.create_index("ip", sparse=True)
            await self.db.otps.create_index("token", unique=True)
            return "MongoDB Atlas (Connected)"
        LOCAL_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        if LOCAL_DB_PATH.exists():
            try:
                self._local = json.loads(LOCAL_DB_PATH.read_text(encoding="utf-8"))
            except Exception:
                pass
        return "Local JSON Fallback (Set MONGO_URI for Heroku/Production)"

    def _save_local(self):
        if not self.use_mongo:
            LOCAL_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            LOCAL_DB_PATH.write_text(
                json.dumps(self._local, default=str, indent=2), encoding="utf-8"
            )

    # ---------------- Settings (Custom Pics & Dynamic Limit) ----------------
    async def get_setting(self, key: str, default: Any = None) -> Any:
        if self.use_mongo:
            doc = await self.db.settings.find_one({"_id": key})
            return doc["value"] if doc else default
        return self._local["settings"].get(key, default)

    async def set_setting(self, key: str, value: Any) -> None:
        if self.use_mongo:
            await self.db.settings.update_one(
                {"_id": key}, {"$set": {"value": value}}, upsert=True
            )
        else:
            async with self._lock:
                self._local["settings"][key] = value
                self._save_local()

    async def get_free_limit(self) -> int:
        val = await self.get_setting("free_weekly_credits", Config.FREE_WEEKLY_CREDITS)
        return int(val)

    # ---------------- Users ----------------
    async def get_user(self, user_id: int) -> Optional[dict]:
        if self.use_mongo:
            return await self.db.users.find_one({"user_id": user_id})
        return self._local["users"].get(str(user_id))

    async def ensure_user(
        self,
        user_id: int,
        username: str = "",
        full_name: str = "",
        referred_by: Optional[int] = None,
    ) -> tuple[dict, bool]:
        existing = await self.get_user(user_id)
        if existing:
            # Refresh basic metadata
            updates = {"username": username or "", "full_name": full_name or ""}
            await self.update_user(user_id, updates)
            existing.update(updates)
            return existing, False

        free_limit = await self.get_free_limit()
        now = utcnow()
        reset_at = now + timedelta(days=Config.RESET_DAYS)
        is_owner = user_id == Config.OWNER_ID
        user_doc = {
            "user_id": user_id,
            "username": username or "",
            "full_name": full_name or "",
            "plan": "owner" if is_owner else "free",
            "is_vip": is_owner,
            "is_banned": False,
            "verified": is_owner,
            "email": "",
            "email_norm": "",
            "trial_used": 0,
            "credits": free_limit,
            "credits_max": free_limit,
            "reset_at": reset_at.isoformat(),
            "action_mode": "auto",  # "auto" or "ask"
            "referred_by": referred_by if (referred_by and referred_by != user_id) else None,
            "referral_rewarded": False,
            "referrals_count": 0,
            "total_requests": 0,
            "created_at": now.isoformat(),
        }
        if self.use_mongo:
            await self.db.users.insert_one(user_doc)
        else:
            async with self._lock:
                self._local["users"][str(user_id)] = user_doc
                self._save_local()
        return user_doc, True

    async def update_user(self, user_id: int, updates: dict) -> None:
        if self.use_mongo:
            await self.db.users.update_one({"user_id": user_id}, {"$set": updates})
        else:
            async with self._lock:
                if str(user_id) in self._local["users"]:
                    self._local["users"][str(user_id)].update(updates)
                    self._save_local()

    async def inc_user(self, user_id: int, fields: dict) -> None:
        if self.use_mongo:
            await self.db.users.update_one({"user_id": user_id}, {"$inc": fields})
        else:
            async with self._lock:
                u = self._local["users"].get(str(user_id))
                if u:
                    for k, v in fields.items():
                        u[k] = u.get(k, 0) + v
                    self._save_local()

    async def check_and_reset_quota(self, user: dict) -> dict:
        """Reset 7-day free quota or expire paid plan back to free."""
        if user["user_id"] == Config.OWNER_ID or user.get("is_vip"):
            return user
        now = utcnow()
        reset_at = datetime.fromisoformat(user["reset_at"])
        if reset_at.tzinfo is None:
            reset_at = reset_at.replace(tzinfo=timezone.utc)
        if now >= reset_at:
            free_limit = await self.get_free_limit()
            new_reset = (now + timedelta(days=Config.RESET_DAYS)).isoformat()
            updates = {
                "plan": "free",
                "credits": free_limit,
                "credits_max": free_limit,
                "reset_at": new_reset,
            }
            await self.update_user(user["user_id"], updates)
            user.update(updates)
        return user

    async def is_email_taken(self, email_norm: str, exclude_user_id: int) -> bool:
        if self.use_mongo:
            doc = await self.db.users.find_one(
                {"email_norm": email_norm, "user_id": {"$ne": exclude_user_id}}
            )
            return doc is not None
        for uid, u in self._local["users"].items():
            if int(uid) != exclude_user_id and u.get("email_norm") == email_norm:
                return True
        return False

    # ---------------- Device Fingerprint & IP Anti-Abuse ----------------
    async def check_and_register_device(
        self, user_id: int, fingerprint: str, ip: str
    ) -> tuple[bool, str]:
        """Returns (allowed, reason)."""
        if user_id == Config.OWNER_ID:
            return True, "owner"

        if self.use_mongo:
            if fingerprint:
                existing_fp = await self.db.devices.find_one(
                    {"fingerprint": fingerprint, "user_id": {"$ne": user_id}}
                )
                if existing_fp:
                    return False, "Duplicate device detected. Free tier is limited to one account per device."
            if ip:
                ip_count = await self.db.devices.count_documents(
                    {"ip": ip, "user_id": {"$ne": user_id}}
                )
                if ip_count >= Config.MAX_ACCOUNTS_PER_IP:
                    return False, "Too many free accounts detected from this network/IP."
            await self.db.devices.update_one(
                {"user_id": user_id},
                {
                    "$set": {
                        "user_id": user_id,
                        "fingerprint": fingerprint,
                        "ip": ip,
                        "updated_at": utcnow().isoformat(),
                    }
                },
                upsert=True,
            )
            return True, "ok"

        async with self._lock:
            devices = self._local["devices"]
            if fingerprint:
                for uid, d in devices.items():
                    if int(uid) != user_id and d.get("fingerprint") == fingerprint:
                        return False, "Duplicate device detected. Free tier is limited to one account per device."
            if ip:
                ip_count = sum(
                    1 for uid, d in devices.items()
                    if int(uid) != user_id and d.get("ip") == ip
                )
                if ip_count >= Config.MAX_ACCOUNTS_PER_IP:
                    return False, "Too many free accounts detected from this network/IP."
            devices[str(user_id)] = {
                "user_id": user_id,
                "fingerprint": fingerprint,
                "ip": ip,
                "updated_at": utcnow().isoformat(),
            }
            self._save_local()
            return True, "ok"

    # ---------------- OTP & Verify Tokens ----------------
    async def create_otp_session(self, user_id: int, email: str, otp: str) -> str:
        token = secrets.token_urlsafe(20)
        doc = {
            "token": token,
            "user_id": user_id,
            "email": email,
            "email_norm": normalize_email(email),
            "otp": otp,
            "device_verified": False,
            "expires_at": (utcnow() + timedelta(minutes=15)).isoformat(),
        }
        if self.use_mongo:
            await self.db.otps.delete_many({"user_id": user_id})
            await self.db.otps.insert_one(doc)
        else:
            async with self._lock:
                self._local["otps"] = {
                    k: v for k, v in self._local["otps"].items()
                    if v.get("user_id") != user_id
                }
                self._local["otps"][token] = doc
                self._save_local()
        return token

    async def get_otp_by_user(self, user_id: int) -> Optional[dict]:
        if self.use_mongo:
            return await self.db.otps.find_one({"user_id": user_id})
        for doc in self._local["otps"].values():
            if doc.get("user_id") == user_id:
                return doc
        return None

    async def get_otp_by_token(self, token: str) -> Optional[dict]:
        if self.use_mongo:
            return await self.db.otps.find_one({"token": token})
        return self._local["otps"].get(token)

    async def mark_otp_device_verified(self, token: str) -> None:
        if self.use_mongo:
            await self.db.otps.update_one(
                {"token": token}, {"$set": {"device_verified": True}}
            )
        else:
            async with self._lock:
                if token in self._local["otps"]:
                    self._local["otps"][token]["device_verified"] = True
                    self._save_local()

    async def delete_otp(self, user_id: int) -> None:
        if self.use_mongo:
            await self.db.otps.delete_many({"user_id": user_id})
        else:
            async with self._lock:
                self._local["otps"] = {
                    k: v for k, v in self._local["otps"].items()
                    if v.get("user_id") != user_id
                }
                self._save_local()

    # ---------------- Conversation Memory ----------------
    async def get_history(self, user_id: int, limit: int = 12) -> list[dict]:
        if self.use_mongo:
            doc = await self.db.memories.find_one({"_id": user_id})
            msgs = doc.get("messages", []) if doc else []
            return msgs[-limit:]
        return self._local["memories"].get(str(user_id), [])[-limit:]

    async def append_history(self, user_id: int, role: str, content: str) -> None:
        entry = {"role": role, "content": content[:3000]}
        if self.use_mongo:
            await self.db.memories.update_one(
                {"_id": user_id},
                {"$push": {"messages": {"$each": [entry], "$slice": -20}}},
                upsert=True,
            )
        else:
            async with self._lock:
                hist = self._local["memories"].setdefault(str(user_id), [])
                hist.append(entry)
                self._local["memories"][str(user_id)] = hist[-20:]
                self._save_local()

    async def clear_history(self, user_id: int) -> None:
        if self.use_mongo:
            await self.db.memories.delete_one({"_id": user_id})
        else:
            async with self._lock:
                self._local["memories"].pop(str(user_id), None)
                self._save_local()

    # ---------------- Reminders ----------------
    async def add_reminder(self, user_id: int, chat_id: int, text: str, run_at_iso: str) -> str:
        rid = secrets.token_hex(6)
        doc = {
            "id": rid,
            "user_id": user_id,
            "chat_id": chat_id,
            "text": text,
            "run_at": run_at_iso,
            "done": False,
        }
        if self.use_mongo:
            await self.db.reminders.insert_one(doc)
        else:
            async with self._lock:
                self._local["reminders"].append(doc)
                self._save_local()
        return rid

    async def get_due_reminders(self) -> list[dict]:
        now_iso = utcnow().isoformat()
        if self.use_mongo:
            cursor = self.db.reminders.find({"done": False, "run_at": {"$lte": now_iso}})
            return await cursor.to_list(length=100)
        return [
            r for r in self._local["reminders"]
            if not r.get("done") and r["run_at"] <= now_iso
        ]

    async def mark_reminder_done(self, rid: str) -> None:
        if self.use_mongo:
            await self.db.reminders.update_one({"id": rid}, {"$set": {"done": True}})
        else:
            async with self._lock:
                for r in self._local["reminders"]:
                    if r["id"] == rid:
                        r["done"] = True
                self._save_local()

    # ---------------- Viral Group Promo Deduplication ----------------
    async def has_sent_group_promo(self, chat_id: int) -> bool:
        if self.use_mongo:
            doc = await self.db.promo_groups.find_one({"_id": chat_id})
            return doc is not None
        return chat_id in self._local.get("promo_groups", [])

    async def mark_group_promo_sent(self, chat_id: int) -> None:
        if self.use_mongo:
            await self.db.promo_groups.update_one(
                {"_id": chat_id}, {"$set": {"sent_at": utcnow().isoformat()}}, upsert=True
            )
        else:
            async with self._lock:
                groups = self._local.setdefault("promo_groups", [])
                if chat_id not in groups:
                    groups.append(chat_id)
                    self._save_local()

    # ---------------- Stats & Broadcast ----------------
    async def get_stats(self) -> dict:
        if self.use_mongo:
            total = await self.db.users.count_documents({})
            verified = await self.db.users.count_documents({"verified": True})
            paid = await self.db.users.count_documents(
                {"plan": {"$in": ["mini", "pro", "max"]}}
            )
            vips = await self.db.users.count_documents({"is_vip": True})
            banned = await self.db.users.count_documents({"is_banned": True})
            return {
                "total": total,
                "verified": verified,
                "paid": paid,
                "vips": vips,
                "banned": banned,
            }
        users = list(self._local["users"].values())
        return {
            "total": len(users),
            "verified": sum(1 for u in users if u.get("verified")),
            "paid": sum(1 for u in users if u.get("plan") in ("mini", "pro", "max")),
            "vips": sum(1 for u in users if u.get("is_vip")),
            "banned": sum(1 for u in users if u.get("is_banned")),
        }

    async def all_user_ids(self) -> list[int]:
        if self.use_mongo:
            cursor = self.db.users.find({"is_banned": {"$ne": True}}, {"user_id": 1})
            return [doc["user_id"] async for doc in cursor]
        return [
            int(uid) for uid, u in self._local["users"].items()
            if not u.get("is_banned")
        ]



    async def get_users_page(self, page: int = 1, per_page: int = 6) -> tuple[list[dict], int]:
        """Returns (users_slice, total_count) for paginated /owner directory."""
        page = max(1, page)
        skip = (page - 1) * per_page
        if self.use_mongo:
            total = await self.db.users.count_documents({})
            cursor = self.db.users.find({}).sort("created_at", -1).skip(skip).limit(per_page)
            return await cursor.to_list(length=per_page), total
        users = list(self._local["users"].values())
        users.sort(key=lambda u: u.get("created_at", ""), reverse=True)
        return users[skip : skip + per_page], len(users)

    async def get_recent_users(self, limit: int = 10) -> list[dict]:
        if self.use_mongo:
            cursor = self.db.users.find({}).sort("created_at", -1).limit(limit)
            return await cursor.to_list(length=limit)
        users = list(self._local["users"].values())
        users.sort(key=lambda u: u.get("created_at", ""), reverse=True)
        return users[:limit]

    async def claim_daily_bonus(self, user_id: int, bonus: int) -> tuple[bool, str]:
        """Returns (claimed, message_or_remaining)."""
        user = await self.get_user(user_id)
        if not user:
            return False, "User not found."
        now = utcnow()
        last_iso = user.get("last_daily_claim")
        if last_iso:
            last_dt = datetime.fromisoformat(last_iso)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            next_dt = last_dt + timedelta(hours=24)
            if now < next_dt:
                diff = next_dt - now
                hrs = int(diff.total_seconds() // 3600)
                mins = int((diff.total_seconds() % 3600) // 60)
                return False, f"{hrs}h {mins}m"
        await self.inc_user(user_id, {"credits": bonus})
        await self.update_user(user_id, {"last_daily_claim": now.isoformat()})
        return True, "ok"


    # ---------------- Hosted AI Sites & Custom Instructions (v4.0) ----------------
    async def save_site(self, user_id: int, title: str, prompt: str, html: str) -> str:
        import secrets
        slug = secrets.token_hex(4)
        doc = {
            "slug": slug,
            "user_id": user_id,
            "title": (title or "AZAI Site")[:80],
            "prompt": (prompt or "")[:300],
            "html": html,
            "views": 0,
            "created_at": utcnow().isoformat(),
        }
        if self.use_mongo:
            await self.db.sites.insert_one(doc)
        else:
            self._local.setdefault("sites", {})[slug] = doc
        return slug

    async def get_site(self, slug: str) -> Optional[dict]:
        if self.use_mongo:
            doc = await self.db.sites.find_one({"slug": slug})
            if doc:
                await self.db.sites.update_one({"slug": slug}, {"$inc": {"views": 1}})
                doc["views"] = doc.get("views", 0) + 1
            return doc
        doc = self._local.setdefault("sites", {}).get(slug)
        if doc:
            doc["views"] = doc.get("views", 0) + 1
        return doc

    async def list_user_sites(self, user_id: int, limit: int = 20) -> list[dict]:
        if self.use_mongo:
            cursor = self.db.sites.find({"user_id": user_id}, {"html": 0}).sort("created_at", -1).limit(limit)
            return await cursor.to_list(length=limit)
        items = [s for s in self._local.setdefault("sites", {}).values() if s.get("user_id") == user_id]
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items[:limit]

    async def delete_site(self, user_id: int, slug: str) -> bool:
        if self.use_mongo:
            res = await self.db.sites.delete_one({"slug": slug, "user_id": user_id})
            return res.deleted_count > 0
        sites = self._local.setdefault("sites", {})
        if slug in sites and sites[slug].get("user_id") == user_id:
            del sites[slug]
            return True
        return False

    async def set_custom_instructions(self, user_id: int, text: str) -> None:
        await self.update_user(user_id, {"custom_instructions": text.strip()[:2000]})


    # ---------------- Smart Sticker Library (Owner-Managed) ----------------
    async def add_sticker(self, file_id: str, emoji: str, tags: str) -> int:
        doc = {
            "file_id": file_id,
            "emoji": emoji or "",
            "tags": tags.strip()[:200],
            "created_at": utcnow().isoformat(),
        }
        if self.use_mongo:
            await self.db.stickers.insert_one(doc)
            return await self.db.stickers.count_documents({})
        arr = self._local.setdefault("stickers", [])
        arr.append(doc)
        return len(arr)

    async def list_stickers(self, limit: int = 50) -> list[dict]:
        if self.use_mongo:
            cursor = self.db.stickers.find({}).sort("created_at", 1).limit(limit)
            return await cursor.to_list(length=limit)
        return list(self._local.setdefault("stickers", []))[:limit]

    async def delete_sticker_by_index(self, idx_1based: int) -> bool:
        items = await self.list_stickers(limit=100)
        if idx_1based < 1 or idx_1based > len(items):
            return False
        target = items[idx_1based - 1]
        if self.use_mongo:
            res = await self.db.stickers.delete_one({"_id": target["_id"]})
            return res.deleted_count > 0
        arr = self._local.setdefault("stickers", [])
        if 0 <= idx_1based - 1 < len(arr):
            arr.pop(idx_1based - 1)
            return True
        return False


db = Database()
