"""Strictly READ-ONLY Telethon client for reading Telegram channels, groups, and private dialogs on demand."""
from __future__ import annotations

import asyncio
import os
import shutil
from datetime import datetime
from typing import Any

from telethon import TelegramClient
from telethon.tl.types import Channel, Chat, User


class TelegramReader:
    """Read-only wrapper over Telethon. Contains NO send/edit/delete methods."""

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        seed_session_path: str,
        runtime_session_path: str = "/data/telegram.session",
    ) -> None:
        self.api_id = api_id
        self.api_hash = api_hash
        self.seed_session_path = seed_session_path
        self.runtime_session_path = runtime_session_path
        self._client: TelegramClient | None = None
        self._lock = asyncio.Lock()
        self.enabled = False

    async def start(self) -> bool:
        if not self.api_id or not self.api_hash:
            return False
        if not os.path.isfile(self.runtime_session_path):
            if not os.path.isfile(self.seed_session_path):
                print("LUMEN_TG disabled: session file not found", flush=True)
                return False
            os.makedirs(os.path.dirname(self.runtime_session_path), exist_ok=True)
            shutil.copy2(self.seed_session_path, self.runtime_session_path)
            os.chmod(self.runtime_session_path, 0o600)

        session_base = self.runtime_session_path[:-8] if self.runtime_session_path.endswith(".session") else self.runtime_session_path
        self._client = TelegramClient(session_base, self.api_id, self.api_hash)
        await self._client.connect()
        if not await self._client.is_user_authorized():
            print("LUMEN_TG disabled: session is not authorized", flush=True)
            await self._client.disconnect()
            self._client = None
            return False
        self.enabled = True
        me = await self._client.get_me()
        uname = getattr(me, "username", None) or getattr(me, "first_name", "user")
        print(f"LUMEN_TG read-only client connected as @{uname}", flush=True)
        return True

    async def stop(self) -> None:
        if self._client:
            try:
                await self._client.disconnect()
            except Exception:
                pass
            self._client = None
        self.enabled = False

    async def _ensure_connected(self) -> TelegramClient:
        if not self._client or not self.enabled:
            raise RuntimeError("Telegram reader is not configured or not authorized")
        if not self._client.is_connected():
            await self._client.connect()
        return self._client

    @staticmethod
    def _dialog_kind(entity: Any) -> str:
        if isinstance(entity, User):
            return "bot" if getattr(entity, "bot", False) else "user"
        if isinstance(entity, Channel):
            return "channel" if getattr(entity, "broadcast", False) else "supergroup"
        if isinstance(entity, Chat):
            return "group"
        return "other"

    @staticmethod
    def _format_dt(dt: datetime | None) -> str:
        if not dt:
            return ""
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")

    async def list_dialogs(self, query: str = "", only_channels: bool = False, limit: int = 30) -> dict[str, Any]:
        async with self._lock:
            client = await self._ensure_connected()
            q = query.strip().lower()
            cap = max(1, min(int(limit or 30), 60))
            out: list[dict[str, Any]] = []
            async for d in client.iter_dialogs(limit=150):
                kind = self._dialog_kind(d.entity)
                if only_channels and kind != "channel":
                    continue
                title = (d.name or "").strip()
                username = getattr(d.entity, "username", None) or ""
                if q and q not in f"{title} {username}".lower():
                    continue
                out.append({
                    "id": d.id,
                    "title": title,
                    "username": f"@{username}" if username else "",
                    "type": kind,
                    "unread": d.unread_count,
                })
                if len(out) >= cap:
                    break
            return {"count": len(out), "dialogs": out}

    async def _resolve_dialog(self, client: TelegramClient, chat_ref: str) -> Any:
        ref = chat_ref.strip()
        if not ref:
            raise ValueError("chat parameter is required")
        # Try direct numeric ID or @username first
        if ref.lstrip("-").isdigit():
            return await client.get_entity(int(ref))
        if ref.startswith("@"):
            return await client.get_entity(ref)
        # Fallback: fuzzy substring match across user's dialogs
        ref_l = ref.lower()
        exact = None
        partial = None
        async for d in client.iter_dialogs(limit=150):
            title = (d.name or "").strip().lower()
            uname = (getattr(d.entity, "username", None) or "").lower()
            if title == ref_l or uname == ref_l:
                exact = d.entity
                break
            if partial is None and (ref_l in title or (uname and ref_l in uname)):
                partial = d.entity
        if exact is not None:
            return exact
        if partial is not None:
            return partial
        raise ValueError(f"Chat or channel not found: {chat_ref}")

    async def read_messages(self, chat: str, limit: int = 20, search: str = "") -> dict[str, Any]:
        async with self._lock:
            client = await self._ensure_connected()
            entity = await self._resolve_dialog(client, chat)
            cap = max(1, min(int(limit or 20), 40))
            kwargs: dict[str, Any] = {"limit": cap}
            if search.strip():
                kwargs["search"] = search.strip()

            messages: list[dict[str, Any]] = []
            async for m in client.iter_messages(entity, **kwargs):
                text = (m.message or "").strip()
                if not text and m.media:
                    text = "[медіа/вкладення]"
                if not text:
                    continue
                if m.out:
                    sender = "Я"
                else:
                    s_ent = await m.get_sender()
                    if isinstance(s_ent, User):
                        sender = " ".join(x for x in (s_ent.first_name, s_ent.last_name) if x).strip() or (s_ent.username or "Співрозмовник")
                    else:
                        sender = getattr(s_ent, "title", None) or getattr(entity, "title", None) or "Канал"
                messages.append({
                    "id": m.id,
                    "date": self._format_dt(m.date),
                    "sender": sender,
                    "text": text[:1200],
                })
            messages.reverse()
            title = getattr(entity, "title", None) or " ".join(
                x for x in (getattr(entity, "first_name", None), getattr(entity, "last_name", None)) if x
            ).strip()
            return {"chat": title or chat, "count": len(messages), "messages": messages}

    async def search_channels(self, query: str, limit: int = 15) -> dict[str, Any]:
        async with self._lock:
            client = await self._ensure_connected()
            q = query.strip()
            if not q:
                raise ValueError("query is required")
            cap = max(1, min(int(limit or 15), 30))
            hits: list[dict[str, Any]] = []
            async for m in client.iter_messages(None, search=q, limit=cap):
                text = (m.message or "").strip()
                if not text:
                    continue
                chat_ent = await m.get_chat()
                chat_title = getattr(chat_ent, "title", None) or " ".join(
                    x for x in (getattr(chat_ent, "first_name", None), getattr(chat_ent, "last_name", None)) if x
                ).strip() or str(m.chat_id)
                hits.append({
                    "chat": chat_title,
                    "date": self._format_dt(m.date),
                    "text": text[:600],
                })
            return {"query": q, "count": len(hits), "matches": hits}
