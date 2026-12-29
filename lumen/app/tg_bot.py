"""Lightweight async Telegram Bot API client for Lumen v2.0.0 (direct polling, HTML, photos, callbacks)."""
from __future__ import annotations

import asyncio
import html
import re
from typing import Any

import aiohttp


MAX_TG_FILE_BYTES = 20 * 1024 * 1024  # Telegram Bot API download limit


class TelegramConflictError(RuntimeError):
    """Raised when another client is simultaneously calling getUpdates (HTTP 409)."""


def escape_html(text: str) -> str:
    return html.escape(str(text or ""), quote=False)


def split_telegram_text(text: str, max_len: int = 3800) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    cur = ""
    for line in text.split("\n"):
        while len(line) > max_len:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:max_len])
            line = line[max_len:]
        if not cur:
            cur = line
        elif len(cur) + 1 + len(line) <= max_len:
            cur = f"{cur}\n{line}"
        else:
            chunks.append(cur)
            cur = line
    if cur:
        chunks.append(cur)
    return chunks or [text[:max_len]]


def strip_html_tags(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


class TelegramBotClient:
    def __init__(self, token: str, session: aiohttp.ClientSession) -> None:
        self.token = token.strip()
        if not self.token:
            raise ValueError("Missing telegram_bot_token")
        self.session = session
        self.base_url = f"https://api.telegram.org/bot{self.token}"
        self.file_base_url = f"https://api.telegram.org/file/bot{self.token}"

    async def _api(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        timeout: int = 20,
        retries: int = 2,
    ) -> Any:
        url = f"{self.base_url}/{method}"
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                async with self.session.post(
                    url,
                    json=payload or {},
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    raw = await resp.text()
                    if resp.status == 409:
                        raise TelegramConflictError(f"Telegram 409 Conflict: {raw[:200]}")
                    try:
                        data = await resp.json(content_type=None)
                    except Exception:
                        data = {"ok": False, "description": raw[:200]}
                    if resp.status != 200 or not data.get("ok"):
                        desc = str(data.get("description") or raw[:200])
                        raise RuntimeError(f"Telegram {method} HTTP {resp.status}: {desc}")
                    return data.get("result")
            except TelegramConflictError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_exc = exc
                if attempt < retries:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"Telegram {method} network error: {exc}") from exc
        raise RuntimeError(f"Telegram {method} failed: {last_exc}")

    async def get_updates(
        self,
        offset: int = 0,
        timeout: int = 30,
        allowed_updates: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "offset": int(offset),
            "timeout": int(timeout),
            "allowed_updates": allowed_updates or ["message", "callback_query"],
        }
        res = await self._api("getUpdates", payload, timeout=timeout + 15, retries=0)
        return res if isinstance(res, list) else []

    async def send_message(
        self,
        chat_id: str | int,
        text: str,
        parse_mode: str | None = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        chunks = split_telegram_text(str(text or ""), max_len=3800)
        last_res: dict[str, Any] | None = None
        for idx, chunk in enumerate(chunks):
            markup = reply_markup if idx == len(chunks) - 1 else None
            payload: dict[str, Any] = {
                "chat_id": int(chat_id) if str(chat_id).lstrip("-").isdigit() else str(chat_id),
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if parse_mode:
                payload["parse_mode"] = parse_mode
            if markup is not None:
                payload["reply_markup"] = markup
            try:
                last_res = await self._api("sendMessage", payload, timeout=20, retries=2)
            except RuntimeError as exc:
                # Fallback to plain text if Telegram rejects malformed HTML entities
                if parse_mode and "parse entities" in str(exc).lower():
                    payload.pop("parse_mode", None)
                    payload["text"] = strip_html_tags(chunk)
                    last_res = await self._api("sendMessage", payload, timeout=20, retries=2)
                else:
                    raise
        return last_res

    async def send_photo(
        self,
        chat_id: str | int,
        photo_bytes: bytes,
        caption: str = "",
        filename: str = "image.png",
        parse_mode: str | None = "HTML",
    ) -> dict[str, Any]:
        cid = str(chat_id)
        safe_caption = str(caption or "")[:1024]
        last_exc: Exception | None = None
        for attempt in range(3):
            form = aiohttp.FormData()
            form.add_field("chat_id", cid)
            if safe_caption:
                form.add_field("caption", safe_caption)
                if parse_mode:
                    form.add_field("parse_mode", parse_mode)
            form.add_field("photo", photo_bytes, filename=filename, content_type="application/octet-stream")
            try:
                async with self.session.post(
                    f"{self.base_url}/sendPhoto",
                    data=form,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp:
                    raw = await resp.text()
                    try:
                        data = await resp.json(content_type=None)
                    except Exception:
                        data = {"ok": False, "description": raw[:200]}
                    if resp.status == 200 and data.get("ok"):
                        return data.get("result") or {}
                    desc = str(data.get("description") or raw[:200])
                    if parse_mode and "parse entities" in desc.lower():
                        parse_mode = None
                        safe_caption = strip_html_tags(safe_caption)[:1024]
                        continue
                    raise RuntimeError(f"Telegram sendPhoto HTTP {resp.status}: {desc}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"Telegram sendPhoto network error: {exc}") from exc
        raise RuntimeError(f"Telegram sendPhoto failed: {last_exc}")

    async def send_audio(
        self,
        chat_id: str | int,
        audio_bytes: bytes,
        filename: str = "book.mp3",
        title: str = "",
        performer: str = "Lumen",
        duration: int | None = None,
        caption: str = "",
        parse_mode: str | None = "HTML",
        reply_markup: dict[str, Any] | None = None,
        content_type: str = "audio/mpeg",
    ) -> dict[str, Any]:
        import json as _json

        cid = str(chat_id)
        safe_caption = str(caption or "")[:1024]
        last_exc: Exception | None = None
        for attempt in range(3):
            form = aiohttp.FormData()
            form.add_field("chat_id", cid)
            if title:
                form.add_field("title", str(title)[:120])
            if performer:
                form.add_field("performer", str(performer)[:120])
            if duration and int(duration) > 0:
                form.add_field("duration", str(int(duration)))
            if safe_caption:
                form.add_field("caption", safe_caption)
                if parse_mode:
                    form.add_field("parse_mode", parse_mode)
            if reply_markup is not None:
                form.add_field("reply_markup", _json.dumps(reply_markup, ensure_ascii=False))
            form.add_field("audio", audio_bytes, filename=filename, content_type=content_type)
            try:
                async with self.session.post(
                    f"{self.base_url}/sendAudio",
                    data=form,
                    timeout=aiohttp.ClientTimeout(total=120),
                ) as resp:
                    raw = await resp.text()
                    try:
                        data = await resp.json(content_type=None)
                    except Exception:
                        data = {"ok": False, "description": raw[:200]}
                    if resp.status == 200 and data.get("ok"):
                        return data.get("result") or {}
                    desc = str(data.get("description") or raw[:200])
                    if parse_mode and "parse entities" in desc.lower():
                        parse_mode = None
                        safe_caption = strip_html_tags(safe_caption)[:1024]
                        continue
                    raise RuntimeError(f"Telegram sendAudio HTTP {resp.status}: {desc}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(2.0 * (attempt + 1))
                    continue
                raise RuntimeError(f"Telegram sendAudio network error: {exc}") from exc
        raise RuntimeError(f"Telegram sendAudio failed: {last_exc}")

    async def answer_callback_query(self, callback_query_id: str, text: str = "", show_alert: bool = False) -> None:
        payload: dict[str, Any] = {"callback_query_id": str(callback_query_id)}
        if text:
            payload["text"] = str(text)[:190]
        if show_alert:
            payload["show_alert"] = True
        await self._api("answerCallbackQuery", payload, timeout=10, retries=1)

    async def send_chat_action(self, chat_id: str | int, action: str = "typing") -> None:
        payload: dict[str, Any] = {
            "chat_id": int(chat_id) if str(chat_id).lstrip("-").isdigit() else str(chat_id),
            "action": str(action or "typing"),
        }
        try:
            await self._api("sendChatAction", payload, timeout=5, retries=0)
        except Exception:
            pass

    async def pin_chat_message(
        self,
        chat_id: str | int,
        message_id: int,
        disable_notification: bool = True,
    ) -> bool:
        payload: dict[str, Any] = {
            "chat_id": int(chat_id) if str(chat_id).lstrip("-").isdigit() else str(chat_id),
            "message_id": int(message_id),
            "disable_notification": bool(disable_notification),
        }
        try:
            await self._api("pinChatMessage", payload, timeout=10, retries=1)
            return True
        except Exception as exc:
            print(f"LUMEN_BOT pin_err chat={chat_id} msg={message_id} err={exc}", flush=True)
            return False

    async def unpin_chat_message(
        self,
        chat_id: str | int,
        message_id: int | None = None,
    ) -> bool:
        payload: dict[str, Any] = {
            "chat_id": int(chat_id) if str(chat_id).lstrip("-").isdigit() else str(chat_id),
        }
        if message_id is not None:
            payload["message_id"] = int(message_id)
        try:
            await self._api("unpinChatMessage", payload, timeout=10, retries=1)
            return True
        except Exception as exc:
            print(f"LUMEN_BOT unpin_err chat={chat_id} msg={message_id} err={exc}", flush=True)
            return False

    async def edit_message_text(
        self,
        chat_id: str | int,
        message_id: int,
        text: str,
        parse_mode: str | None = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": int(chat_id) if str(chat_id).lstrip("-").isdigit() else str(chat_id),
            "message_id": int(message_id),
            "text": str(text)[:4000],
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            await self._api("editMessageText", payload, timeout=15, retries=1)
        except RuntimeError as exc:
            if "message is not modified" in str(exc).lower():
                return
            if parse_mode and "parse entities" in str(exc).lower():
                payload.pop("parse_mode", None)
                payload["text"] = strip_html_tags(payload["text"])
                await self._api("editMessageText", payload, timeout=15, retries=1)
            else:
                raise

    async def edit_message_reply_markup(
        self,
        chat_id: str | int,
        message_id: int,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": int(chat_id) if str(chat_id).lstrip("-").isdigit() else str(chat_id),
            "message_id": int(message_id),
            "reply_markup": reply_markup if reply_markup is not None else {"inline_keyboard": []},
        }
        try:
            await self._api("editMessageReplyMarkup", payload, timeout=15, retries=1)
        except RuntimeError as exc:
            if "message is not modified" in str(exc).lower():
                return
            raise

    async def download_file(self, file_id: str) -> bytes:
        info = await self._api("getFile", {"file_id": str(file_id)}, timeout=15, retries=1)
        file_size = int((info or {}).get("file_size") or 0)
        if file_size > MAX_TG_FILE_BYTES:
            raise ValueError("Файл перевищує ліміт Telegram Bot API (20 МБ).")
        file_path = str((info or {}).get("file_path") or "").strip()
        if not file_path:
            raise RuntimeError("Telegram getFile returned empty file_path")
        url = f"{self.file_base_url}/{file_path}"
        async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Telegram file download HTTP {resp.status}")
            data = await resp.read()
            if len(data) > MAX_TG_FILE_BYTES:
                raise ValueError("Файл перевищує ліміт Telegram Bot API (20 МБ).")
            return data
