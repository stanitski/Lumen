"""HTTP server & direct Telegram Bot polling runtime for Lumen v2.0.0."""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
import shutil
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web

from .book_reader import (
    CHARS_PER_MINUTE,
    DEFAULT_SESSION_MINUTES,
    concat_mp3_chunks,
    detect_book_format,
    find_chapter_for_offset,
    get_recent_context,
    fade_pcm_edges,
    join_pcm_chunks,
    parse_book,
    pcm_to_mp3,
    pcm_to_wav,
    search_book_passages,
    slice_by_chapter,
    slice_for_minutes,
    split_tts_chunks,
)
from .events import (
    build_event_prompt,
    is_silent_reply,
    normalize_event_name,
    resolve_event_priority,
    resolve_instant_phrase,
)
from .gemini import GeminiBrain, TOKEN_CATEGORY, format_local_ts, parse_local_datetime
from .ha_client import HaClient
from .i18n import cap_label, load_guide_text, normalize_lang, t
from .silpo_mcp import SilpoMcpClient
from .speech import SpeechCoordinator, SpeechRequest, phrase_cache_filename
from .storage import HOUSEHOLD_CHAT_ID, HOUSEHOLD_SCOPE, LumenStorage, short_term_scope
from .tg_bot import TelegramBotClient, TelegramConflictError, escape_html
from .tg_reader import TelegramReader
from .users import (
    ADMIN_CARD_CAPABILITIES,
    ALL_CAPABILITIES,
    CAP_LABELS,
    UserProfile,
    UserRegistry,
    template_capabilities,
)
from .voice_id import DEFAULT_MODEL_NAME as VOICE_ID_MODEL_NAME, VoiceIdEngine, average_embeddings


VERSION = "3.6.0"
CONFIG_DIR = os.environ.get("LUMEN_CONFIG_DIR", "/config")
DATA_DIR = os.environ.get("LUMEN_DATA_DIR", "/data")
BOOKS_DIR = os.path.join(DATA_DIR, "books")
TTS_MEDIA_DIR = os.environ.get("LUMEN_TTS_MEDIA_DIR", "/media/lumen_tts")
DEFAULT_SPEAKER = ""
TTS_ENGINE_ID = ""
MAX_AUTH_CARDS_PER_HOUR = 5
PENDING_REMINDER_COOLDOWN_SEC = 6 * 3600
CHECKIN_RETRY_SEC = 2 * 3600  # Gentle follow-up after 2h, admin alert after +2h


def next_daily_fire_ts(fire_at: int, tz_name: str, now_ts: int | None = None) -> int:
    """Compute the next occurrence of the same local HH:MM in tz_name (DST-safe)."""
    tz = ZoneInfo(tz_name or "Europe/Kyiv")
    base = datetime.fromtimestamp(int(fire_at), tz=tz)
    now_dt = datetime.fromtimestamp(int(time.time()) if now_ts is None else int(now_ts), tz=tz)
    candidate = base + timedelta(days=1)
    while candidate <= now_dt:
        candidate = datetime.combine(candidate.date() + timedelta(days=1), base.timetz())
    # Re-localize naive wall clock to keep exact HH:MM across DST transitions
    return int(datetime(candidate.year, candidate.month, candidate.day, base.hour, base.minute, tzinfo=tz).timestamp())


def next_fire_ts(
    fire_at: int,
    repeat_rule: str,
    tz_name: str,
    now_ts: int | None = None,
    expires_at: int | None = None,
) -> int | None:
    """Compute the next fire_at timestamp for a recurring reminder/task, or None if one-time or expired."""
    rule = str(repeat_rule or "").strip().lower()
    if not rule or rule in ("once", "none", "single"):
        return None
    ref_now = int(time.time()) if now_ts is None else int(now_ts)
    if rule == "daily":
        nxt = next_daily_fire_ts(fire_at, tz_name, now_ts=ref_now)
    elif rule == "weekdays":
        tz = ZoneInfo(tz_name or "Europe/Kyiv")
        base = datetime.fromtimestamp(int(fire_at), tz=tz)
        now_dt = datetime.fromtimestamp(ref_now, tz=tz)
        d = base.date() + timedelta(days=1)
        while d.weekday() >= 5 or datetime(d.year, d.month, d.day, base.hour, base.minute, tzinfo=tz) <= now_dt:
            d += timedelta(days=1)
        nxt = int(datetime(d.year, d.month, d.day, base.hour, base.minute, tzinfo=tz).timestamp())
    elif rule == "weekly":
        tz = ZoneInfo(tz_name or "Europe/Kyiv")
        base = datetime.fromtimestamp(int(fire_at), tz=tz)
        now_dt = datetime.fromtimestamp(ref_now, tz=tz)
        d = base.date() + timedelta(days=7)
        while datetime(d.year, d.month, d.day, base.hour, base.minute, tzinfo=tz) <= now_dt:
            d += timedelta(days=7)
        nxt = int(datetime(d.year, d.month, d.day, base.hour, base.minute, tzinfo=tz).timestamp())
    else:
        m = re.fullmatch(r"every_(\d+)([mh])", rule)
        if not m:
            return None
        num = int(m.group(1))
        step = num * (60 if m.group(2) == "m" else 3600)
        # Allow 1-minute polling when explicitly bounded by expires_at; otherwise enforce 5-minute safety floor
        min_step = 60 if expires_at is not None else 300
        step = max(step, min_step)
        nxt = int(fire_at) + step
        while nxt <= ref_now:
            nxt += step
    if expires_at is not None and nxt > int(expires_at):
        return None
    return nxt


def load_json_file(path: str, default: dict[str, Any]) -> dict[str, Any]:
    if not os.path.isfile(path):
        return dict(default)
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else dict(default)


def _seed_runtime_file(seed_path: str, runtime_path: str) -> None:
    if os.path.isfile(runtime_path):
        return
    if not os.path.isfile(seed_path):
        return
    parent = os.path.dirname(runtime_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    shutil.copy2(seed_path, runtime_path)
    os.chmod(runtime_path, 0o600)
    print(f"LUMEN_SEED copied {seed_path} -> {runtime_path}", flush=True)


def markdown_to_telegram_html(text: str) -> str:
    s = html.escape(text, quote=False)
    s = re.sub(r"\$\$(.+?)\$\$", lambda m: m.group(1).strip(), s, flags=re.DOTALL)
    s = re.sub(r"\\text\{([^}]*)\}", r"\1", s)
    s = (
        s.replace("\\times", "×")
        .replace("\\approx", "≈")
        .replace("\\div", "÷")
        .replace("\\cdot", "·")
        .replace("\\pm", "±")
        .replace("\\ ", " ")
    )
    s = re.sub(r"(?m)^\s*-{3,}\s*$", "———", s)
    s = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", s)
    s = re.sub(r"(?m)^[ \t]*[*-]\s+", "• ", s)
    s = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s, flags=re.DOTALL)
    s = re.sub(r"(?<!\*)\*([^\s*][^*\n]*?[^\s*]|[^\s*])\*(?!\*)", r"<i>\1</i>", s)
    return s


def strip_markdown_for_tts(text: str) -> str:
    s = re.sub(r"(?m)^#{1,6}\s+", "", text)
    s = re.sub(r"(?m)^[ \t]*[*-]\s+", "", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s, flags=re.DOTALL)
    s = re.sub(r"(?<!\*)\*([^\s*][^*\n]*?)\*(?!\*)", r"\1", s)
    s = re.sub(r"`([^`\n]+)`", r"\1", s)
    return s


class LumenServer:
    def __init__(self) -> None:
        self.sup_token = os.environ.get("SUPERVISOR_TOKEN", "").strip()
        if not self.sup_token:
            raise RuntimeError("Missing SUPERVISOR_TOKEN")

        secrets = load_json_file(os.path.join(CONFIG_DIR, "secrets.json"), {})
        cfg = load_json_file(os.path.join(CONFIG_DIR, "config.json"), {})

        self.gemini_api_key = str(secrets.get("gemini_api_key") or "").strip()
        self.webhook_id = str(secrets.get("lumen_callback_webhook_id") or "").strip()
        self.default_chat_id = str(secrets.get("default_telegram_chat_id") or "").strip()
        self.telegram_bot_token = str(secrets.get("telegram_bot_token") or "").strip()
        self.tg_api_id = int(secrets.get("telegram_api_id") or 0)
        self.tg_api_hash = str(secrets.get("telegram_api_hash") or "").strip()
        if not self.gemini_api_key:
            raise RuntimeError("Missing gemini_api_key in /config/secrets.json")
        if not self.webhook_id:
            raise RuntimeError("Missing lumen_callback_webhook_id in /config/secrets.json")

        self.language = normalize_lang(cfg.get("language") or "en")
        self.chat_model = str(cfg.get("chat_model") or "gemini-2.5-flash")
        self.news_model = str(cfg.get("news_model") or "gemini-2.5-flash-lite")
        self.image_model = str(cfg.get("image_model") or "gemini-2.5-flash-image")
        self.max_daily_calls = int(cfg.get("max_daily_calls") or 1500)
        self.proactive_enabled = bool(cfg.get("proactive_enabled", False))
        self.owner_display_name = str(cfg.get("owner_display_name") or "Owner")
        self.health_owner_label = str(cfg.get("health_owner_label") or self.owner_display_name)
        self.household_allow_telethon = bool(cfg.get("household_allow_telethon", True))
        self.pantry_todo_entity = str(cfg.get("pantry_todo_entity") or "").strip()

        # Seed -> runtime copy on first boot
        _seed_runtime_file(os.path.join(CONFIG_DIR, "lumen.sqlite"), os.path.join(DATA_DIR, "lumen.sqlite"))
        _seed_runtime_file(os.path.join(CONFIG_DIR, "silpo_tokens.json"), os.path.join(DATA_DIR, "silpo_tokens.json"))

        self.storage = LumenStorage(
            os.path.join(DATA_DIR, "lumen.sqlite"),
            owner_chat_id=self.default_chat_id,
        )
        self.users = UserRegistry(self.storage)
        self.users.ensure_system_users(
            owner_chat_id=self.default_chat_id,
            owner_display_name=self.owner_display_name,
            owner_timezone=str(cfg.get("owner_timezone") or "Europe/Kyiv"),
            household_allow_telethon=self.household_allow_telethon,
        )

        self.session: aiohttp.ClientSession | None = None
        self.ha: HaClient | None = None
        self.tg_bot: TelegramBotClient | None = None
        self.tg_reader: TelegramReader | None = None
        self.silpo: SilpoMcpClient | None = None
        self.brain: GeminiBrain | None = None
        self._user_locks: dict[str, asyncio.Lock] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._pending_reply_ts: dict[str, int] = {}
        # admin_chat_id -> {"target": chat_id, "template": "resident"|"guest", "msg_id": int}
        self._awaiting_name: dict[str, dict[str, Any]] = {}
        self._book_tasks: dict[str, asyncio.Task[Any]] = {}
        self._book_stop_events: dict[str, asyncio.Event] = {}
        self.speaker_entity = str(cfg.get("speaker_entity") or DEFAULT_SPEAKER).strip()
        self.speaker_group_entity = str(cfg.get("speaker_group_entity") or "").strip()
        self.tv_entity = str(cfg.get("tv_entity") or "").strip()
        self.tv_remote_entity = str(cfg.get("tv_remote_entity") or "").strip()
        self.book_tts_engine = str(cfg.get("book_tts_engine") or TTS_ENGINE_ID).strip()
        self.book_tts_url = str(cfg.get("book_tts_url") or "").strip().rstrip("/")
        self.book_tts_voice = str(cfg.get("book_tts_voice") or "mykyta").strip() or "mykyta"
        self.book_tts_wake_entity = str(cfg.get("book_tts_wake_entity") or "").strip()
        self.tts_provider = str(cfg.get("tts_provider") or "gemini").strip().lower()
        self.tts_model = str(cfg.get("tts_model") or "gemini-3.8-flash-lite-tts").strip()
        saved_tts_voice = ""
        try:
            saved_tts_voice = str(self.storage.get_fact(HOUSEHOLD_SCOPE, "tts_voice") or "").strip()
        except Exception:
            saved_tts_voice = ""
        self.tts_voice = saved_tts_voice or str(cfg.get("tts_voice") or "Enzo").strip()
        self.announce_script = str(cfg.get("announce_script") or "").strip()
        self.health_sensors = cfg.get("health_sensors") if isinstance(cfg.get("health_sensors"), dict) else {}
        self.voice_id_enabled = bool(cfg.get("voice_id_enabled", False))
        try:
            self.voice_id_threshold = float(cfg.get("voice_id_threshold", 0.60))
        except Exception:
            self.voice_id_threshold = 0.60
        self.voice_id_log_only = bool(cfg.get("voice_id_log_only", True))
        self.voice_mirror_to_telegram = bool(cfg.get("voice_mirror_to_telegram", True))
        self.voice_id_engine = VoiceIdEngine(model_dir=os.path.join(DATA_DIR, "voice_models"))
        self._voice_enroll_pending: dict[str, list[list[float]]] = {}
        self._active_mic_enroll_chat_id: str = ""
        self._last_mic_enroll_ts: float = 0.0
        self._last_voice_speaker: dict[str, Any] | None = None
        self._tts_speaking: bool = False
        self._tts_cooldown_until: float = 0.0
        self.speech = SpeechCoordinator(
            synthesize_fn=lambda text, style_hint, voice, cache_key: self._synthesize_to_media_source(
                text,
                style_hint=style_hint,
                chat_id=HOUSEHOLD_CHAT_ID,
                voice=voice,
                cache_key=cache_key,
            ),
            ha_getter=lambda: self.ha,
            storage=self.storage,
            speaker_entity=self.speaker_entity,
            speaker_group_entity=self.speaker_group_entity,
            tv_entity=self.tv_entity,
            tv_remote_entity=self.tv_remote_entity,
            tts_voice=self.tts_voice,
            tts_model=self.tts_model,
            media_dir=TTS_MEDIA_DIR,
            rewrite_fn=self._rewrite_announcement_contextual,
            apply_volume_fn=self._apply_speaker_tts_volume_for_prio,
            restore_volume_fn=self._restore_speaker_volume,
            is_sleeping_fn=self._is_sleeping_now,
        )

    def _get_lock(self, chat_id: str) -> asyncio.Lock:
        lock = self._user_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[chat_id] = lock
        return lock

    async def on_startup(self, app: web.Application) -> None:
        self.session = aiohttp.ClientSession()
        self.ha = HaClient(
            self.sup_token,
            self.session,
            announce_script=self.announce_script,
            health_sensors=self.health_sensors,
        )
        if self.telegram_bot_token:
            self.tg_bot = TelegramBotClient(self.telegram_bot_token, self.session)
        if self.tg_api_id and self.tg_api_hash:
            self.tg_reader = TelegramReader(
                api_id=self.tg_api_id,
                api_hash=self.tg_api_hash,
                seed_session_path=os.path.join(CONFIG_DIR, "telegram.session"),
                runtime_session_path=os.path.join(DATA_DIR, "telegram.session"),
            )
            try:
                await self.tg_reader.start()
            except Exception as exc:
                print(f"LUMEN_TG startup_warn err={exc}", flush=True)
        self.silpo = SilpoMcpClient(
            session=self.session,
            seed_path=os.path.join(CONFIG_DIR, "silpo_auth.json"),
            runtime_path=os.path.join(DATA_DIR, "silpo_tokens.json"),
        )
        self.silpo.load()
        self.brain = GeminiBrain(
            api_key=self.gemini_api_key,
            session=self.session,
            ha=self.ha,
            storage=self.storage,
            users=self.users,
            chat_model=self.chat_model,
            news_model=self.news_model,
            image_model=self.image_model,
            tts_model=self.tts_model,
            tts_voice=self.tts_voice,
            max_daily_calls=self.max_daily_calls,
            tg_reader=self.tg_reader,
            silpo=self.silpo,
            health_owner_label=self.health_owner_label,
            alert_admin_cb=self._alert_admins_for_user,
            pantry_todo_entity=self.pantry_todo_entity,
            speech_fn=lambda msg, allow_sleep=False: self.speech.speak(
                SpeechRequest(
                    text=strip_markdown_for_tts(msg) or msg,
                    source="announce",
                    priority="normal",
                    allow_while_sleeping=bool(allow_sleep),
                    remember=False,
                    play=True,
                )
            ),
            book_callbacks={
                "list_books": self._tool_list_books,
                "book_control": self._tool_book_control,
                "find_book_scene": self._tool_find_book_scene,
                "get_book_context": self._tool_get_book_context,
                "send_household_message": self._tool_send_household_message,
                "create_poll": self._tool_create_poll,
                "get_poll_results": self._tool_get_poll_results,
            },
        )
        print(
            f"LUMEN started version={VERSION} lang={self.language} chat_model={self.chat_model} news_model={self.news_model} "
            f"image_model={self.image_model} tts={self.tts_provider}:{self.tts_model}:{self.tts_voice} max_daily_calls={self.max_daily_calls} "
            f"proactive={self.proactive_enabled} tg_bot={bool(self.tg_bot)} users={len(self.users.list_residents())}",
            flush=True,
        )
        if self.tg_bot:
            t = asyncio.create_task(self._telegram_poll_loop())
            self._bg_tasks.add(t)
            t.add_done_callback(self._bg_tasks.discard)
        rem_task = asyncio.create_task(self._reminder_loop())
        self._bg_tasks.add(rem_task)
        rem_task.add_done_callback(self._bg_tasks.discard)
        if self.proactive_enabled:
            task = asyncio.create_task(self._proactive_loop())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    async def on_cleanup(self, app: web.Application) -> None:
        for t in list(self._bg_tasks):
            t.cancel()
        if self.tg_reader:
            await self.tg_reader.stop()
        if self.session:
            await self.session.close()

    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "service": "lumen",
            "version": VERSION,
            "language": self.language,
            "chat_model": self.chat_model,
            "news_model": self.news_model,
            "image_model": self.image_model,
            "today_calls": self.storage.get_today_calls(),
            "max_daily_calls": self.max_daily_calls,
            "tokens": self.storage.get_token_usage_summary(days=7),
            "proactive_enabled": self.proactive_enabled,
            "tg_bot": bool(self.tg_bot),
            "users_count": len(self.users.list_approved_residents()),
            "telegram_reader": bool(self.tg_reader and self.tg_reader.enabled),
            "silpo_mcp": bool(self.silpo and self.silpo.enabled),
        })

    async def handle_news_process(self, request: web.Request) -> web.Response:
        assert self.brain is not None
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"status": "retry", "reason_code": "bad_json"}, status=400)
        title = str(payload.get("title") or "").strip()
        desc = str(payload.get("description") or "").strip()
        link = str(payload.get("link") or "").strip()
        if not title and not desc:
            return web.json_response({"status": "skip", "reason_code": "empty"})
        try:
            result = await self.brain.process_news(title=title, description=desc, link=link)
            print(f"LUMEN_NEWS decision={result['status']} reason={result.get('reason_code')} title={title[:60]}", flush=True)
            return web.json_response(result)
        except Exception as exc:
            print(f"LUMEN_NEWS error={exc}", flush=True)
            return web.json_response({"status": "retry", "reason_code": "gemini_error"})

    async def _snapshot_speaker_media(self, speaker: str) -> tuple[str, str, str] | None:
        """Capture currently playing stream on speaker (or its group) so we can resume it after TTS."""
        if not self.ha:
            return None
        candidates: list[str] = []
        if self.speaker_group_entity:
            candidates.append(self.speaker_group_entity)
        if speaker and speaker not in candidates:
            candidates.append(speaker)
        for target in candidates:
            try:
                st, attrs = await self.ha.get_entity_attrs(target)
                if st not in ("playing", "buffering"):
                    continue
                cid = str(attrs.get("media_content_id") or "").strip()
                if not cid or "lumen_tts" in cid:
                    continue
                ctype = str(attrs.get("media_content_type") or "audio/mp3").strip()
                print(f"LUMEN_TTS media_saved target={target} type={ctype} id={cid[:100]}", flush=True)
                return target, cid, ctype
            except Exception as exc:
                print(f"LUMEN_TTS media_save_err target={target} err={exc}", flush=True)
        return None

    async def _pause_speaker_media(self, saved: tuple[str, str, str] | None) -> None:
        """Pause currently playing media BEFORE changing volume so radio never spikes loudly."""
        if not self.ha or not saved:
            return
        target = saved[0]
        try:
            await self.ha.pause_media(target)
            for _ in range(10):
                await asyncio.sleep(0.15)
                if await self.ha.get_entity_state(target) not in ("playing", "buffering"):
                    break
        except Exception as exc:
            print(f"LUMEN_TTS media_pause_err target={target} err={exc}", flush=True)

    async def _restore_speaker_media(self, speaker: str, saved: tuple[str, str, str] | None) -> None:
        """Resume previously playing radio/audio stream on the original entity/group after TTS completes."""
        if not self.ha or not saved:
            return
        target, cid, ctype = saved
        target = target or speaker
        if not target:
            return
        try:
            await self.ha.play_media_url(target, cid, media_type=ctype)
            print(f"LUMEN_TTS media_restored target={target} id={cid[:100]}", flush=True)
        except Exception as exc:
            print(f"LUMEN_TTS media_restore_err target={target} err={exc}", flush=True)

    async def _is_sleeping_now(self) -> bool:
        if not self.ha:
            return False
        try:
            return await self.ha.get_entity_state("input_boolean.sleeping") == "on"
        except Exception:
            return False

    async def _apply_speaker_tts_volume_for_prio(self, _speaker: str, prio: str) -> float | None:
        if prio == "critical":
            # Ensure critical alerts are clearly audible even at night
            return await self._apply_speaker_tts_volume()
        return await self._apply_speaker_tts_volume()

    async def _rewrite_announcement_contextual(self, raw_text: str, ctx: dict[str, Any]) -> str:
        if not self.brain:
            return raw_text
        playing_info = "nothing"
        if ctx.get("playing_book"):
            playing_info = "an audiobook chapter is currently playing"
        elif ctx.get("playing_media"):
            playing_info = f"radio/media is currently playing ({ctx.get('playing_media')})"
        last_sp = str(ctx.get("last_spoken") or "").strip()
        sys_prompt = (
            "You are Lumen, a calm, natural, helpful household AI speaking aloud on a home speaker. "
            "Rewrite the factual announcement into ONE short, natural spoken sentence in Ukrainian (max 25 words). "
            "Keep all numbers, times, and facts exact. No markdown, no emojis, no quotes."
        )
        user_prompt = (
            f"Fact: {raw_text}\n"
            f"Context: sleeping={ctx.get('sleeping')}, priority={ctx.get('priority')}, media={playing_info}"
            + (f", recently_said={last_sp[:160]}" if last_sp else "")
            + "\nIf an audiobook or radio is playing, briefly acknowledge the interruption and say you'll return to it."
        )
        res = await self.brain.ask_lightweight(
            prompt=user_prompt,
            system_prompt=sys_prompt,
            response_format="text",
            task_name="speech_rewrite",
            temperature=0.35,
            max_output_tokens=160,
        )
        if res.get("ok") and res.get("data"):
            return str(res["data"]).strip()
        return raw_text

    async def handle_speak(self, request: web.Request) -> web.Response:
        """Unified Speech Coordinator endpoint for HA automations, alerts, and books.
        Accepts JSON: {text, source?, priority?, contextual?, cache_key?, style_hint?, speaker?, voice?, remember?, allow_while_sleeping?, play?}
        """
        assert self.ha is not None and self.brain is not None
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad_json"}, status=400)
        text = str(payload.get("text") or payload.get("message") or "").strip()
        if not text:
            return web.json_response({"ok": False, "error": "empty_text"}, status=400)
        req = SpeechRequest(
            text=text,
            source=str(payload.get("source") or "automation").strip(),
            priority=str(payload.get("priority") or "normal").strip(),
            contextual=bool(payload.get("contextual", False)),
            cache_key=str(payload.get("cache_key") or "").strip(),
            style_hint=str(payload.get("style_hint") or "").strip(),
            speaker=str(payload.get("speaker") or self.speaker_entity or "").strip(),
            voice=str(payload.get("voice") or self.tts_voice or "Milo").strip(),
            remember=bool(payload.get("remember", True)),
            allow_while_sleeping=bool(payload.get("allow_while_sleeping", False)),
            play=bool(payload.get("play", True)),
            skip_media_restore=bool(payload.get("skip_media_restore", False)),
        )
        try:
            src_low = req.source.lower()
            ck_low = req.cache_key.lower()
            cat = "books" if ("book" in src_low or "book" in ck_low) else ("news" if "news" in src_low else "events")
            tok = TOKEN_CATEGORY.set(cat)
            try:
                res = await self.speech.speak(req)
            finally:
                TOKEN_CATEGORY.reset(tok)
            return web.json_response(res, status=200 if res.get("ok") else 400)
        except Exception as exc:
            print(f"LUMEN_SPEAK error={exc}", flush=True)
            return web.json_response({"ok": False, "error": str(exc)}, status=502)

    async def handle_tts(self, request: web.Request) -> web.Response:
        """Self-contained TTS endpoint (delegates to unified SpeechCoordinator for backwards compatibility).
        Accepts JSON: {text, speaker?, voice?, style_hint?, play?, priority?, contextual?, cache_key?, remember?}
        """
        return await self.handle_speak(request)

    async def handle_stt(self, request: web.Request) -> web.Response:
        """Self-contained STT endpoint for Home Assistant Assist (stt.lumen).
        Accepts raw audio/wav (or raw 16kHz mono s16le PCM) body, or JSON {audio_b64, language?}.
        """
        assert self.brain is not None
        import base64 as _b64
        import io as _io
        import wave as _wave

        language = str(request.query.get("language") or "").strip()
        ctype = (request.content_type or "").lower()
        audio_bytes = b""
        sample_rate = 16000
        try:
            sample_rate = int(request.query.get("sample_rate") or 16000)
        except Exception:
            sample_rate = 16000

        if "application/json" in ctype:
            try:
                payload = await request.json()
            except Exception:
                return web.json_response({"ok": False, "error": "bad_json"}, status=400)
            b64 = str(payload.get("audio_b64") or "").strip()
            if not b64:
                return web.json_response({"ok": False, "error": "empty_audio"}, status=400)
            try:
                audio_bytes = _b64.b64decode(b64)
            except Exception:
                return web.json_response({"ok": False, "error": "bad_base64"}, status=400)
            if payload.get("language"):
                language = str(payload.get("language")).strip()
            if payload.get("sample_rate"):
                try:
                    sample_rate = int(payload.get("sample_rate"))
                except Exception:
                    pass
        else:
            audio_bytes = await request.read()

        if not audio_bytes:
            return web.json_response({"ok": False, "error": "empty_audio"}, status=400)

        # Ignore self-echo when Lumen is actively speaking through the room speaker
        if self.speech.should_ignore_echo() or self._tts_speaking or time.time() < self._tts_cooldown_until:
            print("LUMEN_STT ignored=self_echo", flush=True)
            return web.json_response({"ok": True, "text": "", "language": language, "ignored": "self_echo"})

        # Wrap raw PCM in a valid WAV header if needed.
        if audio_bytes[:4] == b"RIFF":
            wav_bytes = audio_bytes
        else:
            buf = _io.BytesIO()
            with _wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(audio_bytes)
            wav_bytes = buf.getvalue()

        t_stt_start = time.monotonic()
        try:
            stt_coro = self.brain.transcribe_audio(
                wav_bytes,
                language=language,
                chat_id=HOUSEHOLD_CHAT_ID,
            )
            voice_info: dict[str, Any] = {}
            vid_ms = 0
            mic_enroll_cid = self._active_mic_enroll_chat_id if self.voice_id_enabled else ""
            if mic_enroll_cid and mic_enroll_cid in self._voice_enroll_pending:
                text, (emb, dur) = await asyncio.gather(
                    stt_coro,
                    self.voice_id_engine.extract_embedding(wav_bytes),
                )
                vid_ms = int((time.monotonic() - t_stt_start) * 1000)
                enroll_user = self.users.get(mic_enroll_cid)
                await self._record_voice_enroll_embedding(
                    enroll_user,
                    mic_enroll_cid,
                    emb,
                    dur,
                    source="mic",
                )
                self._last_voice_speaker = None
                self._last_mic_enroll_ts = time.time()
                print(
                    f"LUMEN_VOICE_ID mic_enroll_sample user={mic_enroll_cid} dur={dur:.2f} ok={bool(emb)}",
                    flush=True,
                )
                voice_info = {"enrolling": True, "chat_id": mic_enroll_cid, "duration_sec": round(dur, 2)}
            elif self.voice_id_enabled and (profiles := self.storage.list_voice_profiles()):
                text, match = await asyncio.gather(
                    stt_coro,
                    self.voice_id_engine.identify(
                        wav_bytes,
                        profiles,
                        threshold=self.voice_id_threshold,
                    ),
                )
                vid_ms = int((time.monotonic() - t_stt_start) * 1000)
                matched_user = self.users.get(match.chat_id) if match.chat_id else None
                matched_name = matched_user.effective_name if matched_user else match.chat_id
                pretty_scores = {
                    (self.users.get(cid).effective_name if self.users.get(cid) else cid): sc
                    for cid, sc in match.scores.items()
                }
                print(
                    f"LUMEN_VOICE_ID matched={match.matched} speaker={matched_name or 'unknown'} "
                    f"score={match.score} threshold={self.voice_id_threshold} log_only={self.voice_id_log_only} "
                    f"dur={match.duration_sec} scores={pretty_scores}"
                    + (f" err={match.error}" if match.error else ""),
                    flush=True,
                )
                self._last_voice_speaker = {
                    "ts": time.time(),
                    "chat_id": match.chat_id if match.matched else "",
                    "name": matched_name if match.matched else "",
                    "score": match.score,
                    "matched": match.matched,
                }
                voice_info = {
                    "matched": match.matched,
                    "chat_id": match.chat_id if match.matched else "",
                    "name": matched_name if match.matched else "",
                    "score": match.score,
                    "log_only": self.voice_id_log_only,
                }
            else:
                text = await stt_coro
                self._last_voice_speaker = None
            stt_ms = int((time.monotonic() - t_stt_start) * 1000)
            print(f"LUMEN_STT lang={language or 'auto'} bytes={len(wav_bytes)} len={len(text)} ms={stt_ms} vid_ms={vid_ms}", flush=True)
            resp_payload: dict[str, Any] = {"ok": True, "text": text, "language": language}
            if voice_info:
                resp_payload["voice_id"] = voice_info
            return web.json_response(resp_payload)
        except Exception as exc:
            print(f"LUMEN_STT error={exc}", flush=True)
            return web.json_response({"ok": False, "error": str(exc)}, status=502)

    async def _fetch_article_text(self, url: str, max_chars: int = 2800) -> str:
        """Fetch an article URL and extract plain text for richer news summarization."""
        u = str(url or "").strip()
        if not u.startswith(("http://", "https://")) or self.session is None:
            return ""
        try:
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
                ),
                "Accept-Language": "uk,en;q=0.8",
            }
            async with self.session.get(
                u,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=6),
                allow_redirects=True,
            ) as resp:
                if resp.status != 200:
                    return ""
                ctype = (resp.content_type or "").lower()
                if "html" not in ctype and "text" not in ctype:
                    return ""
                raw_html = await resp.text(errors="ignore")
            # Remove scripts, styles, nav, headers, footers, noscript, svg
            cleaned = re.sub(
                r"<(script|style|noscript|svg|nav|header|footer|aside)[^>]*>.*?</\1>",
                " ",
                raw_html,
                flags=re.IGNORECASE | re.DOTALL,
            )
            cleaned = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h[1-6]>", "\n", cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r"<[^>]+>", " ", cleaned)
            cleaned = html.unescape(cleaned)
            lines = [re.sub(r"\s+", " ", ln).strip() for ln in cleaned.splitlines()]
            # Keep meaningful sentences/paragraphs, drop short menu noise
            kept = [ln for ln in lines if len(ln) >= 35]
            return "\n".join(kept)[:max_chars].strip()
        except Exception as exc:
            print(f"LUMEN_ASK fetch_url_skip err={exc}", flush=True)
            return ""

    async def handle_ask(self, request: web.Request) -> web.Response:
        """Unified lightweight endpoint for external HA automations (flash-lite, no history/tools).
        Accepts JSON: {prompt|instructions, system_prompt?, response_format: 'text'|'json', task_name?, fetch_url?, temperature?, max_output_tokens?}
        """
        assert self.brain is not None
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad_json"}, status=400)
        prompt = str(payload.get("prompt") or payload.get("instructions") or "").strip()
        system_prompt = str(payload.get("system_prompt") or "").strip()
        response_format = str(payload.get("response_format") or "text").strip().lower()
        task_name = str(payload.get("task_name") or "").strip()[:40]
        fetch_url = str(payload.get("fetch_url") or "").strip()
        temperature = float(payload.get("temperature") if payload.get("temperature") is not None else 0.3)
        max_tokens = int(payload.get("max_output_tokens") or 1024)
        if not prompt:
            return web.json_response({"ok": False, "error": "empty_prompt"}, status=400)
        fetched_chars = 0
        if fetch_url:
            article_text = await self._fetch_article_text(fetch_url)
            if article_text:
                fetched_chars = len(article_text)
                prompt = f"{prompt}\n\nТекст статті:\n{article_text}"
        ask_cat = "news" if "news" in task_name.lower() else "events"
        ask_tok = TOKEN_CATEGORY.set(ask_cat)
        try:
            res = await self.brain.ask_lightweight(
                prompt=prompt,
                system_prompt=system_prompt,
                response_format=response_format,
                task_name=task_name,
                temperature=temperature,
                max_output_tokens=max_tokens,
            )
            status_code = 200 if res.get("ok") else 502
            print(
                f"LUMEN_ASK task={task_name or 'general'} fmt={response_format} ok={res.get('ok')}"
                + (f" fetched_chars={fetched_chars}" if fetch_url else ""),
                flush=True,
            )
            return web.json_response(res, status=status_code)
        except Exception as exc:
            print(f"LUMEN_ASK error task={task_name or 'general'} err={exc}", flush=True)
            return web.json_response({"ok": False, "error": str(exc)}, status=502)
        finally:
            TOKEN_CATEGORY.reset(ask_tok)

    async def handle_text(self, request: web.Request) -> web.Response:
        """Lightweight single-turn text endpoint for HA scripts (flash-lite, no history/tools)."""
        assert self.brain is not None
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad_json"}, status=400)
        instructions = str(payload.get("instructions") or "").strip()
        task_name = str(payload.get("task_name") or "").strip()[:40]
        if not instructions:
            return web.json_response({"ok": False, "error": "empty_instructions"}, status=400)
        try:
            text = await self.brain.generate_short_text(instructions, task_name=task_name)
            print(f"LUMEN_TEXT task={task_name or 'general'} len={len(text)}", flush=True)
            return web.json_response({"ok": True, "data": text})
        except Exception as exc:
            print(f"LUMEN_TEXT error task={task_name or 'general'} err={exc}", flush=True)
            return web.json_response({"ok": False, "error": str(exc)}, status=502)

    async def handle_conversation(self, request: web.Request) -> web.Response:
        """Synchronous endpoint for HA Conversation Agent (Assist / ESPHome Voice)."""
        assert self.ha is not None and self.brain is not None
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad_json"}, status=400)
        text = str(payload.get("text") or "").strip()
        if not text:
            return web.json_response({"ok": False, "error": "empty_text"}, status=400)
        speak_via_speaker = bool(payload.get("speak_via_speaker", False))
        req_chat_id = str(payload.get("chat_id") or "").strip()
        # Skip LLM reply during active Voice PE microphone enrollment (just capture the voiceprint silently)
        if not req_chat_id and self._last_mic_enroll_ts and (time.time() - self._last_mic_enroll_ts) <= 15.0:
            self._last_mic_enroll_ts = 0.0
            return web.json_response({
                "ok": True,
                "text": "Зразок голосу прийнято.",
                "speech": "",
                "spoken_via_speaker": False,
                "user": "voice_enroll",
            })
        if not req_chat_id and (self.speech.should_ignore_echo() or self._tts_speaking or time.time() < self._tts_cooldown_until):
            print("LUMEN_CONV ignored=self_echo", flush=True)
            return web.json_response({
                "ok": True,
                "text": "",
                "speech": "",
                "spoken_via_speaker": False,
                "ignored": "self_echo",
            })
        if not req_chat_id and self.voice_id_enabled and not self.voice_id_log_only and self._last_voice_speaker:
            lvs = self._last_voice_speaker
            if (time.time() - float(lvs.get("ts") or 0)) <= 30.0:
                if lvs.get("matched") and lvs.get("chat_id"):
                    req_chat_id = str(lvs["chat_id"])
                    print(
                        f"LUMEN_VOICE_ID routed_conv speaker={lvs.get('name') or req_chat_id} score={lvs.get('score')}",
                        flush=True,
                    )
                else:
                    guest_mode = False
                    if self.ha is not None:
                        try:
                            guest_mode = (await self.ha.get_entity_state("input_boolean.guest_mode")) == "on"
                        except Exception:
                            guest_mode = False
                    if not guest_mode:
                        print(
                            f"LUMEN_VOICE_ID ignored=unknown_speaker score={lvs.get('score')}",
                            flush=True,
                        )
                        return web.json_response({
                            "ok": True,
                            "reply": "",
                            "spoken_via_speaker": False,
                            "ignored": "unknown_speaker",
                        })
        user = self.users.get(req_chat_id) if req_chat_id else self.users.get(HOUSEHOLD_CHAT_ID)
        if user is None or not user.is_approved:
            user = self.users.get(HOUSEHOLD_CHAT_ID)
        if user is None:
            return web.json_response({"ok": False, "error": "household_profile_missing"}, status=500)

        spoken_via_speaker = False
        t_conv_start = time.monotonic()
        llm_ms = 0
        tts_ms = 0
        async with self._get_lock(user.chat_id):
            try:
                res = await self.brain.chat(user, text, voice_mode=speak_via_speaker)
                llm_ms = int((time.monotonic() - t_conv_start) * 1000)
                answer = res.text
                already_announced = bool(res.announced_to_telegram)
                # If the model already called announce tool or just started radio/music, don't speak over it
                if speak_via_speaker and answer and not already_announced and not getattr(res, "started_media", False):
                    t_tts_start = time.monotonic()
                    try:
                        if self.tts_provider == "gemini" and os.path.isdir("/media"):
                            clean_for_tts = strip_markdown_for_tts(answer)
                            v_tok = TOKEN_CATEGORY.set("voice")
                            try:
                                sp_res = await self.speech.speak(
                                    SpeechRequest(
                                        text=clean_for_tts,
                                        source="conversation",
                                        priority="normal",
                                        contextual=False,
                                        speaker=self.speaker_entity,
                                        voice=self.tts_voice,
                                        remember=False,
                                        allow_while_sleeping=True,
                                        play=True,
                                    )
                                )
                            finally:
                                TOKEN_CATEGORY.reset(v_tok)
                            spoken_via_speaker = bool(sp_res.get("played"))
                            tts_ms = int(sp_res.get("synth_ms") or ((time.monotonic() - t_tts_start) * 1000))
                        else:
                            ann = await self.ha.announce(answer, allow_while_sleeping=True)
                            spoken_via_speaker = bool(ann.get("ok"))
                    except Exception as exc:
                        print(f"LUMEN_CONV tts_err={exc}, falling back to announce_script", flush=True)
                        try:
                            ann = await self.ha.announce(answer, allow_while_sleeping=True)
                            spoken_via_speaker = bool(ann.get("ok"))
                        except Exception as exc2:
                            print(f"LUMEN_CONV announce_err={exc2}", flush=True)
            except Exception as exc:
                print(f"LUMEN_CONV error={exc}", flush=True)
                return web.json_response({
                    "ok": False,
                    "speech": "Вибач, зараз не зміг обробити запит.",
                    "text": f"Помилка: {str(exc)[:180]}",
                    "spoken_via_speaker": False,
                }, status=500)

        clean_speech = strip_markdown_for_tts(answer)
        total_ms = int((time.monotonic() - t_conv_start) * 1000)
        print(f"LUMEN_CONV replied user={user.chat_id} len={len(answer)} speaker={spoken_via_speaker} llm_ms={llm_ms} tts_synth_ms={tts_ms} total_ms={total_ms}", flush=True)
        if (
            self.voice_mirror_to_telegram
            and self.tg_bot is not None
            and user.chat_id != HOUSEHOLD_CHAT_ID
            and not already_announced
            and answer
        ):
            try:
                mirror_html = f"🎙 <i>{escape_html(text)}</i>\n\n{markdown_to_telegram_html(answer)}"
                await self.tg_bot.send_message(user.chat_id, mirror_html)
                print(f"LUMEN_VOICE_ID mirrored_to_tg user={user.chat_id} len={len(answer)}", flush=True)
            except Exception as exc:
                print(f"LUMEN_VOICE_ID mirror_tg_err user={user.chat_id} err={exc}", flush=True)
        return web.json_response({
            "ok": True,
            "speech": clean_speech,
            "text": answer,
            "spoken_via_speaker": spoken_via_speaker,
        })

    async def handle_event(self, request: web.Request) -> web.Response:
        """Unified HA -> Lumen event intake.

        Accepts JSON:
          {event, data?, priority?, instant_text?, source?, think?, notify_telegram?}

        For critical events, an instant cached reflex phrase is spoken immediately
        ("підкірка") while the full event is processed in the background by Lumen,
        which may silently save context (replying SILENT) or speak a concise follow-up.
        """
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)

        event_name = normalize_event_name(payload.get("event") or payload.get("event_type") or "")
        if not event_name:
            return web.json_response({"ok": False, "error": "empty_event"}, status=400)

        data = payload.get("data")
        if not isinstance(data, dict):
            data = {"value": data} if data is not None else {}

        priority = resolve_event_priority(event_name, payload.get("priority"))
        source = str(payload.get("source") or "home_assistant").strip() or "home_assistant"
        think = bool(payload.get("think", True))
        notify_telegram = bool(payload.get("notify_telegram", False))
        instant_text = resolve_instant_phrase(
            event_name,
            lang=self.language,
            priority=priority,
            explicit_text=str(payload.get("instant_text") or ""),
        )

        print(
            f"LUMEN_EVENT received event={event_name} priority={priority} "
            f"reflex={bool(instant_text)} think={think} source={source}",
            flush=True,
        )

        task = asyncio.create_task(
            self._process_home_event(
                event_name=event_name,
                data=data,
                priority=priority,
                source=source,
                instant_text=instant_text,
                think=think,
                notify_telegram=notify_telegram,
            )
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

        return web.json_response(
            {
                "ok": True,
                "status": "accepted",
                "event": event_name,
                "priority": priority,
                "reflex": bool(instant_text),
                "think": think,
            },
            status=202,
        )

    async def _process_home_event(
        self,
        *,
        event_name: str,
        data: dict[str, Any],
        priority: str,
        source: str,
        instant_text: str,
        think: bool,
        notify_telegram: bool,
    ) -> None:
        assert self.brain is not None
        is_critical = priority == "critical"

        # 1. Reflex path ("підкірка"): speak immediately from permanent phrase cache.
        if instant_text:
            try:
                await self.speech.speak(
                    SpeechRequest(
                        text=instant_text,
                        source=event_name,
                        priority=priority,
                        cache_key=f"ev_{event_name}",
                        allow_while_sleeping=is_critical,
                        remember=True,
                        play=True,
                    )
                )
            except Exception as exc:
                print(f"LUMEN_EVENT reflex_err event={event_name} err={exc}", flush=True)

            if is_critical and self.tg_bot:
                for adm in self.users.list_admins():
                    try:
                        await self.tg_bot.send_message(
                            adm.chat_id,
                            f"🚨 {escape_html(instant_text)}",
                        )
                    except Exception as exc:
                        print(f"LUMEN_EVENT tg_reflex_err event={event_name} admin={adm.chat_id} err={exc}", flush=True)

        if not think:
            return

        # 2. Cognitive path ("розум"): let Lumen evaluate context, memory, calendar, etc.
        user = self.users.get(HOUSEHOLD_CHAT_ID)
        if user is None:
            print(f"LUMEN_EVENT no_household_user event={event_name}", flush=True)
            return

        prompt = build_event_prompt(
            event_name,
            data,
            priority=priority,
            reflex_spoken=instant_text,
            source=source,
            lang=self.language,
        )
        t0 = time.monotonic()
        ev_tok = TOKEN_CATEGORY.set("events")
        try:
            async with self._get_lock(HOUSEHOLD_CHAT_ID):
                try:
                    res = await self.brain.chat(user, prompt)
                    answer = (res.text or "").strip()
                except Exception as exc:
                    print(f"LUMEN_EVENT think_err event={event_name} err={exc}", flush=True)
                    return

            llm_ms = int((time.monotonic() - t0) * 1000)
            if is_silent_reply(answer):
                print(f"LUMEN_EVENT silent event={event_name} llm_ms={llm_ms}", flush=True)
                return

            clean_answer = strip_markdown_for_tts(answer)
            if not clean_answer:
                print(f"LUMEN_EVENT empty_after_strip event={event_name} llm_ms={llm_ms}", flush=True)
                return

            print(f"LUMEN_EVENT speak event={event_name} llm_ms={llm_ms} len={len(clean_answer)}", flush=True)
            try:
                await self.speech.speak(
                    SpeechRequest(
                        text=clean_answer,
                        source=event_name,
                        priority=priority,
                        allow_while_sleeping=is_critical,
                        remember=True,
                        play=True,
                    )
                )
            except Exception as exc:
                print(f"LUMEN_EVENT speak_err event={event_name} err={exc}", flush=True)
        finally:
            TOKEN_CATEGORY.reset(ev_tok)

        # Ensure any media/radio started during event tool-calling plays AFTER the brief finishes
        media_calls = getattr(res, "media_calls", None) or []
        if media_calls and self.ha is not None:
            for mc in media_calls:
                try:
                    await self.ha.control_entity(
                        str(mc.get("entity_id") or ""),
                        str(mc.get("action") or ""),
                        mc.get("params"),
                        user=user,
                    )
                    print(
                        f"LUMEN_EVENT media_after_speak event={event_name} entity={mc.get('entity_id')}",
                        flush=True,
                    )
                except Exception as exc:
                    print(
                        f"LUMEN_EVENT media_after_speak_err event={event_name} entity={mc.get('entity_id')} err={exc}",
                        flush=True,
                    )

        if (notify_telegram or is_critical) and self.tg_bot:
            for adm in self.users.list_admins():
                try:
                    await self.tg_bot.send_message(
                        adm.chat_id,
                        escape_html(clean_answer),
                    )
                except Exception as exc:
                    print(f"LUMEN_EVENT tg_err event={event_name} admin={adm.chat_id} err={exc}", flush=True)

    async def handle_connector(self, request: web.Request) -> web.Response:
        """Channel for Home Assistant voice/connector requests -> household-automation context."""
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        task = asyncio.create_task(self._process_ha_automation_event(payload))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return web.json_response({"status": "accepted"}, status=202)

    async def _process_ha_automation_event(self, payload: dict[str, Any]) -> None:
        assert self.ha is not None and self.brain is not None
        text = str(payload.get("text") or "").strip()
        if not text:
            return
        user = self.users.get(HOUSEHOLD_CHAT_ID)
        if user is None:
            return
        async with self._get_lock(HOUSEHOLD_CHAT_ID):
            try:
                res = await self.brain.chat(user, text)
                answer = res.text
            except Exception as exc:
                print(f"LUMEN_CONNECTOR error={exc}", flush=True)
                answer = f"Помилка при зверненні до Gemini: {str(exc)[:160]}"
        clean_answer = strip_markdown_for_tts(answer)
        if clean_answer:
            try:
                await self.speech.speak(
                    SpeechRequest(
                        text=clean_answer,
                        source="connector",
                        priority="normal",
                        remember=True,
                        play=True,
                    )
                )
                print(f"LUMEN_CONNECTOR ha_spoken len={len(clean_answer)}", flush=True)
            except Exception as exc:
                print(f"LUMEN_CONNECTOR speak_err={exc}", flush=True)

    # --- Direct Telegram Bot polling & routing ---

    async def _telegram_poll_loop(self) -> None:
        assert self.tg_bot is not None
        raw_offset = self.storage.get_kv("update_offset", "0")
        try:
            offset = int(raw_offset)
        except ValueError:
            offset = 0
        print(f"LUMEN_BOT polling started offset={offset}", flush=True)
        while True:
            try:
                updates = await self.tg_bot.get_updates(offset=offset, timeout=30)
                for upd in updates:
                    upd_id = int(upd.get("update_id") or 0)
                    try:
                        await self._handle_telegram_update(upd)
                    except Exception as exc:
                        print(f"LUMEN_BOT update_err id={upd_id} err={exc}", flush=True)
                    offset = upd_id + 1
                    self.storage.set_kv("update_offset", str(offset))
            except asyncio.CancelledError:
                return
            except TelegramConflictError as exc:
                print(f"LUMEN_BOT conflict_backoff_30s err={exc}", flush=True)
                await asyncio.sleep(30)
            except Exception as exc:
                print(f"LUMEN_BOT poll_err={exc}", flush=True)
                await asyncio.sleep(5)

    async def _handle_telegram_update(self, upd: dict[str, Any]) -> None:
        if "callback_query" in upd:
            await self._handle_callback_query(upd["callback_query"])
        elif "message" in upd:
            await self._handle_tg_message(upd["message"])

    async def _handle_callback_query(self, cb: dict[str, Any]) -> None:
        assert self.tg_bot is not None and self.ha is not None
        cb_id = str(cb.get("id") or "")
        data = str(cb.get("data") or "")
        from_user = cb.get("from") or {}
        from_id = str(from_user.get("id") or "")
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or from_id)
        msg_id = msg.get("message_id")

        actor = self.users.get(from_id)
        is_admin = bool(actor and actor.is_admin and actor.is_approved)

        # Safety plan callbacks -> forward to HA in exact HA event format (lumen does NOT answer itself!)
        if data.startswith("safety:"):
            if not is_admin:
                await self.tg_bot.answer_callback_query(cb_id, "Недоступно")
                print(f"LUMEN_SAFETY denied from={from_id} data={data}", flush=True)
                return
            await self.ha.fire_event("telegram_callback", {
                "id": cb_id,
                "data": data,
                "chat_id": int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id,
                "user_id": int(from_id) if from_id.lstrip("-").isdigit() else from_id,
                "from_first": from_user.get("first_name", ""),
                "from_last": from_user.get("last_name", ""),
                "message": msg,
            })
            print(f"LUMEN_SAFETY forwarded from={from_id} data={data}", flush=True)
            return

        # Check-in buttons -> strictly the target user themselves
        if data.startswith("lumen_checkin:"):
            await self._handle_checkin_callback(cb_id, from_id, chat_id, msg_id, data)
            return

        # Book reader buttons -> strictly the book owner
        if data.startswith("lumen_book:"):
            await self._handle_book_callback(cb_id, from_id, chat_id, msg_id, data)
            return

        # Study mode buttons -> strictly the course owner
        if data.startswith("lumen_study:"):
            await self._handle_study_callback(cb_id, from_id, chat_id, msg_id, data)
            return

        # Household message acknowledgement button
        if data == "lumen_msg:ok":
            await self.tg_bot.answer_callback_query(cb_id, "Добре!")
            if msg_id:
                await self.tg_bot.edit_message_reply_markup(chat_id, msg_id, {"inline_keyboard": []})
            return

        # Household poll vote button
        if data.startswith("lumen_poll:"):
            await self._handle_poll_callback(cb_id, from_id, chat_id, msg_id, data)
            return
        if data.startswith("lumen_tts_voice:"):
            if not is_admin:
                await self.tg_bot.answer_callback_query(cb_id, "Лише для адміністратора")
                return
            new_voice = data.split(":", 1)[1].strip()
            if new_voice:
                self._apply_tts_voice_live(new_voice)
                txt, kb = self._build_tts_voice_card()
                await self.tg_bot.answer_callback_query(cb_id, f"Голос змінено на {new_voice}")
                if msg_id:
                    await self.tg_bot.edit_message_text(chat_id, msg_id, txt, reply_markup=kb)
            return

        # Auth & admin callbacks -> admin only
        if data.startswith("lumen_auth:") or data.startswith("lumen_admin:"):
            if not is_admin:
                await self.tg_bot.answer_callback_query(cb_id, "Лише для адміністратора")
                return
            if data.startswith("lumen_auth:"):
                await self._handle_auth_callback(cb_id, from_id, chat_id, msg_id, data)
            else:
                await self._handle_admin_callback(cb_id, from_id, chat_id, msg_id, data)
            return

        await self.tg_bot.answer_callback_query(cb_id)

    async def _handle_auth_callback(
        self,
        cb_id: str,
        admin_id: str,
        chat_id: str,
        msg_id: int | None,
        data: str,
    ) -> None:
        assert self.tg_bot is not None
        parts = data.split(":")
        if len(parts) < 3:
            await self.tg_bot.answer_callback_query(cb_id, "Некоректні дані")
            return
        action, target_cid = parts[1], parts[2]
        target = self.users.get(target_cid)
        if target is None:
            await self.tg_bot.answer_callback_query(cb_id, "Користувача не знайдено")
            return

        if action == "reject":
            self.users.reject(target_cid)
            await self.tg_bot.answer_callback_query(cb_id, "Відхилено")
            if msg_id:
                await self.tg_bot.edit_message_text(
                    chat_id, msg_id,
                    f"❌ Відхилено запит від <b>{escape_html(target.tg_name or target_cid)}</b> (<code>{escape_html(target_cid)}</code>).",
                )
            return

        if action in ("resident", "guest"):
            self._awaiting_name[admin_id] = {"target": target_cid, "template": action, "msg_id": msg_id}
            default_name = target.tg_name or target_cid
            label = "мешканець" if action == "resident" else "гість"
            await self.tg_bot.answer_callback_query(cb_id, f"Обрано: {label}")
            kb = {
                "inline_keyboard": [
                    [{"text": f"Залишити «{default_name}»", "callback_data": f"lumen_auth:confirm:{target_cid}:{action}"}]
                ]
            }
            if msg_id:
                await self.tg_bot.edit_message_text(
                    chat_id, msg_id,
                    f"Ім'я в домі для <b>{escape_html(default_name)}</b> ({label})?\n"
                    "Натисни кнопку нижче або надішли інше ім'я повідомленням.",
                    reply_markup=kb,
                )
            return

        if action == "confirm" and len(parts) >= 4:
            template = parts[3]
            self._awaiting_name.pop(admin_id, None)
            await self._finalize_approval(chat_id, msg_id, target_cid, template, target.tg_name or target_cid)
            await self.tg_bot.answer_callback_query(cb_id, "Схвалено!")
            return

        await self.tg_bot.answer_callback_query(cb_id)

    async def _finalize_approval(
        self,
        admin_chat_id: str,
        msg_id: int | None,
        target_cid: str,
        template: str,
        display_name: str,
    ) -> None:
        assert self.tg_bot is not None and self.brain is not None
        approved = self.users.approve(target_cid, template=template, display_name=display_name)
        label = "мешканець" if template == "resident" else "гість"
        text = f"✅ <b>{escape_html(approved.effective_name)}</b> — {label} (<code>{escape_html(target_cid)}</code>)."
        if msg_id:
            await self.tg_bot.edit_message_text(admin_chat_id, msg_id, text)
        else:
            await self.tg_bot.send_message(admin_chat_id, text)

        # Greet the newly approved resident and start onboarding
        try:
            async with self._get_lock(approved.chat_id):
                welcome = await self.brain.chat(
                    approved,
                    "Мене щойно схвалили в Люмені. Привітайся та почни коротке знайомство.",
                )
            await self.tg_bot.send_message(approved.chat_id, markdown_to_telegram_html(welcome.text))
        except Exception as exc:
            print(f"LUMEN_AUTH welcome_err target={target_cid} err={exc}", flush=True)
            await self.tg_bot.send_message(
                approved.chat_id,
                "Тебе схвалено! Напиши, як до тебе звертатися, у якому ти місті (якщо не Київ) і який стиль спілкування тобі подобається.",
            )
        if self.voice_id_enabled:
            try:
                await self.tg_bot.send_message(
                    approved.chat_id,
                    "🎙 Хочеш, щоб я впізнавав тебе по голосу біля розумної колонки? "
                    "Напиши <code>/voice enroll</code> і надішли 3 короткі голосові (по 3–5 секунд). Це добровільно.",
                )
            except Exception as exc:
                print(f"LUMEN_VOICE_ID onboarding_hint_err target={target_cid} err={exc}", flush=True)

    def _build_user_card(self, target: UserProfile) -> tuple[str, dict[str, Any]]:
        lang = self.language
        st = t(f"status.{target.status}", lang) if target.status in ("approved", "pending", "rejected", "blocked") else target.status
        role_txt = t(f"role.{ 'admin' if target.is_admin else ('resident' if 'ha_control' in target.capabilities else 'guest') }", lang)
        lines = [
            f"<b>{escape_html(target.effective_name)}</b> (<code>{escape_html(target.chat_id)}</code>)",
            t("users.card.status_line", lang, status=st, role=role_txt, tz=escape_html(target.timezone)),
            t("users.card.baseline_note", lang),
        ]
        if target.person_entity:
            lines.append(f"Person HA: <code>{escape_html(target.person_entity)}</code>")
        if target.denied_entities:
            lines.append(t("users.card.denied_entities", lang, items=escape_html(", ".join(target.denied_entities))))
        if target.denied_areas:
            lines.append(t("users.card.denied_areas", lang, items=escape_html(", ".join(target.denied_areas))))

        kb_rows: list[list[dict[str, str]]] = []
        row: list[dict[str, str]] = []
        for cap in ADMIN_CARD_CAPABILITIES:
            if cap == "telethon" and not target.is_admin:
                continue
            mark = "✅" if target.has_cap(cap) else "❌"
            row.append({"text": f"{mark} {cap_label(cap, lang)}", "callback_data": f"lumen_admin:cap:{target.chat_id}:{cap}"})
            if len(row) == 2:
                kb_rows.append(row)
                row = []
        if row:
            kb_rows.append(row)

        ev_text = t("users.btn.home_events_on", lang) if target.home_events else t("users.btn.home_events_off", lang)
        kb_rows.append([
            {"text": ev_text, "callback_data": f"lumen_admin:ev:{target.chat_id}"},
            {"text": t("users.btn.tpl_resident", lang), "callback_data": f"lumen_admin:tpl:{target.chat_id}:resident"},
            {"text": t("users.btn.tpl_guest", lang), "callback_data": f"lumen_admin:tpl:{target.chat_id}:guest"},
        ])
        if not target.is_admin:
            blk_text = t("users.btn.block", lang) if target.status != "blocked" else t("users.btn.unblock", lang)
            kb_rows.append([
                {"text": blk_text, "callback_data": f"lumen_admin:blk:{target.chat_id}"},
                {"text": t("users.btn.back_list", lang), "callback_data": "lumen_admin:list"},
            ])
        else:
            kb_rows.append([{"text": t("users.btn.back_list", lang), "callback_data": "lumen_admin:list"}])
        return "\n".join(lines), {"inline_keyboard": kb_rows}

    def _build_users_list(self) -> tuple[str, dict[str, Any]]:
        lang = self.language
        residents = self.users.list_residents(include_system=False)
        if not residents:
            return t("users.empty", lang), {"inline_keyboard": []}
        lines = [t("users.header", lang)]
        kb_rows: list[list[dict[str, str]]] = []
        for u in residents:
            icon = "👑" if u.is_admin else ("✅" if u.is_approved else ("⏳" if u.status == "pending" else "🚫"))
            role_txt = t(f"role.{ 'admin' if u.is_admin else ('resident' if 'ha_control' in u.capabilities else 'guest') }", lang)
            lines.append(f"{icon} {escape_html(u.effective_name)} — {role_txt} ({u.status})")
            kb_rows.append([{"text": f"⚙️ {u.effective_name}", "callback_data": f"lumen_admin:open:{u.chat_id}"}])
        return "\n".join(lines), {"inline_keyboard": kb_rows}

    async def _handle_admin_callback(
        self,
        cb_id: str,
        admin_id: str,
        chat_id: str,
        msg_id: int | None,
        data: str,
    ) -> None:
        assert self.tg_bot is not None
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "noop":
            await self.tg_bot.answer_callback_query(cb_id)
            return
        if action == "list":
            txt, kb = self._build_users_list()
            if msg_id:
                await self.tg_bot.edit_message_text(chat_id, msg_id, txt, reply_markup=kb)
            await self.tg_bot.answer_callback_query(cb_id)
            return

        if len(parts) < 3:
            await self.tg_bot.answer_callback_query(cb_id)
            return
        target_cid = parts[2]
        target = self.users.get(target_cid)
        if target is None:
            await self.tg_bot.answer_callback_query(cb_id, "Не знайдено")
            return

        if action == "cap" and len(parts) >= 4:
            cap = parts[3]
            if cap == "telethon" and not target.is_admin:
                await self.tg_bot.answer_callback_query(cb_id, "Поки лише для адміна")
                return
            target = self.users.toggle_capability(target_cid, cap)
            # Keep speaker announcements synced with home control
            if cap == "ha_control":
                caps = set(target.capabilities)
                if "ha_control" in caps:
                    caps.add("ha_announce")
                else:
                    caps.discard("ha_announce")
                target = self.users.set_capabilities(target_cid, list(caps))
        elif action == "ev":
            target = self.users.set_home_events(target_cid, not target.home_events)
        elif action == "tpl" and len(parts) >= 4:
            tpl = parts[3]
            caps = template_capabilities(tpl)
            if target.is_admin:
                caps = list(set(caps) | {"telethon"})
            target = self.users.set_capabilities(target_cid, caps)
        elif action == "blk" and not target.is_admin:
            target = self.users.set_status(target_cid, "approved" if target.status == "blocked" else "blocked")

        txt, kb = self._build_user_card(target)
        if msg_id:
            await self.tg_bot.edit_message_text(chat_id, msg_id, txt, reply_markup=kb)
        await self.tg_bot.answer_callback_query(cb_id)

    async def _extract_attachment(self, msg: dict[str, Any]) -> tuple[str, bytes] | None:
        assert self.tg_bot is not None
        file_id = ""
        mime = "application/octet-stream"
        if "photo" in msg and isinstance(msg["photo"], list) and msg["photo"]:
            file_id = str(msg["photo"][-1].get("file_id") or "")
            mime = "image/jpeg"
        elif "voice" in msg and isinstance(msg["voice"], dict):
            file_id = str(msg["voice"].get("file_id") or "")
            mime = str(msg["voice"].get("mime_type") or "audio/ogg")
        elif "audio" in msg and isinstance(msg["audio"], dict):
            file_id = str(msg["audio"].get("file_id") or "")
            mime = str(msg["audio"].get("mime_type") or "audio/mpeg")
        elif "video_note" in msg and isinstance(msg["video_note"], dict):
            file_id = str(msg["video_note"].get("file_id") or "")
            mime = "video/mp4"
        elif "video" in msg and isinstance(msg["video"], dict):
            file_id = str(msg["video"].get("file_id") or "")
            mime = str(msg["video"].get("mime_type") or "video/mp4")
        elif "document" in msg and isinstance(msg["document"], dict):
            file_id = str(msg["document"].get("file_id") or "")
            mime = str(msg["document"].get("mime_type") or "application/octet-stream")
        if not file_id:
            return None
        raw = await self.tg_bot.download_file(file_id)
        return mime, raw

    async def _typing_loop(self, chat_id: str, stop_event: asyncio.Event) -> None:
        assert self.tg_bot is not None
        while not stop_event.is_set():
            await self.tg_bot.send_chat_action(chat_id, "typing")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=4.5)
            except asyncio.TimeoutError:
                continue

    def _apply_tts_voice_live(self, voice_name: str) -> None:
        clean = str(voice_name or "").strip()[:40]
        if not clean:
            return
        self.tts_voice = clean
        if hasattr(self, "speech") and self.speech is not None:
            self.speech.tts_voice = clean
        if self.brain is not None:
            self.brain.tts_voice = clean
        try:
            self.storage.set_fact(HOUSEHOLD_SCOPE, "tts_voice", clean)
        except Exception as exc:
            print(f"LUMEN_TTS_VOICE save_err={exc}", flush=True)
        print(f"LUMEN_TTS_VOICE changed={clean}", flush=True)

    def _build_tts_voice_card(self) -> tuple[str, dict[str, Any] | None]:
        txt = (
            f"🎙 <b>Голос Люмена (TTS)</b>\n"
            f"Зараз: <code>{escape_html(self.tts_voice)}</code>\n\n"
            f"Щоб змінити, напиши:\n"
            f"<code>/lumen_voice Назва</code>\n"
            f"<i>(Наприклад: Milo, Bodi, Algieba, Algenib, Iapetus, Charon, Puck, Kore, Enzo — "
            f"або будь-який інший із <a href=\"https://aistudio.google.com/generate-speech\">Google AI Studio</a>.)</i>\n\n"
            f"Змінюється миттєво, без перезапуску."
        )
        return txt, None

    def _handle_voice_command(self, user: UserProfile, full_text: str) -> str:
        toks = full_text.split(maxsplit=1)
        sub = toks[1].strip().lower() if len(toks) > 1 else "status"
        if not self.voice_id_enabled:
            return (
                "🎙 <b>Voice ID вимкнено</b> у конфігурації (<code>voice_id_enabled: false</code>).\n"
                "Увімкни його в <code>config.json</code>, щоб реєструвати голоси мешканців."
            )
        if sub in ("enroll", "add", "record", "start"):
            self._voice_enroll_pending[user.chat_id] = []
            self._active_mic_enroll_chat_id = user.chat_id
            return (
                "🎙 <b>Реєстрація голосу (0/3)</b>\n"
                "Скажи <b>«Hey Lumen»</b> і <b>3 короткі фрази</b> (по 3–5 секунд) прямо в <b>розумну колонку (Voice PE)</b> — "
                "так я запам'ятаю твій голос саме з того мікрофона, через який ми спілкуємось!\n"
                "<i>(Або, якщо зручніше, можеш надіслати 3 голосові сюди в Telegram.)</i>\n"
                "Скасувати: <code>/voice cancel</code>."
            )
        if sub in ("cancel", "stop"):
            self._voice_enroll_pending.pop(user.chat_id, None)
            if self._active_mic_enroll_chat_id == user.chat_id:
                self._active_mic_enroll_chat_id = ""
            return "Ок, реєстрацію голосу скасовано."
        if sub in ("delete", "remove", "clear", "reset"):
            self._voice_enroll_pending.pop(user.chat_id, None)
            deleted = self.storage.delete_voice_profile(user.chat_id)
            return "🗑 Твій голосовий відбиток видалено." if deleted else "У тебе ще немає збереженого голосового відбитка."

        prof = self.storage.get_voice_profile(user.chat_id)
        mode = "log-only (тільки логування)" if self.voice_id_log_only else "активний (персоналізація)"
        lines = [
            "🎙 <b>Voice ID (розпізнавання по голосу)</b>",
            f"Режим: <code>{mode}</code>",
            f"Поріг схожості: <code>{self.voice_id_threshold:.2f}</code>",
            f"Твій профіль: {'✅ зареєстровано (' + str(prof['samples_count']) + ' зр.)' if prof else '— ще не додано'}",
        ]
        if user.is_admin:
            all_profs = self.storage.list_voice_profiles()
            if all_profs:
                lines.append("\n<b>Збережені голоси:</b>")
                for p in all_profs:
                    pu = self.users.get(p["chat_id"])
                    pname = pu.effective_name if pu else p["chat_id"]
                    lines.append(f"• {escape_html(pname)} (<code>{escape_html(p['chat_id'])}</code>) — {p['samples_count']} зр.")
        lines.append("\nКоманди: <code>/voice enroll</code> • <code>/voice delete</code> • <code>/voice cancel</code>")
        return "\n".join(lines)

    async def _record_voice_enroll_embedding(
        self,
        user: UserProfile | None,
        chat_id: str,
        emb: list[float],
        dur: float,
        source: str = "tg",
    ) -> None:
        if self.tg_bot is None:
            return
        target_samples = 3
        if not emb:
            await self.tg_bot.send_message(
                chat_id,
                f"Занадто коротке аудіо ({dur:.1f} с). Потрібно хоча б 1.5–2 секунди мовлення — скажи ще раз 🙂",
            )
            return
        samples = self._voice_enroll_pending.setdefault(chat_id, [])
        samples.append(emb)
        count = len(samples)
        src_label = "з мікрофона Voice PE" if source == "mic" else "з Telegram"
        if count < target_samples:
            await self.tg_bot.send_message(
                chat_id,
                f"✅ Прийнято зразок <b>{count}/{target_samples}</b> ({dur:.1f} с, {src_label}). Скажи ще {target_samples - count}.",
            )
            return
        avg = average_embeddings(samples)
        self._voice_enroll_pending.pop(chat_id, None)
        if self._active_mic_enroll_chat_id == chat_id:
            self._active_mic_enroll_chat_id = ""
        target_cid = user.chat_id if user else chat_id
        target_name = user.effective_name if user else chat_id
        self.storage.upsert_voice_profile(
            chat_id=target_cid,
            embedding=avg,
            samples_count=len(samples),
            model_name=VOICE_ID_MODEL_NAME,
        )
        print(
            f"LUMEN_VOICE_ID enrolled user={target_cid} name={target_name} samples={len(samples)} source={source}",
            flush=True,
        )
        mode_note = (
            "Зараз увімкнено режим <code>log-only</code> — буду записувати score у логи, щоб перевірити точність."
            if self.voice_id_log_only
            else "Тепер я впізнаватиму тебе біля розумної колонки!"
        )
        await self.tg_bot.send_message(
            chat_id,
            f"🎉 <b>Готово!</b> Я запам'ятав твій голос ({len(samples)} зразки, {src_label}, без збереження записів — лише компактний відбиток).\n{mode_note}",
        )

    async def _handle_voice_enroll_sample(
        self,
        user: UserProfile,
        chat_id: str,
        msg: dict[str, Any],
    ) -> None:
        assert self.tg_bot is not None
        await self.tg_bot.send_chat_action(chat_id, "typing")
        try:
            att = await self._extract_attachment(msg)
            if att is None:
                await self.tg_bot.send_message(chat_id, "Не вдалося завантажити голосове. Спробуй ще раз.")
                return
            _mime, raw = att
            emb, dur = await self.voice_id_engine.extract_embedding(raw)
            await self._record_voice_enroll_embedding(user, chat_id, emb, dur, source="tg")
        except Exception as exc:
            print(f"LUMEN_VOICE_ID enroll_err user={chat_id} err={exc}", flush=True)
            await self.tg_bot.send_message(
                chat_id,
                f"Не вдалося обробити голосове: <code>{escape_html(str(exc)[:180])}</code>",
            )

    async def _handle_tg_message(self, msg: dict[str, Any]) -> None:
        assert self.tg_bot is not None and self.brain is not None
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            print(f"LUMEN_BOT ignored_non_private chat_type={chat.get('type')} chat_id={chat.get('id')}", flush=True)
            return
        chat_id = str(chat.get("id") or "")
        from_user = msg.get("from") or {}
        tg_name = " ".join(x for x in (from_user.get("first_name"), from_user.get("last_name")) if x).strip()
        tg_username = str(from_user.get("username") or "").strip()
        text = str(msg.get("text") or msg.get("caption") or "").strip()

        user = self.users.get(chat_id)
        now_ts = int(time.time())

        # Check if admin is replying with a custom display_name for a pending approval
        if user and user.is_admin and user.is_approved and chat_id in self._awaiting_name and text and not text.startswith("/"):
            pending_ctx = self._awaiting_name.pop(chat_id)
            await self._finalize_approval(
                chat_id,
                pending_ctx.get("msg_id"),
                pending_ctx["target"],
                pending_ctx["template"],
                text[:60],
            )
            return

        # New / unknown user -> create pending + notify admin once (rate-limited)
        if user is None:
            user = self.users.create_pending(chat_id, tg_name=tg_name, tg_username=tg_username)
            await self.tg_bot.send_message(
                chat_id,
                "Привіт! Я надіслав запит на доступ адміністратору дому. Щойно тебе схвалять — я напишу.",
            )
            self._pending_reply_ts[chat_id] = now_ts
            recent_cards = self.users.count_recent_notified(now_ts - 3600)
            if recent_cards < MAX_AUTH_CARDS_PER_HOUR:
                self.users.mark_owner_notified(chat_id)
                uname = f" (@{escape_html(tg_username)})" if tg_username else ""
                preview = escape_html(text[:300]) if text else "(без тексту)"
                card = (
                    f"👤 <b>Новий запит на доступ до Люмена</b>\n"
                    f"Ім'я: {escape_html(tg_name or '—')}{uname}\n"
                    f"ID: <code>{escape_html(chat_id)}</code>\n"
                    f"Повідомлення: {preview}"
                )
                kb = {
                    "inline_keyboard": [
                        [
                            {"text": "✅ Як мешканця", "callback_data": f"lumen_auth:resident:{chat_id}"},
                            {"text": "👤 Як гостя", "callback_data": f"lumen_auth:guest:{chat_id}"},
                        ],
                        [{"text": "❌ Відхилити", "callback_data": f"lumen_auth:reject:{chat_id}"}],
                    ]
                }
                for adm in self.users.list_admins():
                    try:
                        await self.tg_bot.send_message(adm.chat_id, card, reply_markup=kb)
                    except Exception as exc:
                        print(f"LUMEN_AUTH notify_err admin={adm.chat_id} err={exc}", flush=True)
            else:
                print(f"LUMEN_AUTH rate_limited chat_id={chat_id} recent_cards={recent_cards}", flush=True)
            return

        if user.status == "pending":
            last_rep = self._pending_reply_ts.get(chat_id, 0)
            if now_ts - last_rep >= PENDING_REMINDER_COOLDOWN_SEC:
                self._pending_reply_ts[chat_id] = now_ts
                await self.tg_bot.send_message(chat_id, "Твій запит ще чекає підтвердження адміністратором.")
            return

        if not user.is_approved:
            print(f"LUMEN_AUTH ignored chat_id={chat_id} status={user.status}", flush=True)
            return

        # Auto-acknowledge any awaiting daily check-in when the user writes anything
        acked = self.storage.acknowledge_active_checkins(user.chat_id, next_daily_fire_ts)
        if acked:
            print(f"LUMEN_CHECKIN auto_ack user={user.chat_id} count={acked}", flush=True)

        # Approved user -> book upload (.epub/.fb2/.txt), commands, or Gemini chat
        doc = msg.get("document") if isinstance(msg.get("document"), dict) else None
        if doc and detect_book_format(str(doc.get("file_name") or "")):
            await self._handle_book_upload(user, chat_id, doc)
            return

        cmd_token = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        if cmd_token:
            cmd_reply = self._resolve_command(user, cmd_token, text)
            if cmd_reply is not None:
                reply_text, markup = cmd_reply
                await self.tg_bot.send_message(chat_id, reply_text, reply_markup=markup)
                return

        # Voice ID enrollment flow: intercept incoming Telegram voice/audio messages
        if chat_id in self._voice_enroll_pending and ("voice" in msg or "audio" in msg):
            await self._handle_voice_enroll_sample(user, chat_id, msg)
            return

        async with self._get_lock(user.chat_id):
            stop_typing = asyncio.Event()
            typing_task = asyncio.create_task(self._typing_loop(chat_id, stop_typing))
            try:
                attachment = await self._extract_attachment(msg)
                if not text and attachment is None:
                    return
                result = await self.brain.chat(user, text, attachment=attachment)
                if result.attachments:
                    for ph in result.attachments:
                        await self.tg_bot.send_photo(
                            chat_id,
                            ph.data,
                            caption=markdown_to_telegram_html(ph.caption) if ph.caption else "",
                            filename=ph.filename,
                        )
                if not result.announced_to_telegram and result.text:
                    await self.tg_bot.send_message(chat_id, markdown_to_telegram_html(result.text))
                print(f"LUMEN_BOT replied user={user.chat_id} len={len(result.text)} photos={len(result.attachments or [])}", flush=True)
            except Exception as exc:
                print(f"LUMEN_BOT chat_err user={user.chat_id} err={exc}", flush=True)
                await self.tg_bot.send_message(chat_id, f"Вибач, сталася помилка: {escape_html(str(exc)[:180])}")
            finally:
                stop_typing.set()
                typing_task.cancel()
                try:
                    await typing_task
                except (asyncio.CancelledError, Exception):
                    pass

    def _user_lang(self, user: UserProfile | None = None) -> str:
        if user is not None:
            pref = self.storage.get_fact(user.chat_id, "ui_language") if hasattr(self.storage, "get_fact") else None
            if pref:
                return normalize_lang(pref)
        return self.language

    def _resolve_command(
        self,
        user: UserProfile,
        cmd: str,
        full_text: str,
    ) -> tuple[str, dict[str, Any] | None] | None:
        lang = self._user_lang(user)
        if cmd in ("/reset", "/clear"):
            n = self.storage.clear_history(user.chat_id)
            return t("cmd.reset_done", lang, count=n), None
        if cmd in ("/lang", "/language"):
            toks = full_text.split(maxsplit=1)
            if len(toks) < 2:
                return t("cmd.lang_usage", lang), None
            new_lang = normalize_lang(toks[1])
            self.storage.set_fact(user.chat_id, "ui_language", new_lang)
            return t("cmd.lang_updated", new_lang, lang=new_lang), None
        if cmd == "/memory":
            parts = []
            if user.has_cap("household_memory"):
                hh = self.storage.list_facts(HOUSEHOLD_SCOPE)
                if hh:
                    parts.append(t("cmd.memory_home", lang) + "\n" + "\n".join(f"• {escape_html(f['key'])}: {escape_html(f['value'])}" for f in hh))
            personal = self.storage.list_facts(user.chat_id)
            if personal:
                parts.append(t("cmd.memory_personal", lang) + "\n" + "\n".join(f"• {escape_html(f['key'])}: {escape_html(f['value'])}" for f in personal))
            short = self.storage.list_facts(short_term_scope(user.chat_id))
            if short:
                parts.append(t("cmd.memory_short", lang) + "\n" + "\n".join(f"• {escape_html(f['key'])}: {escape_html(f['value'])}" for f in short))
            return ("\n\n".join(parts) if parts else t("cmd.memory_empty", lang)), None
        if cmd == "/profile":
            style_preview = user.style_instructions.strip() or t("cmd.profile_style_unset", lang)
            if len(style_preview) > 250:
                style_preview = style_preview[:250] + "…"
            return (
                f"{t('cmd.profile_name', lang, name=escape_html(user.effective_name))}\n"
                f"{t('cmd.profile_tz', lang, tz=escape_html(user.timezone))}\n"
                f"{t('cmd.profile_lang', lang, lang=escape_html(lang))}\n"
                f"{t('cmd.profile_style', lang, style=escape_html(style_preview))}",
                None,
            )
        if cmd == "/reminders":
            rows = self.storage.list_reminders_for_user(user.chat_id, include_sent=False)
            if not rows:
                return t("cmd.reminders_empty", lang), None
            lines = [t("cmd.reminders_header", lang)]
            for r in rows:
                t_user = self.users.get(r["target_chat_id"])
                tz = t_user.zoneinfo() if t_user else ZoneInfo(r.get("timezone") or "Europe/Kyiv")
                who = t_user.effective_name if t_user else r["target_chat_id"]
                rep = f" 🔁{escape_html(r['repeat_rule'])}" if r.get("repeat_rule") else ""
                ai_badge = " 🤖" if r.get("action_prompt") else ""
                spk_badge = " 🔊" if r.get("speak") else ""
                rc = int(r.get("run_count") or 0)
                cnt_badge = f" ×{rc}" if rc > 0 else ""
                exp_badge = f" до {format_local_ts(r['expires_at'], tz)[11:16]}" if r.get("expires_at") else ""
                lines.append(f"• #{r['id']}{ai_badge}{spk_badge} [{format_local_ts(r['fire_at'], tz)}]{rep}{exp_badge}{cnt_badge} ({escape_html(who)}): {escape_html(r['text'])}")
            return "\n".join(lines), None
        if cmd == "/books":
            return self._build_books_overview(user)
        if cmd == "/study":
            return self._build_study_overview(user)
        if cmd == "/voice":
            return self._handle_voice_command(user, full_text), None
        if cmd in ("/tts_voice", "/lumen_voice") and user.is_admin:
            toks = full_text.split(maxsplit=1)
            if len(toks) >= 2 and toks[1].strip():
                self._apply_tts_voice_live(toks[1].strip())
            return self._build_tts_voice_card()
        if user.is_admin:
            if cmd == "/users":
                return self._build_users_list()
            if cmd in ("/tokens", "/usage"):
                return self._build_token_usage_report(), None
            if cmd in ("/deny", "/allow"):
                toks = full_text.split(maxsplit=2)
                if len(toks) < 3:
                    return f"Формат: <code>{cmd} &lt;ім'я&gt; &lt;патерн або кімната&gt;</code>", None
                target = self.users.find_by_name(toks[1])
                if target is None:
                    return f"Мешканця «{escape_html(toks[1])}» не знайдено.", None
                pat = toks[2].strip()
                pats = list(target.denied_entities)
                if cmd == "/deny" and pat not in pats:
                    pats.append(pat)
                elif cmd == "/allow":
                    pats = [p for p in pats if p != pat]
                self.users.set_denied_entities(target.chat_id, pats)
                return f"Оновлено обмеження для <b>{escape_html(target.effective_name)}</b>: <code>{escape_html(', '.join(pats) or '—')}</code>", None
            if cmd == "/link":
                toks = full_text.split(maxsplit=2)
                if len(toks) < 3:
                    return "Формат: <code>/link &lt;ім'я&gt; person.olia</code>", None
                target = self.users.find_by_name(toks[1])
                if target is None:
                    return f"Мешканця «{escape_html(toks[1])}» не знайдено.", None
                self.users.set_person_entity(target.chat_id, toks[2].strip())
                return f"Прив'язано <b>{escape_html(target.effective_name)}</b> → <code>{escape_html(toks[2].strip())}</code>", None
        return None

    # --- Bedtime book reader (v2.5.0) ---

    def _effective_book_owner_id(self, user: UserProfile) -> str:
        """For household voice satellite queries, fall back to the owner's library if household has none."""
        if user.is_system and not self.storage.list_books(user.chat_id) and self.default_chat_id:
            return self.default_chat_id
        return user.chat_id

    def _resolve_book_for_user(self, user: UserProfile, book_id: int | None = None) -> dict[str, Any] | None:
        """Shared family library: everyone sees all uploaded books, each with their own personal bookmark."""
        viewer_id = self._effective_book_owner_id(user)
        if book_id is not None:
            return self.storage.get_book(int(book_id), viewer_chat_id=viewer_id)
        return self.storage.get_active_book(viewer_id, shared=True)

    @staticmethod
    def _load_book_text(book: dict[str, Any]) -> str:
        path = str(book.get("text_path") or "")
        if not path or not os.path.isfile(path):
            raise FileNotFoundError("Файл тексту книги не знайдено на диску.")
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()

    def _book_progress_line(self, book: dict[str, Any], lang: str | None = None) -> str:
        total = max(1, int(book.get("total_chars") or 1))
        cur = max(0, min(int(book.get("current_offset") or 0), total))
        pct = round(cur * 100 / total)
        cur_min = round(cur / CHARS_PER_MINUTE)
        tot_min = max(1, round(total / CHARS_PER_MINUTE))
        ch = find_chapter_for_offset(book.get("chapters") or [], cur)
        ch_txt = f" | {escape_html(ch['title'][:40])}" if ch and ch.get("title") else ""
        return f"{pct}% (~{cur_min}/{tot_min} {t('book.progress_min', lang or self.language)}){ch_txt}"

    def _book_next_chapter_num(self, book: dict[str, Any] | None) -> int:
        if not book:
            return 1
        chapters = book.get("chapters") or []
        cur = max(0, int(book.get("current_offset") or 0))
        if not chapters:
            return 1
        matched = 1
        for i, ch in enumerate(chapters):
            start = int(ch.get("offset") if ch.get("offset") is not None else (ch.get("start") or 0))
            if start <= cur:
                matched = i + 1
            else:
                break
        return matched

    def _book_controls_kb(
        self,
        user: UserProfile,
        book_id: int,
        include_delete: bool = False,
        chapter_num: int | None = None,
        total_chapters: int = 0,
    ) -> dict[str, Any]:
        lang = self._user_lang(user)
        if chapter_num is None or total_chapters == 0:
            try:
                viewer_id = self._effective_book_owner_id(user)
                book = self.storage.get_book(book_id, viewer_chat_id=viewer_id)
                if chapter_num is None:
                    chapter_num = self._book_next_chapter_num(book)
                if total_chapters == 0 and book:
                    total_chapters = len(book.get("chapters") or [])
            except Exception:
                if chapter_num is None:
                    chapter_num = 1
        rows: list[list[dict[str, str]]] = []
        play_row: list[dict[str, str]] = []
        if user.has_cap("ha_announce") or user.is_system:
            play_row.append({"text": t("book.btn_speaker", lang, chapter=chapter_num), "callback_data": f"lumen_book:speaker:{book_id}"})
        play_row.append({"text": t("book.btn_telegram", lang, chapter=chapter_num), "callback_data": f"lumen_book:telegram:{book_id}"})
        rows.append(play_row)
        if total_chapters > 1:
            prev_ch = max(1, chapter_num - 1)
            next_ch = min(total_chapters, chapter_num + 1)
            ch_lbl = f"Глава {chapter_num}/{total_chapters}" if lang == "uk" else f"Ch. {chapter_num}/{total_chapters}"
            rows.append([
                {"text": "◀️", "callback_data": f"lumen_book:ch:{book_id}:{prev_ch}"},
                {"text": ch_lbl, "callback_data": "lumen_book:noop"},
                {"text": "▶️", "callback_data": f"lumen_book:ch:{book_id}:{next_ch}"},
            ])
        else:
            step = int(DEFAULT_SESSION_MINUTES)
            step_lbl_back = f"◀️ −{step} хв" if lang == "uk" else f"◀️ −{step} min"
            step_lbl_fwd = f"+{step} хв ▶️" if lang == "uk" else f"+{step} min ▶️"
            rows.append([
                {"text": step_lbl_back, "callback_data": f"lumen_book:seek:{book_id}:-{step}"},
                {"text": step_lbl_fwd, "callback_data": f"lumen_book:seek:{book_id}:{step}"},
            ])
        if self.book_tts_url:
            mode = self._get_book_tts_mode(book_id)
            mode_label = "🎭 Студія" if mode == "studio" else "📖 Диктор"
            rows.append([{"text": mode_label, "callback_data": f"lumen_book:tts:{book_id}"}])
        util_row: list[dict[str, str]] = [{"text": t("book.btn_stop", lang), "callback_data": f"lumen_book:stop:{book_id}"}]
        if include_delete:
            util_row.append({"text": t("book.btn_delete", lang), "callback_data": f"lumen_book:delete:{book_id}"})
        rows.append(util_row)
        return {"inline_keyboard": rows}

    def _build_book_card(self, user: UserProfile, book: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        lang = self._user_lang(user)
        au = f"\n{escape_html(book['author'])}" if book.get("author") else ""
        chapters = book.get("chapters") or []
        text = (
            f"📖 <b>{escape_html(book['title'])}</b>{au}\n"
            f"{self._book_progress_line(book, lang=lang)}"
        )
        can_del = user.is_admin or str(book.get("owner_chat_id") or book["chat_id"]) == user.chat_id
        kb = self._book_controls_kb(
            user,
            int(book["id"]),
            include_delete=can_del,
            chapter_num=self._book_next_chapter_num(book),
            total_chapters=len(chapters),
        )
        kb["inline_keyboard"].append([{"text": t("book.btn_back_list", lang), "callback_data": "lumen_book:list"}])
        return text, kb

    def _build_books_overview(self, user: UserProfile) -> tuple[str, dict[str, Any] | None]:
        lang = self._user_lang(user)
        viewer_id = self._effective_book_owner_id(user)
        books = self.storage.list_books(viewer_id, shared=True)
        if not books:
            return t("book.empty", lang), None
        kb_rows: list[list[dict[str, str]]] = []
        for b in books[:15]:
            total = max(1, int(b.get("total_chars") or 1))
            cur = max(0, min(int(b.get("current_offset") or 0), total))
            pct = round(cur * 100 / total)
            short_title = str(b.get("title") or "").strip()
            if len(short_title) > 36:
                short_title = short_title[:35].rstrip() + "…"
            kb_rows.append([{"text": f"📖 {short_title} · {pct}%", "callback_data": f"lumen_book:open:{b['id']}"}])
        return t("book.header", lang), {"inline_keyboard": kb_rows}

    async def _handle_book_upload(self, user: UserProfile, chat_id: str, doc: dict[str, Any]) -> None:
        assert self.tg_bot is not None
        fname = str(doc.get("file_name") or "book.txt")
        file_id = str(doc.get("file_id") or "")
        if not file_id:
            return
        await self.tg_bot.send_chat_action(chat_id, "typing")
        try:
            raw = await self.tg_bot.download_file(file_id)
            parsed = parse_book(raw, fname)
            os.makedirs(BOOKS_DIR, exist_ok=True)
            book = self.storage.add_book(
                chat_id=user.chat_id,
                title=parsed.title,
                author=parsed.author,
                fmt=parsed.fmt,
                text_path="",
                total_chars=parsed.total_chars,
                chapters=parsed.chapters,
                preferred_output="speaker" if user.has_cap("ha_announce") else "telegram",
            )
            bid = int(book["id"])
            text_path = os.path.join(BOOKS_DIR, f"{bid}.txt")
            with open(text_path, "w", encoding="utf-8") as fh:
                fh.write(parsed.text)
            with self.storage._conn() as conn:
                conn.execute("UPDATE books SET text_path = ? WHERE id = ?", (text_path, bid))
            au_line = f"\n<b>Автор:</b> {escape_html(parsed.author)}" if parsed.author else ""
            ch_line = f"\n<b>Розділів:</b> {len(parsed.chapters)}" if parsed.chapters else ""
            msg = (
                f"📚 Додав книгу <b>{escape_html(parsed.title)}</b>{au_line}"
                f"\n<b>Формат:</b> {parsed.fmt.upper()} | ≈ {parsed.estimated_minutes} хв{ch_line}"
                "\n\nКуди читати? (по главах, максимум ~20 хв за раз)"
            )
            await self.tg_bot.send_message(
                chat_id,
                msg,
                reply_markup=self._book_controls_kb(user, bid, include_delete=True),
            )
            print(f"LUMEN_BOOK uploaded id={bid} user={user.chat_id} fmt={parsed.fmt} chars={parsed.total_chars}", flush=True)
        except Exception as exc:
            print(f"LUMEN_BOOK upload_err user={user.chat_id} file={fname} err={exc}", flush=True)
            await self.tg_bot.send_message(chat_id, f"Не вдалося відкрити книгу: {escape_html(str(exc)[:220])}")

    async def _stop_book_session(self, session_key: str, stop_speaker: bool = True) -> bool:
        ev = self._book_stop_events.pop(session_key, None)
        task = self._book_tasks.pop(session_key, None)
        was_active = False
        if ev is not None:
            ev.set()
            was_active = True
        if task is not None and not task.done():
            task.cancel()
            was_active = True
        if stop_speaker and self.ha is not None:
            try:
                await self.ha.rest(
                    "POST",
                    "/services/media_player/media_stop",
                    {"entity_id": self.speaker_entity},
                    timeout=8,
                )
            except Exception:
                pass
        return was_active

    async def _start_book_session(
        self,
        user: UserProfile,
        notify_chat_id: str,
        book: dict[str, Any],
        output_mode: str,
        minutes: int = DEFAULT_SESSION_MINUTES,
        chapters_count: int = 1,
    ) -> dict[str, Any]:
        mode = output_mode if output_mode in ("speaker", "telegram") else "telegram"
        if mode == "speaker" and not (user.has_cap("ha_announce") or user.is_system):
            mode = "telegram"
        bid = int(book["id"])
        viewer_id = self._effective_book_owner_id(user)
        self.storage.update_book_progress(bid, int(book["current_offset"]), save_prev=False, preferred_output=mode, viewer_chat_id=viewer_id)
        if int(book["current_offset"]) >= int(book["total_chars"]):
            return {"ok": False, "error": "Книга вже дочитана до кінця. Скажи «спочатку», якщо хочеш перечитати."}

        ch_cnt = max(1, min(int(chapters_count or 1), 3))
        key = "speaker" if mode == "speaker" else f"tg:{notify_chat_id}"
        await self._stop_book_session(key, stop_speaker=(mode == "speaker"))
        stop_ev = asyncio.Event()
        self._book_stop_events[key] = stop_ev
        if mode == "speaker":
            task = asyncio.create_task(self._run_speaker_session(user, notify_chat_id, bid, max(1, min(int(minutes), 90)), stop_ev, chapters_count=ch_cnt))
        else:
            task = asyncio.create_task(self._run_telegram_audio_session(user, notify_chat_id, bid, max(1, min(int(minutes), 45)), stop_ev, chapters_count=ch_cnt))
        self._book_tasks[key] = task

        def _cleanup_task(_t: asyncio.Task[Any]) -> None:
            if self._book_tasks.get(key) is _t:
                self._book_tasks.pop(key, None)
            if self._book_stop_events.get(key) is stop_ev:
                self._book_stop_events.pop(key, None)

        task.add_done_callback(_cleanup_task)
        return {
            "ok": True,
            "book_id": bid,
            "title": book["title"],
            "output": mode,
            "chapters_count": ch_cnt,
            "minutes": int(minutes),
        }

    def _prune_tts_media(self, max_age_sec: int = 7200) -> None:
        if not os.path.isdir(TTS_MEDIA_DIR):
            return
        now = time.time()
        for fname in os.listdir(TTS_MEDIA_DIR):
            if not fname.endswith((".wav", ".mp3")) or fname.startswith("book_") or fname.startswith("phrase_"):
                # Keep generated audiobook chapter & cached announcement MP3s permanently
                continue
            fpath = os.path.join(TTS_MEDIA_DIR, fname)
            try:
                if os.path.isfile(fpath) and os.path.getmtime(fpath) < (now - max_age_sec):
                    os.remove(fpath)
            except OSError:
                pass

    async def _pin_latest_book_audio(self, chat_id: str | int, msg_res: Any) -> None:
        if not self.tg_bot or not isinstance(msg_res, dict):
            return
        new_mid = msg_res.get("message_id")
        if not new_mid:
            return
        kv_key = f"pinned_book_msg:{chat_id}"
        old_raw = ""
        try:
            old_raw = str(self.storage.get_kv(kv_key, "") or "").strip()
        except Exception:
            old_raw = ""
        if old_raw.isdigit() and int(old_raw) != int(new_mid):
            await self.tg_bot.unpin_chat_message(chat_id, int(old_raw))
        if await self.tg_bot.pin_chat_message(chat_id, int(new_mid), disable_notification=True):
            try:
                self.storage.set_kv(kv_key, str(int(new_mid)))
            except Exception:
                pass

    def _get_book_tts_mode(self, book_id: int) -> str:
        if not self.book_tts_url:
            return "studio"
        try:
            val = str(self.storage.get_kv(f"book_tts_mode:{int(book_id)}", "studio") or "studio").strip().lower()
        except Exception:
            val = "studio"
        return "narrator" if val == "narrator" else "studio"

    def _toggle_book_tts_mode(self, book_id: int) -> str:
        new_mode = "narrator" if self._get_book_tts_mode(book_id) == "studio" else "studio"
        try:
            self.storage.set_kv(f"book_tts_mode:{int(book_id)}", new_mode)
        except Exception:
            pass
        return new_mode

    def _book_cache_filename(self, book_id: int, start_off: int, end_off: int) -> str:
        mode = self._get_book_tts_mode(book_id)
        if mode == "narrator":
            safe_voice = re.sub(r"[^\w\-]+", "", self.book_tts_voice) or "narrator"
            return f"book_{int(book_id)}_{int(start_off)}_{int(end_off)}_narrator_{safe_voice}.mp3"
        safe_voice = re.sub(r"[^\w\-]+", "", self.tts_voice) or "default"
        return f"book_{int(book_id)}_{int(start_off)}_{int(end_off)}_{safe_voice}.mp3"

    async def _ensure_local_tts_ready(self) -> None:
        assert self.session is not None
        health_url = f"{self.book_tts_url}/health"
        try:
            async with self.session.get(health_url, timeout=aiohttp.ClientTimeout(total=3)) as resp:
                if resp.status == 200:
                    return
        except Exception:
            pass
        if not self.book_tts_wake_entity or self.ha is None:
            raise RuntimeError(f"Локальний TTS ({self.book_tts_url}) недоступний.")
        print(f"LUMEN_BOOK local_tts waking={self.book_tts_wake_entity}", flush=True)
        try:
            domain = self.book_tts_wake_entity.split(".", 1)[0]
            action = "press" if domain == "button" else "turn_on"
            await self.ha.rest("POST", f"/services/{domain}/{action}", {"entity_id": self.book_tts_wake_entity}, timeout=10)
        except Exception as exc:
            print(f"LUMEN_BOOK wake_err={exc}", flush=True)
        for _ in range(18):
            await asyncio.sleep(2.5)
            try:
                async with self.session.get(health_url, timeout=aiohttp.ClientTimeout(total=3)) as resp:
                    if resp.status == 200:
                        return
            except Exception:
                continue
        raise RuntimeError(f"Локальний TTS не прокинувся за 45 с ({self.book_tts_url}).")

    async def _synth_chunk_local_tts(self, text: str) -> tuple[bytes, int]:
        assert self.session is not None
        from .book_reader import extract_pcm_from_wav_or_raw
        async with self.session.post(
            f"{self.book_tts_url}/tts",
            json={"text": text, "voice": self.book_tts_voice},
            timeout=aiohttp.ClientTimeout(total=120),
        ) as resp:
            if resp.status != 200:
                err = await resp.text()
                raise RuntimeError(f"Local TTS HTTP {resp.status}: {err[:180]}")
            sr = int(resp.headers.get("X-Sample-Rate") or "24000")
            raw_wav = await resp.read()
        pcm, parsed_sr = extract_pcm_from_wav_or_raw(raw_wav)
        return pcm, parsed_sr or sr

    async def _synthesize_to_media_source(
        self,
        text: str,
        style_hint: str = "",
        chat_id: str = "",
        voice: str = "",
        cache_key: str = "",
    ) -> tuple[str, str]:
        """Generate TTS audio and return (media_content_id, media_content_type) for HA Cast speaker."""
        assert self.ha is not None and self.brain is not None
        use_voice = str(voice or self.tts_voice or "Milo").strip()
        if self.tts_provider == "gemini" and os.path.isdir("/media"):
            os.makedirs(TTS_MEDIA_DIR, exist_ok=True)
            if cache_key:
                cfname = phrase_cache_filename(cache_key, text, use_voice, self.tts_model)
                cpath = os.path.join(TTS_MEDIA_DIR, cfname)
                if os.path.isfile(cpath) and os.path.getsize(cpath) > 256:
                    return f"media-source://media_source/local/lumen_tts/{cfname}", "audio/mpeg"
            pcm, sample_rate = await self.brain.synthesize_tts_pcm(
                text,
                voice=use_voice,
                style_hint=style_hint,
                timeout=60,
                chat_id=chat_id or HOUSEHOLD_CHAT_ID,
            )
            smooth_pcm = fade_pcm_edges(pcm, sample_rate=sample_rate, fade_ms=25)
            self._prune_tts_media()
            try:
                audio_bytes = pcm_to_mp3(smooth_pcm, sample_rate=sample_rate, bitrate="48k", normalize=True)
                ext, ctype = "mp3", "audio/mpeg"
            except Exception as exc:
                print(f"LUMEN_TTS speaker_ffmpeg_fallback_wav err={exc}", flush=True)
                audio_bytes = pcm_to_wav(smooth_pcm, sample_rate=sample_rate)
                ext, ctype = "wav", "audio/wav"
            if cache_key and ext == "mp3":
                fname = phrase_cache_filename(cache_key, text, use_voice, self.tts_model)
            else:
                fname = f"lumen_{int(time.time() * 1000)}_{os.getpid()}.{ext}"
            fpath = os.path.join(TTS_MEDIA_DIR, fname)
            with open(fpath, "wb") as fh:
                fh.write(audio_bytes)
            return f"media-source://media_source/local/lumen_tts/{fname}", ctype

        tts_info = await self.ha.get_tts_url(text, engine_id=self.book_tts_engine, cache=False, timeout=40)
        media_url = tts_info.get("url") or ""
        if not media_url:
            raise RuntimeError("HA TTS не повернув URL для колонки.")
        return media_url, "audio/mpeg"

    async def _apply_speaker_tts_volume(self) -> float | None:
        """Apply HA tts_volume_day / tts_volume_night (matching Talk-2) and return previous speaker volume."""
        assert self.ha is not None
        try:
            _sp_state, sp_attrs = await self.ha.get_entity_attrs(self.speaker_entity)
            raw_prev = sp_attrs.get("volume_level")
            prev_vol = float(raw_prev) if isinstance(raw_prev, (int, float)) else None
            sleeping = await self.ha.get_entity_state("input_boolean.sleeping")
            helper_eid = "input_number.tts_volume_night" if sleeping == "on" else "input_number.tts_volume_day"
            raw_target = await self.ha.get_entity_state(helper_eid)
            target_vol = float(raw_target)
            if prev_vol is None or abs(prev_vol - target_vol) >= 0.02:
                await self.ha.set_media_volume(self.speaker_entity, target_vol)
                print(f"LUMEN_TTS volume_set speaker={self.speaker_entity} prev={prev_vol} target={target_vol}", flush=True)
            return prev_vol
        except Exception as exc:
            print(f"LUMEN_TTS volume_set_err={exc}", flush=True)
            return None

    async def _restore_speaker_volume(self, prev_volume: float | None) -> None:
        if prev_volume is None or self.ha is None:
            return
        try:
            await self.ha.set_media_volume(self.speaker_entity, prev_volume)
            print(f"LUMEN_TTS volume_restored speaker={self.speaker_entity} vol={round(prev_volume, 2)}", flush=True)
        except Exception as exc:
            print(f"LUMEN_TTS volume_restore_err={exc}", flush=True)

    async def _get_or_create_chapter_mp3(
        self,
        book: dict[str, Any],
        slice_text: str,
        start_off: int,
        end_off: int,
        stop_ev: asyncio.Event,
        chat_id: str = "",
    ) -> tuple[str, bytes, int, str, str, bool]:
        """Unified cache-first generator for a book chapter (Gemini Enzo -> single MP3 in /media/lumen_tts/).
        Returns (cache_name, audio_bytes, duration_sec, ext, content_type, cache_hit).
        """
        assert self.brain is not None
        book_id = int(book["id"])
        cache_name = self._book_cache_filename(book_id, start_off, end_off)
        cache_path = os.path.join(TTS_MEDIA_DIR, cache_name)
        est_sec = max(5, round(len(slice_text) / CHARS_PER_MINUTE * 60))
        if os.path.isfile(cache_path) and os.path.getsize(cache_path) > 1024:
            with open(cache_path, "rb") as fh:
                data = fh.read()
            return cache_name, data, est_sec, "mp3", "audio/mpeg", True

        mode = self._get_book_tts_mode(book_id)
        use_local = (mode == "narrator" and bool(self.book_tts_url))
        if use_local:
            await self._ensure_local_tts_ready()
        chunks = split_tts_chunks(slice_text)
        pcm_parts: list[bytes] = []
        sample_rate = 24000
        for ch in chunks:
            if stop_ev.is_set():
                return cache_name, b"", 0, "mp3", "audio/mpeg", False
            if use_local:
                pcm_chunk, sr = await self._synth_chunk_local_tts(ch)
            else:
                b_tok = TOKEN_CATEGORY.set("books")
                try:
                    pcm_chunk, sr = await self.brain.synthesize_tts_pcm(ch, voice=self.tts_voice, timeout=60, chat_id=chat_id)
                finally:
                    TOKEN_CATEGORY.reset(b_tok)
            sample_rate = sr or sample_rate
            if pcm_chunk:
                pcm_parts.append(pcm_chunk)
        if not pcm_parts or stop_ev.is_set():
            return cache_name, b"", 0, "mp3", "audio/mpeg", False

        pcm_raw = join_pcm_chunks(pcm_parts, sample_rate=sample_rate, pause_ms=220, fade_ms=25)
        dur_sec = max(5, round(len(pcm_raw) / (sample_rate * 2)))
        try:
            audio_bytes = pcm_to_mp3(pcm_raw, sample_rate=sample_rate, bitrate="48k", normalize=True)
            ext, ctype = "mp3", "audio/mpeg"
            if os.path.isdir("/media"):
                os.makedirs(TTS_MEDIA_DIR, exist_ok=True)
                self._prune_tts_media()
                with open(cache_path, "wb") as fh:
                    fh.write(audio_bytes)
        except Exception as exc:
            print(f"LUMEN_BOOK ffmpeg_fallback_wav err={exc}", flush=True)
            audio_bytes = pcm_to_wav(pcm_raw, sample_rate=sample_rate)
            ext, ctype = "wav", "audio/wav"
        return cache_name, audio_bytes, dur_sec, ext, ctype, False

    async def _run_speaker_session(
        self,
        user: UserProfile,
        notify_chat_id: str,
        book_id: int,
        minutes: int,
        stop_ev: asyncio.Event,
        chapters_count: int = 1,
    ) -> None:
        assert self.ha is not None
        prev_vol: float | None = None
        viewer_id = self._effective_book_owner_id(user)
        try:
            book = self.storage.get_book(book_id, viewer_chat_id=viewer_id)
            if not book:
                return
            full_text = self._load_book_text(book)
            start_off = int(book["current_offset"])
            slice_text, end_off, ch_label = slice_by_chapter(
                full_text, book.get("chapters") or [], start_off, max_minutes=minutes, chapters_count=chapters_count
            )
            if not slice_text.strip():
                return

            # Unified Gemini cache-first path: generate & save MP3 once, then play on speaker
            if self.tts_provider == "gemini" and self.brain is not None and os.path.isdir("/media"):
                cache_name, audio_bytes, _dur_sec, ext, ctype, hit = await self._get_or_create_chapter_mp3(
                    book, slice_text, start_off, end_off, stop_ev, chat_id=user.chat_id
                )
                if not audio_bytes or stop_ev.is_set():
                    return
                if hit:
                    print(f"LUMEN_BOOK cache_hit target=speaker file={cache_name} bytes={len(audio_bytes)}", flush=True)
                    play_name = cache_name
                else:
                    if ext == "mp3":
                        play_name = cache_name
                    else:
                        os.makedirs(TTS_MEDIA_DIR, exist_ok=True)
                        play_name = f"lumen_{int(time.time() * 1000)}_{os.getpid()}.{ext}"
                        with open(os.path.join(TTS_MEDIA_DIR, play_name), "wb") as fh:
                            fh.write(audio_bytes)
                    print(f"LUMEN_BOOK cached_and_play target=speaker file={play_name} bytes={len(audio_bytes)} chars={len(slice_text)}", flush=True)

                prev_vol = await self._apply_speaker_tts_volume()
                await self.ha.play_media_url(
                    self.speaker_entity,
                    f"media-source://media_source/local/lumen_tts/{play_name}",
                    media_type=ctype,
                )
                # Always send a copy of the chapter MP3 to Telegram so the user can resume/rewind anytime
                if self.tg_bot and notify_chat_id and len(audio_bytes) <= 48 * 1024 * 1024:
                    try:
                        safe_name = re.sub(r"[^\w\-]+", "_", book["title"])[:40].strip("_") or f"book_{book_id}"
                        audio_title = f"{book['title'][:55]}" + (f" — {ch_label[:40]}" if ch_label else "")
                        ch_note = f" ({escape_html(ch_label)})" if ch_label else ""
                        tg_copy_note = t('book.speaker_tg_copy', self.language)
                        caption_txt = f"🎧 <b>{escape_html(book['title'])}</b>{ch_note}" + (f"\n{tg_copy_note}" if tg_copy_note else "")
                        sent = await self.tg_bot.send_audio(
                            notify_chat_id,
                            audio_bytes,
                            filename=f"{safe_name}.{ext}",
                            title=audio_title,
                            performer=book.get("author") or f"Lumen ({self.tts_voice})",
                            duration=_dur_sec,
                            caption=caption_txt,
                            content_type=ctype,
                        )
                        await self._pin_latest_book_audio(notify_chat_id, sent)
                        print(f"LUMEN_BOOK speaker_tg_copy id={book_id} file={play_name} bytes={len(audio_bytes)}", flush=True)
                    except Exception as exc:
                        print(f"LUMEN_BOOK speaker_tg_copy_err={exc}", flush=True)
                started = False
                for _ in range(25):
                    if stop_ev.is_set():
                        break
                    await asyncio.sleep(0.5)
                    if await self.ha.get_entity_state(self.speaker_entity) in ("playing", "buffering"):
                        started = True
                        break
                waited = 0.0
                if started and not stop_ev.is_set():
                    while waited < 3000.0 and not stop_ev.is_set():
                        await asyncio.sleep(1.5)
                        waited += 1.5
                        if await self.ha.get_entity_state(self.speaker_entity) not in ("playing", "buffering"):
                            break
                if not stop_ev.is_set():
                    updated = self.storage.update_book_progress(book_id, end_off, save_prev=False, viewer_chat_id=viewer_id)
                    if self.tg_bot and notify_chat_id and updated:
                        done = int(updated["current_offset"]) >= int(updated["total_chars"])
                        if done:
                            await self.tg_bot.send_message(
                                notify_chat_id,
                                f"🏁 Книга <b>{escape_html(updated['title'])}</b> дочитана до кінця!",
                            )
                        else:
                            ch_info_txt = f" ({escape_html(ch_label)})" if ch_label else ""
                            await self.tg_bot.send_message(
                                notify_chat_id,
                                f"⏸ Зупинився після частини{ch_info_txt}: <b>{escape_html(updated['title'])}</b>\n{self._book_progress_line(updated)}\n\nПродовжувати?",
                                reply_markup=self._book_controls_kb(user, book_id),
                            )
                return

            chunks = split_tts_chunks(slice_text)
            if not chunks:
                return
            prev_vol = await self._apply_speaker_tts_volume()

            # Track exact end offset of each chunk for reliable mid-session resume
            chunk_ends: list[int] = []
            cursor = start_off
            for ch in chunks:
                found = full_text.find(ch, cursor)
                if found != -1:
                    cursor = found + len(ch)
                else:
                    cursor = min(end_off, cursor + len(ch))
                chunk_ends.append(cursor)

            # Pre-generate chunk 0
            next_tts_task: asyncio.Task[tuple[str, str]] | None = asyncio.create_task(
                self._synthesize_to_media_source(chunks[0])
            )
            completed_all = True
            for idx, _chunk_text in enumerate(chunks):
                if stop_ev.is_set():
                    completed_all = False
                    if next_tts_task:
                        next_tts_task.cancel()
                    break
                assert next_tts_task is not None
                media_url, media_type = await next_tts_task
                # Pre-generate next chunk while current plays
                if idx + 1 < len(chunks) and not stop_ev.is_set():
                    next_tts_task = asyncio.create_task(
                        self._synthesize_to_media_source(chunks[idx + 1])
                    )
                else:
                    next_tts_task = None

                await self.ha.play_media_url(self.speaker_entity, media_url, media_type=media_type)

                # Wait for playback to start
                started = False
                for _ in range(25):
                    if stop_ev.is_set():
                        break
                    await asyncio.sleep(0.5)
                    st = await self.ha.get_entity_state(self.speaker_entity)
                    if st in ("playing", "buffering"):
                        started = True
                        break
                if stop_ev.is_set():
                    completed_all = False
                    if next_tts_task:
                        next_tts_task.cancel()
                    break
                # Wait until playback finishes (max 6 min per chunk)
                waited = 0.0
                if started:
                    while waited < 360.0 and not stop_ev.is_set():
                        await asyncio.sleep(1.5)
                        waited += 1.5
                        st = await self.ha.get_entity_state(self.speaker_entity)
                        if st not in ("playing", "buffering"):
                            break
                if stop_ev.is_set():
                    completed_all = False
                    if next_tts_task:
                        next_tts_task.cancel()
                    break
                self.storage.update_book_progress(book_id, chunk_ends[idx], save_prev=False, viewer_chat_id=viewer_id)

            if completed_all:
                updated = self.storage.update_book_progress(book_id, end_off, save_prev=False, viewer_chat_id=viewer_id)
                if self.tg_bot and notify_chat_id and updated:
                    done = int(updated["current_offset"]) >= int(updated["total_chars"])
                    if done:
                        await self.tg_bot.send_message(
                            notify_chat_id,
                            f"🏁 Книга <b>{escape_html(updated['title'])}</b> дочитана до кінця!",
                        )
                    else:
                        ch_info_txt = f" ({escape_html(ch_label)})" if ch_label else ""
                        await self.tg_bot.send_message(
                            notify_chat_id,
                            f"⏸ Зупинився після частини{ch_info_txt}: <b>{escape_html(updated['title'])}</b>\n{self._book_progress_line(updated)}\n\nПродовжувати?",
                            reply_markup=self._book_controls_kb(user, book_id),
                        )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"LUMEN_BOOK speaker_err book={book_id} err={exc}", flush=True)
            if self.tg_bot and notify_chat_id:
                await self.tg_bot.send_message(
                    notify_chat_id,
                    f"Помилка читання на колонці: {escape_html(str(exc)[:200])}",
                )
        finally:
            await self._restore_speaker_volume(prev_vol)

    async def _run_telegram_audio_session(
        self,
        user: UserProfile,
        notify_chat_id: str,
        book_id: int,
        minutes: int,
        stop_ev: asyncio.Event,
        chapters_count: int = 1,
    ) -> None:
        assert self.ha is not None and self.tg_bot is not None
        viewer_id = self._effective_book_owner_id(user)
        try:
            book = self.storage.get_book(book_id, viewer_chat_id=viewer_id)
            if not book:
                return
            full_text = self._load_book_text(book)
            start_off = int(book["current_offset"])
            slice_text, end_off, ch_label = slice_by_chapter(
                full_text, book.get("chapters") or [], start_off, max_minutes=minutes, chapters_count=chapters_count
            )
            chunks = split_tts_chunks(slice_text)
            if not chunks:
                return
            await self.tg_bot.send_chat_action(notify_chat_id, "upload_voice")
            use_gemini = (self.tts_provider == "gemini" and self.brain is not None)
            safe_name = re.sub(r"[^\w\-]+", "_", book["title"])[:40].strip("_") or f"book_{book_id}"

            if use_gemini:
                assert self.brain is not None
                cache_name, audio_bytes, dur_sec, ext, ctype, hit = await self._get_or_create_chapter_mp3(
                    book, slice_text, start_off, end_off, stop_ev, chat_id=user.chat_id
                )
                if not audio_bytes or stop_ev.is_set():
                    return
                if hit:
                    print(f"LUMEN_BOOK cache_hit target=telegram file={cache_name} bytes={len(audio_bytes)}", flush=True)

                updated = self.storage.update_book_progress(book_id, end_off, save_prev=False, viewer_chat_id=viewer_id) or book
                audio_title = f"{updated['title'][:55]}" + (f" — {ch_label[:40]}" if ch_label else "")
                done = int(updated["current_offset"]) >= int(updated["total_chars"])
                caption = (
                    f"🏁 <b>{escape_html(updated['title'])}</b> — це фінал книги!"
                    if done
                    else f"🎧 <b>{escape_html(updated['title'])}</b>\n{self._book_progress_line(updated)}"
                )
                kb = None if done else self._book_controls_kb(user, book_id)
                sent = await self.tg_bot.send_audio(
                    notify_chat_id,
                    audio_bytes,
                    filename=f"{safe_name}.{ext}",
                    title=audio_title,
                    performer=updated.get("author") or f"Lumen ({self.tts_voice})",
                    duration=dur_sec,
                    caption=caption,
                    reply_markup=kb,
                    content_type=ctype,
                )
                await self._pin_latest_book_audio(notify_chat_id, sent)
                print(f"LUMEN_BOOK sent_audio id={book_id} provider=gemini voice={self.tts_voice} fmt={ext} bytes={len(audio_bytes)} chars={len(slice_text)}", flush=True)
                return

            mp3_parts: list[bytes] = []
            for ch in chunks:
                if stop_ev.is_set():
                    return
                tts_info = await self.ha.get_tts_url(ch, engine_id=self.book_tts_engine, cache=False, timeout=40)
                part = await self.ha.download_tts_bytes(tts_info["path"], timeout=60)
                if part:
                    mp3_parts.append(part)
            if not mp3_parts or stop_ev.is_set():
                return
            combined = concat_mp3_chunks(mp3_parts)
            updated = self.storage.update_book_progress(book_id, end_off, save_prev=False, viewer_chat_id=viewer_id) or book
            ch_info = find_chapter_for_offset(updated.get("chapters") or [], start_off)
            ch_label = ch_info["title"][:40] if ch_info and ch_info.get("title") else ""
            est_sec = max(10, round(len(slice_text) / CHARS_PER_MINUTE * 60))
            audio_title = f"{updated['title'][:60]}" + (f" ({ch_label})" if ch_label else "")
            done = int(updated["current_offset"]) >= int(updated["total_chars"])
            caption = (
                f"🏁 <b>{escape_html(updated['title'])}</b> — це фінал книги!"
                if done
                else f"🎧 <b>{escape_html(updated['title'])}</b>\n{self._book_progress_line(updated)}"
            )
            kb = None if done else self._book_controls_kb(user, book_id)
            await self.tg_bot.send_audio(
                notify_chat_id,
                combined,
                filename=f"{safe_name}.mp3",
                title=audio_title,
                performer=updated.get("author") or "Lumen",
                duration=est_sec,
                caption=caption,
                reply_markup=kb,
            )
            print(f"LUMEN_BOOK sent_audio id={book_id} provider=ha_cloud bytes={len(combined)} chars={len(slice_text)}", flush=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"LUMEN_BOOK tg_audio_err book={book_id} err={exc}", flush=True)
            await self.tg_bot.send_message(
                notify_chat_id,
                f"Не вдалося згенерувати аудіо: {escape_html(str(exc)[:200])}",
            )

    async def _handle_book_callback(
        self,
        cb_id: str,
        from_id: str,
        chat_id: str,
        msg_id: int | None,
        data: str,
    ) -> None:
        assert self.tg_bot is not None
        user = self.users.get(from_id)
        if not user or not user.is_approved:
            await self.tg_bot.answer_callback_query(cb_id, "Недоступно")
            return
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "noop":
            await self.tg_bot.answer_callback_query(cb_id)
            return
        if action == "list":
            txt, kb = self._build_books_overview(user)
            await self.tg_bot.answer_callback_query(cb_id)
            if msg_id:
                await self.tg_bot.edit_message_text(chat_id, msg_id, txt, reply_markup=kb)
            return
        try:
            bid = int(parts[2])
        except (IndexError, ValueError):
            await self.tg_bot.answer_callback_query(cb_id, "Некоректний ID")
            return
        book = self._resolve_book_for_user(user, bid)
        if not book:
            await self.tg_bot.answer_callback_query(cb_id, "Книгу не знайдено")
            return

        if action == "open":
            txt, kb = self._build_book_card(user, book)
            await self.tg_bot.answer_callback_query(cb_id)
            if msg_id:
                await self.tg_bot.edit_message_text(chat_id, msg_id, txt, reply_markup=kb)
            return

        if action == "tts":
            new_mode = self._toggle_book_tts_mode(bid)
            label = "🎭 Студія" if new_mode == "studio" else "📖 Диктор"
            txt, kb = self._build_book_card(user, book)
            await self.tg_bot.answer_callback_query(cb_id, f"Режим: {label}")
            if msg_id:
                await self.tg_bot.edit_message_text(chat_id, msg_id, txt, reply_markup=kb)
            return

        if action == "seek":
            try:
                delta_min = int(parts[3])
            except (IndexError, ValueError):
                await self.tg_bot.answer_callback_query(cb_id, "Некоректне зміщення")
                return
            cur_off = max(0, int(book.get("current_offset") or 0))
            total_len = max(0, int(book.get("total_chars") or 0))
            new_off = max(0, cur_off + delta_min * CHARS_PER_MINUTE)
            if total_len > 0:
                new_off = min(total_len - 1, new_off)
            viewer_id = self._effective_book_owner_id(user)
            updated = self.storage.update_book_progress(bid, new_off, save_prev=True, viewer_chat_id=viewer_id) or book
            txt, kb = self._build_book_card(user, updated)
            sign = f"+{delta_min}" if delta_min > 0 else str(delta_min)
            await self.tg_bot.answer_callback_query(cb_id, f"{sign} хв")
            if msg_id:
                await self.tg_bot.edit_message_text(chat_id, msg_id, txt, reply_markup=kb)
            return

        if action == "ch":
            chapters = book.get("chapters") or []
            if not chapters:
                await self.tg_bot.answer_callback_query(cb_id, "Немає списку глав")
                return
            try:
                target_num = max(1, min(len(chapters), int(parts[3])))
            except (IndexError, ValueError):
                await self.tg_bot.answer_callback_query(cb_id, "Некоректний номер глави")
                return
            target_ch = chapters[target_num - 1]
            target_off = max(0, int(target_ch.get("offset") if target_ch.get("offset") is not None else (target_ch.get("start") or 0)))
            viewer_id = self._effective_book_owner_id(user)
            updated = self.storage.update_book_progress(bid, target_off, save_prev=True, viewer_chat_id=viewer_id) or book
            txt, kb = self._build_book_card(user, updated)
            await self.tg_bot.answer_callback_query(cb_id, f"Глава {target_num}/{len(chapters)}")
            if msg_id:
                await self.tg_bot.edit_message_text(chat_id, msg_id, txt, reply_markup=kb)
            return

        if action == "speaker":
            chapters = book.get("chapters") or []
            pos_label = (
                f"глава {self._book_next_chapter_num(book)}"
                if len(chapters) > 1
                else f"~{round(int(book.get('current_offset') or 0) / CHARS_PER_MINUTE)} хв"
            )
            res = await self._start_book_session(user, chat_id, book, "speaker", DEFAULT_SESSION_MINUTES)
            if not res.get("ok"):
                await self.tg_bot.answer_callback_query(cb_id, str(res.get("error") or "Помилка")[:180])
                return
            await self.tg_bot.answer_callback_query(cb_id, "Запускаю на колонці")
            await self.tg_bot.send_message(chat_id, f"🔊 Читаю <b>{escape_html(book['title'])}</b> на колонці ({pos_label}).")
            return
        if action == "telegram":
            chapters = book.get("chapters") or []
            pos_label = (
                f"глава {self._book_next_chapter_num(book)}"
                if len(chapters) > 1
                else f"~{round(int(book.get('current_offset') or 0) / CHARS_PER_MINUTE)} хв"
            )
            res = await self._start_book_session(user, chat_id, book, "telegram", DEFAULT_SESSION_MINUTES)
            if not res.get("ok"):
                await self.tg_bot.answer_callback_query(cb_id, str(res.get("error") or "Помилка")[:180])
                return
            await self.tg_bot.answer_callback_query(cb_id, "Готую MP3...")
            await self.tg_bot.send_message(chat_id, f"🎧 Генерую MP3 для <b>{escape_html(book['title'])}</b> ({pos_label}). За хвилину пришлю!")
            return
        if action == "stop":
            stopped_s = await self._stop_book_session("speaker", stop_speaker=True)
            stopped_t = await self._stop_book_session(f"tg:{chat_id}", stop_speaker=False)
            await self.tg_bot.answer_callback_query(cb_id, "Зупинено" if (stopped_s or stopped_t) else "Нічого не грає")
            return
        if action == "delete":
            if not (user.is_admin or str(book.get("owner_chat_id") or book["chat_id"]) == user.chat_id):
                await self.tg_bot.answer_callback_query(cb_id, "Видалити може лише автор завантаження або адмін")
                return
            removed = self.storage.delete_book(bid, chat_id=book.get("owner_chat_id") or book["chat_id"])
            if removed and removed.get("text_path") and os.path.isfile(removed["text_path"]):
                try:
                    os.remove(removed["text_path"])
                except OSError:
                    pass
            if removed and os.path.isdir(TTS_MEDIA_DIR):
                prefix = f"book_{bid}_"
                for fname in os.listdir(TTS_MEDIA_DIR):
                    if fname.startswith(prefix) and fname.endswith(".mp3"):
                        try:
                            os.remove(os.path.join(TTS_MEDIA_DIR, fname))
                        except OSError:
                            pass
            await self.tg_bot.answer_callback_query(cb_id, "Книгу видалено")
            if msg_id:
                await self.tg_bot.edit_message_text(chat_id, msg_id, f"🗑 Видалено: <b>{escape_html(book['title'])}</b>")
            return
        await self.tg_bot.answer_callback_query(cb_id)

    # --- Book tools for Gemini (Telegram + Voice) ---

    async def _tool_list_books(self, user: UserProfile, args: dict[str, Any]) -> dict[str, Any]:
        books = self.storage.list_books(self._effective_book_owner_id(user), shared=True)
        return {
            "books": [
                {
                    "id": b["id"],
                    "title": b["title"],
                    "author": b["author"],
                    "fmt": b["fmt"],
                    "total_chars": b["total_chars"],
                    "current_offset": b["current_offset"],
                    "approx_minute": round(b["current_offset"] / CHARS_PER_MINUTE),
                    "total_minutes": max(1, round(b["total_chars"] / CHARS_PER_MINUTE)),
                    "preferred_output": b["preferred_output"],
                    "chapters_count": len(b.get("chapters") or []),
                }
                for b in books
            ]
        }

    async def _tool_book_control(self, user: UserProfile, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()
        book_id = int(args["book_id"]) if args.get("book_id") is not None else None
        book = self._resolve_book_for_user(user, book_id)
        if action == "stop":
            stopped = await self._stop_book_session("speaker", stop_speaker=True)
            notify_cid = self.default_chat_id if user.is_system else user.chat_id
            stopped_tg = await self._stop_book_session(f"tg:{notify_cid}", stop_speaker=False)
            return {"ok": True, "stopped": stopped or stopped_tg}
        if not book:
            return {"error": "Не знайдено жодної завантаженої книги."}

        bid = int(book["id"])
        cur_off = int(book["current_offset"])
        total = int(book["total_chars"])
        minutes = int(args.get("minutes") or DEFAULT_SESSION_MINUTES)
        chapters_count = int(args.get("chapters_count") or 1)
        out_mode = str(args.get("output") or book.get("preferred_output") or "speaker").strip().lower()
        if user.is_system and not args.get("output"):
            out_mode = "speaker"
        start_now = bool(args.get("start_now", True))
        notify_cid = self.default_chat_id if user.is_system else user.chat_id

        new_off = cur_off
        save_prev = False
        if action == "rewind":
            new_off = max(0, cur_off - max(1, minutes) * CHARS_PER_MINUTE)
            save_prev = True
            minutes = DEFAULT_SESSION_MINUTES
        elif action == "forward":
            new_off = min(total, cur_off + max(1, minutes) * CHARS_PER_MINUTE)
            save_prev = True
            minutes = DEFAULT_SESSION_MINUTES
        elif action == "restart":
            new_off = 0
            save_prev = True
        elif action == "undo_jump":
            new_off = int(book.get("prev_offset") or 0)
        elif action == "goto_chapter":
            ch_num = int(args.get("chapter") or 1)
            chapters = book.get("chapters") or []
            target = next((c for c in chapters if int(c.get("index", 0)) == ch_num), None)
            if not target:
                return {"error": f"Розділ #{ch_num} не знайдено (усього {len(chapters)})."}
            new_off = int(target.get("offset") or 0)
            save_prev = True
        elif action == "set_offset":
            if args.get("offset") is None:
                return {"error": "Потрібен параметр offset."}
            new_off = max(0, min(int(args["offset"]), total))
            save_prev = True

        updated = self.storage.update_book_progress(bid, new_off, save_prev=save_prev, preferred_output=out_mode, viewer_chat_id=self._effective_book_owner_id(user)) or book
        res: dict[str, Any] = {
            "ok": True,
            "action": action,
            "book_id": bid,
            "title": updated["title"],
            "offset": updated["current_offset"],
            "approx_minute": round(updated["current_offset"] / CHARS_PER_MINUTE),
        }
        if start_now:
            started = await self._start_book_session(user, notify_cid, updated, out_mode, minutes=minutes, chapters_count=chapters_count)
            res["playback"] = started
        return res

    async def _tool_find_book_scene(self, user: UserProfile, args: dict[str, Any]) -> dict[str, Any]:
        book_id = int(args["book_id"]) if args.get("book_id") is not None else None
        book = self._resolve_book_for_user(user, book_id)
        if not book:
            return {"error": "Не знайдено жодної завантаженої книги."}
        text = self._load_book_text(book)
        spoiler_safe = bool(args.get("spoiler_safe", True))
        max_off = int(book["current_offset"]) if spoiler_safe else None
        kws = args.get("keywords") if isinstance(args.get("keywords"), list) else None
        matches = search_book_passages(
            text,
            query=str(args.get("query") or ""),
            keywords=kws,
            chapters=book.get("chapters") or [],
            max_offset=max_off,
            limit=5,
        )
        return {
            "book_id": book["id"],
            "title": book["title"],
            "spoiler_safe": spoiler_safe,
            "current_offset": book["current_offset"],
            "matches": matches,
        }

    async def _tool_get_book_context(self, user: UserProfile, args: dict[str, Any]) -> dict[str, Any]:
        book_id = int(args["book_id"]) if args.get("book_id") is not None else None
        book = self._resolve_book_for_user(user, book_id)
        if not book:
            return {"error": "Не знайдено жодної завантаженої книги."}
        text = self._load_book_text(book)
        cur_off = int(book["current_offset"])
        if cur_off <= 0:
            return {
                "book_id": book["id"],
                "title": book["title"],
                "note": "Книга ще не почата (закладка на 0). Нічого обговорювати без спойлерів.",
                "recent_text": "",
                "matches": [],
            }
        recent = get_recent_context(text, cur_off, chars=int(args.get("chars") or 4500))
        q = str(args.get("query") or "").strip()
        kws = args.get("keywords") if isinstance(args.get("keywords"), list) else None
        matches = (
            search_book_passages(
                text,
                query=q,
                keywords=kws,
                chapters=book.get("chapters") or [],
                max_offset=cur_off,  # Strictly spoiler-free!
                limit=4,
            )
            if (q or kws)
            else []
        )
        ch = find_chapter_for_offset(book.get("chapters") or [], cur_off)
        return {
            "book_id": book["id"],
            "title": book["title"],
            "author": book["author"],
            "current_offset": cur_off,
            "approx_minute": round(cur_off / CHARS_PER_MINUTE),
            "current_chapter": ch["title"] if ch else "",
            "recent_text": recent,
            "earlier_matches": matches,
            "spoiler_policy": "СТРОГО не виходь за межі цього тексту.",
        }

    @staticmethod
    def _estimate_usage_cost_usd(row: dict[str, Any], month_str: str = "") -> float:
        """Approximate Gemini API cost in USD for bill-splitting and visibility."""
        model = str(row.get("model") or "").lower()
        p_in = int(row.get("prompt_tokens") or 0)
        p_cached = int(row.get("cached_tokens") or 0)
        p_uncached = max(0, p_in - p_cached)
        p_out = int(row.get("output_tokens") or 0)
        p_think = int(row.get("thought_tokens") or 0)
        out_total = p_out + p_think
        if "tts" in model:
            out_rate = 12.0 if month_str >= "2027-01" else 6.0
            return (p_in / 1_000_000.0) * 0.50 + (p_out / 1_000_000.0) * out_rate
        if "image" in model:
            return (p_in / 1_000_000.0) * 0.30 + (out_total / 1_000_000.0) * 30.0
        if "lite" in model:
            return (p_uncached / 1_000_000.0) * 0.10 + (p_cached / 1_000_000.0) * 0.025 + (out_total / 1_000_000.0) * 0.40
        # Default chat model (gemini-3.8-flash class)
        return (p_uncached / 1_000_000.0) * 0.30 + (p_cached / 1_000_000.0) * 0.075 + (out_total / 1_000_000.0) * 2.50

    def _user_label(self, chat_id: str) -> str:
        u = self.users.get(chat_id)
        if u is not None:
            return u.effective_name
        return chat_id or "—"

    def _build_token_usage_report(self) -> str:
        lang = self.language
        summary = self.storage.get_token_usage_summary(days=7)
        month_str = str(summary.get("month") or summary["day"][:7])
        lines = [t("tokens.header", lang, day=escape_html(summary["day"]))]
        today = summary.get("today") or []
        if not today:
            lines.append(t("tokens.empty_today", lang))
        else:
            today_cost = 0.0
            for r in today:
                c = self._estimate_usage_cost_usd(r, month_str=month_str)
                today_cost += c
                lines.append(
                    f"• <code>{escape_html(r['model'])}</code>: "
                    f"in {r['prompt_tokens']:,} | out {r['output_tokens']:,} | "
                    f"think {r['thought_tokens']:,}"
                    + (f" | cached {r['cached_tokens']:,}" if r.get("cached_tokens") else "")
                    + f" (~${c:.3f})"
                )
            lines.append(t("tokens.total_today", lang, cost=today_cost))

        today_u = summary.get("today_by_user") or []
        if today_u:
            by_u: dict[str, list[dict[str, Any]]] = {}
            for r in today_u:
                by_u.setdefault(str(r.get("chat_id") or ""), []).append(r)
            lines.append(t("tokens.by_user_today", lang))
            for cid, rows in by_u.items():
                u_in = sum(int(x["prompt_tokens"]) for x in rows)
                u_out = sum(int(x["output_tokens"]) for x in rows)
                u_cost = sum(self._estimate_usage_cost_usd(x, month_str=month_str) for x in rows)
                lines.append(f"• {escape_html(self._user_label(cid))}: in {u_in:,} | out {u_out:,} (~${u_cost:.2f})")

        month_u = summary.get("month_by_user") or []
        if month_u:
            by_m: dict[str, list[dict[str, Any]]] = {}
            for r in month_u:
                by_m.setdefault(str(r.get("chat_id") or ""), []).append(r)
            lines.append(t("tokens.by_user_month", lang, month=escape_html(month_str)))
            total_m = 0.0
            for cid, rows in by_m.items():
                u_in = sum(int(x["prompt_tokens"]) for x in rows)
                u_out = sum(int(x["output_tokens"]) for x in rows)
                u_cost = sum(self._estimate_usage_cost_usd(x, month_str=month_str) for x in rows)
                total_m += u_cost
                lines.append(f"• {escape_html(self._user_label(cid))}: in {u_in:,} | out {u_out:,} (~${u_cost:.2f})")
            lines.append(t("tokens.total_month", lang, month=escape_html(month_str), cost=total_m))

        month_c = summary.get("month_by_category") or []
        today_c = summary.get("today_by_category") or []
        if month_c:
            cat_labels = {
                "books": "Аудіокниги",
                "news": "Новини",
                "events": "Події дому",
                "voice": "Голос (колонка)",
                "memory": "Пам'ять (ембединги)",
                "chat": "Чат / інше",
            } if lang == "uk" else {
                "books": "Audiobooks",
                "news": "News",
                "events": "Home events",
                "voice": "Voice (speaker)",
                "memory": "Memory (embeddings)",
                "chat": "Chat / other",
            }
            m_map: dict[str, float] = {}
            for r in month_c:
                cat = str(r.get("category") or "chat")
                m_map[cat] = m_map.get(cat, 0.0) + self._estimate_usage_cost_usd(r, month_str=month_str)
            t_map: dict[str, float] = {}
            for r in today_c:
                cat = str(r.get("category") or "chat")
                t_map[cat] = t_map.get(cat, 0.0) + self._estimate_usage_cost_usd(r, month_str=month_str)
            hdr = (
                f"\nЗа місяць ({escape_html(month_str)}) по категоріях (сьогодні):"
                if lang == "uk"
                else f"\nMonth ({escape_html(month_str)}) by category (today):"
            )
            lines.append(hdr)
            for cat, m_cost in sorted(m_map.items(), key=lambda kv: kv[1], reverse=True):
                t_cost = t_map.get(cat, 0.0)
                lbl = cat_labels.get(cat, cat)
                today_lbl = f"сьогодні ~${t_cost:.3f}" if lang == "uk" else f"today ~${t_cost:.3f}"
                lines.append(f"• {escape_html(lbl)}: ~${m_cost:.2f} ({today_lbl})")

        recent = summary.get("last_days") or []
        if recent:
            lines.append(t("tokens.last_days", lang, days=int(summary.get("days") or 7)))
            for r in recent:
                lines.append(
                    f"• <code>{escape_html(r['model'])}</code>: "
                    f"in {r['prompt_tokens']:,} | out {r['output_tokens']:,} | "
                    f"think {r['thought_tokens']:,}"
                )
        return "\n".join(lines).replace(",", " ")

    # --- Household communication & polls (v3.0.0) ---

    def _resolve_household_targets(self, target_str: str, author: UserProfile) -> list[UserProfile]:
        raw = str(target_str or "all").strip()
        if raw.lower() in ("all", "всі", "всім", "усі", "усім", "everyone", ""):
            return [
                u for u in self.users.list_approved_residents()
                if not u.is_system and u.chat_id != author.chat_id
            ]
        found = self.users.find_by_name(raw)
        if found and found.is_approved and not found.is_system:
            return [found]
        return []

    def _format_poll_summary(self, poll: dict[str, Any]) -> str:
        votes = poll.get("votes") or []
        voted_ids = {v["chat_id"] for v in votes}
        lines = [f"📊 <b>Опитування #{poll['id']}:</b> {escape_html(poll['question'])}"]
        if votes:
            for v in votes:
                u = self.users.get(v["chat_id"])
                who = u.effective_name if u else v["chat_id"]
                lines.append(f"• {escape_html(who)}: <b>{escape_html(v['answer_text'])}</b>")
        else:
            lines.append("• Поки що ніхто не відповів.")
        pending = []
        for tid in (poll.get("target_chat_ids") or []):
            if tid not in voted_ids:
                u = self.users.get(tid)
                pending.append(u.effective_name if u else tid)
        if pending:
            lines.append(f"<i>Ще чекаємо: {escape_html(', '.join(pending))}</i>")
        else:
            lines.append("<i>✅ Усі відповіли!</i>")
        return "\n".join(lines)

    async def _tool_send_household_message(self, user: UserProfile, args: dict[str, Any]) -> dict[str, Any]:
        assert self.tg_bot is not None
        msg_text = str(args.get("message") or "").strip()
        if not msg_text:
            return {"error": "Текст повідомлення порожній."}
        targets = self._resolve_household_targets(str(args.get("target") or ""), user)
        if not targets:
            names = [u.effective_name for u in self.users.list_approved_residents() if not u.is_system]
            return {"error": f"Не знайдено отримувача. Доступні: {', '.join(names)}"}
        kb = {"inline_keyboard": [[{"text": "✅ Зрозуміло", "callback_data": "lumen_msg:ok"}]]}
        sent_to: list[str] = []
        for t in targets:
            header = f"<i>(повідомлення від {escape_html(user.effective_name)})</i>\n\n" if t.chat_id != user.chat_id else ""
            await self.tg_bot.send_message(t.chat_id, header + markdown_to_telegram_html(msg_text), reply_markup=kb)
            self.storage.add_message(t.chat_id, "model", f"[Повідомлення від {user.effective_name}] {msg_text}")
            sent_to.append(t.effective_name)
        print(f"LUMEN_MSG from={user.chat_id} to={','.join(sent_to)} len={len(msg_text)}", flush=True)
        return {"ok": True, "sent_to": sent_to}

    async def _tool_create_poll(self, user: UserProfile, args: dict[str, Any]) -> dict[str, Any]:
        assert self.tg_bot is not None
        question = str(args.get("question") or "").strip()
        opts_raw = args.get("options") if isinstance(args.get("options"), list) else []
        options = [str(o).strip()[:60] for o in opts_raw if str(o).strip()][:6]
        if not question or len(options) < 2:
            return {"error": "Потрібне питання та щонайменше 2 варіанти відповіді."}
        targets = self._resolve_household_targets(str(args.get("target") or "all"), user)
        if not targets:
            return {"error": "Не знайдено учасників опитування."}
        poll = self.storage.create_poll(
            author_chat_id=user.chat_id,
            question=question,
            options=options,
            target_chat_ids=[t.chat_id for t in targets],
        )
        pid = int(poll["id"])
        kb_rows = [[{"text": opt, "callback_data": f"lumen_poll:{pid}:{idx}"}] for idx, opt in enumerate(options)]
        kb = {"inline_keyboard": kb_rows}
        txt = f"📊 <b>Опитування від {escape_html(user.effective_name)}:</b>\n{escape_html(question)}"
        sent_to: list[str] = []
        for t in targets:
            await self.tg_bot.send_message(t.chat_id, txt, reply_markup=kb)
            sent_to.append(t.effective_name)
        print(f"LUMEN_POLL created id={pid} author={user.chat_id} targets={len(sent_to)}", flush=True)
        return {"ok": True, "poll_id": pid, "sent_to": sent_to, "options": options}

    async def _tool_get_poll_results(self, user: UserProfile, args: dict[str, Any]) -> dict[str, Any]:
        pid_raw = args.get("poll_id")
        if pid_raw is not None:
            poll = self.storage.get_poll(int(pid_raw))
        else:
            rec = self.storage.list_recent_polls(limit=1)
            poll = rec[0] if rec else None
        if not poll:
            return {"error": "Опитувань ще немає."}
        votes_named = []
        for v in poll["votes"]:
            u = self.users.get(v["chat_id"])
            votes_named.append({"user": u.effective_name if u else v["chat_id"], "answer": v["answer_text"]})
        voted_ids = {v["chat_id"] for v in poll["votes"]}
        pending = [
            (self.users.get(tid).effective_name if self.users.get(tid) else tid)
            for tid in poll["target_chat_ids"]
            if tid not in voted_ids
        ]
        return {
            "poll_id": poll["id"],
            "question": poll["question"],
            "status": poll["status"],
            "votes": votes_named,
            "pending": pending,
        }

    async def _handle_poll_callback(
        self,
        cb_id: str,
        from_id: str,
        chat_id: str,
        msg_id: int | None,
        data: str,
    ) -> None:
        assert self.tg_bot is not None
        user = self.users.get(from_id)
        if not user or not user.is_approved:
            await self.tg_bot.answer_callback_query(cb_id, "Недоступно")
            return
        parts = data.split(":")
        try:
            pid = int(parts[1])
            opt_idx = int(parts[2])
        except (IndexError, ValueError):
            await self.tg_bot.answer_callback_query(cb_id, "Некоректний голос")
            return
        poll = self.storage.get_poll(pid)
        if not poll or opt_idx < 0 or opt_idx >= len(poll["options"]):
            await self.tg_bot.answer_callback_query(cb_id, "Опитування не знайдено")
            return
        if poll["status"] != "open":
            await self.tg_bot.answer_callback_query(cb_id, t("poll.closed", self.language))
            return
        targets = poll.get("target_chat_ids") or []
        if targets and user.chat_id not in targets:
            await self.tg_bot.answer_callback_query(cb_id, t("poll.not_participant", self.language))
            return
        chosen = poll["options"][opt_idx]
        updated = self.storage.record_poll_vote(pid, user.chat_id, option_idx=opt_idx, answer_text=chosen)
        if updated is None:
            await self.tg_bot.answer_callback_query(cb_id, t("poll.vote_failed", self.language))
            return
        await self.tg_bot.answer_callback_query(cb_id, t("poll.your_choice", self.language, choice=chosen))
        if msg_id:
            await self.tg_bot.edit_message_text(
                chat_id,
                msg_id,
                f"📊 <b>{escape_html(poll['question'])}</b>\n{t('poll.your_answer_line', self.language, choice=escape_html(chosen))}",
            )
        print(f"LUMEN_POLL vote id={pid} user={user.chat_id} opt={opt_idx}", flush=True)
        # Auto-send final summary to author when everyone has answered
        if updated["status"] == "closed":
            await self.tg_bot.send_message(updated["author_chat_id"], self._format_poll_summary(updated))
            print(f"LUMEN_POLL closed id={pid} summary_sent={updated['author_chat_id']}", flush=True)

    # --- Study mode UI (v2.6.0) ---

    def _build_study_overview(self, user: UserProfile) -> tuple[str, dict[str, Any] | None]:
        lang = self._user_lang(user)
        courses = self.storage.list_study_courses(user.chat_id)
        if not courses:
            return t("study.empty", lang), None
        lines = [t("study.header", lang)]
        kb_rows: list[list[dict[str, str]]] = []
        for c in courses[:8]:
            icon = "🗣" if c.get("kind") == "language" else "🧠"
            lvl = f" ({escape_html(c['level'])})" if c.get("level") else ""
            streak = f" | 🔥 {c['streak_days']} {t('study.days_short', lang)}" if int(c.get("streak_days") or 0) > 0 else ""
            due = int(c.get("due_cards") or 0)
            total = int(c.get("total_cards") or 0)
            lines.append(
                f"• #{c['id']} {icon} <b>{escape_html(c['title'])}</b>{lvl}{streak}\n"
                f"  {t('study.due_cards', lang, due=due, total=total)}"
            )
            kb_rows.append([
                {"text": t("study.btn_blitz", lang, id=c["id"]), "callback_data": f"lumen_study:blitz:{c['id']}"},
                {"text": t("study.btn_standard", lang, id=c["id"]), "callback_data": f"lumen_study:standard:{c['id']}"},
                {"text": t("study.btn_deep", lang, id=c["id"]), "callback_data": f"lumen_study:deep:{c['id']}"},
                {"text": "🗑", "callback_data": f"lumen_study:delete:{c['id']}"},
            ])
        return "\n".join(lines), {"inline_keyboard": kb_rows}

    async def _handle_study_callback(
        self,
        cb_id: str,
        from_id: str,
        chat_id: str,
        msg_id: int | None,
        data: str,
    ) -> None:
        assert self.tg_bot is not None and self.brain is not None
        user = self.users.get(from_id)
        if not user or not user.is_approved:
            await self.tg_bot.answer_callback_query(cb_id, "Недоступно")
            return
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        try:
            course_id = int(parts[2])
        except (IndexError, ValueError):
            await self.tg_bot.answer_callback_query(cb_id, "Некоректний ID")
            return
        course = self.storage.get_study_course(course_id, user.chat_id)
        if not course:
            await self.tg_bot.answer_callback_query(cb_id, "Курс не знайдено")
            return

        if action == "delete":
            self.storage.delete_study_course(course_id, user.chat_id)
            await self.tg_bot.answer_callback_query(cb_id, "Курс видалено")
            if msg_id:
                await self.tg_bot.edit_message_text(chat_id, msg_id, f"🗑 Видалено курс: <b>{escape_html(course['title'])}</b>")
            return

        pace_prompts = {
            "blitz": f"Почнемо ⚡ бліц-тренування (2–3 хв) по курсу «{course['title']}» (course_id={course_id}). Дай 2–3 картки або короткі питання без довгої теорії!",
            "standard": f"Почнемо 🎯 стандартне заняття (~10 хв) по курсу «{course['title']}» (course_id={course_id}): короткий розігрів за картками, одна мікротема і практика.",
            "deep": f"Почнемо 🔥 глибоке заняття (20–30 хв) по курсу «{course['title']}» (course_id={course_id}): повторення карток, детальніший розбір і жива практика.",
        }
        prompt = pace_prompts.get(action)
        if not prompt:
            await self.tg_bot.answer_callback_query(cb_id)
            return
        await self.tg_bot.answer_callback_query(cb_id, "Запускаю заняття!")
        async with self._get_lock(user.chat_id):
            stop_typing = asyncio.Event()
            typing_task = asyncio.create_task(self._typing_loop(chat_id, stop_typing))
            try:
                result = await self.brain.chat(user, prompt, deep_thinking=(action == "deep"))
                if result.text:
                    await self.tg_bot.send_message(chat_id, markdown_to_telegram_html(result.text))
            except Exception as exc:
                print(f"LUMEN_STUDY chat_err user={user.chat_id} err={exc}", flush=True)
                await self.tg_bot.send_message(chat_id, f"Помилка запуску заняття: {escape_html(str(exc)[:180])}")
            finally:
                stop_typing.set()
                typing_task.cancel()
                try:
                    await typing_task
                except (asyncio.CancelledError, Exception):
                    pass

    # --- Background schedulers ---

    async def _send_direct_tg(self, chat_id: str, text_html: str) -> None:
        if self.tg_bot is not None:
            await self.tg_bot.send_message(chat_id, text_html)

    async def _alert_admins_for_user(self, user: UserProfile, reason: str, urgency: str = "urgent") -> None:
        self.storage.record_care_alert(user.chat_id, urgency, reason)
        icon = "🚨" if urgency == "urgent" else "💬"
        label = "ТРЕБА УВАГА" if urgency == "urgent" else "повідомлення"
        msg = (
            f"{icon} <b>{escape_html(user.effective_name)}</b> ({label}):\n"
            f"{escape_html(reason)}"
        )
        for adm in self.users.list_admins():
            try:
                await self._send_direct_tg(adm.chat_id, msg)
            except Exception as exc:
                print(f"LUMEN_CARE alert_err admin={adm.chat_id} err={exc}", flush=True)
        print(f"LUMEN_CARE alert_sent user={user.chat_id} urgency={urgency}", flush=True)

    async def _handle_checkin_callback(
        self,
        cb_id: str,
        from_id: str,
        chat_id: str,
        msg_id: int | None,
        data: str,
    ) -> None:
        assert self.tg_bot is not None
        parts = data.split(":")
        if len(parts) < 3:
            await self.tg_bot.answer_callback_query(cb_id)
            return
        action = parts[1]
        try:
            rid = int(parts[2])
        except ValueError:
            await self.tg_bot.answer_callback_query(cb_id)
            return
        rem = self.storage.get_reminder(rid)
        if not rem or str(rem["target_chat_id"]) != from_id:
            await self.tg_bot.answer_callback_query(cb_id, "Недоступно")
            return
        user = self.users.get(from_id)
        if action == "ok":
            if rem["repeat_rule"] == "daily":
                nxt = next_daily_fire_ts(int(rem["fire_at"]), str(rem["timezone"]))
                self.storage.update_checkin_stage(rid, escalation_stage=0, fire_at=nxt)
            else:
                self.storage.mark_reminder_sent(rid)
            await self.tg_bot.answer_callback_query(cb_id, "Добре! Гарного дня")
            if msg_id:
                await self.tg_bot.edit_message_text(chat_id, msg_id, "✅ Дякую, що відгукнулась! Гарного дня 💛")
            print(f"LUMEN_CHECKIN ok user={from_id} id={rid}", flush=True)
        elif action == "sos":
            if rem["repeat_rule"] == "daily":
                nxt = next_daily_fire_ts(int(rem["fire_at"]), str(rem["timezone"]))
                self.storage.update_checkin_stage(rid, escalation_stage=0, fire_at=nxt)
            if user is not None:
                await self._alert_admins_for_user(user, "Натиснула кнопку «Потрібна допомога» під час ранкової перевірки!", "urgent")
            await self.tg_bot.answer_callback_query(cb_id, "Admin notified")
            if msg_id:
                await self.tg_bot.edit_message_text(
                    chat_id, msg_id,
                    "🆘 I have just notified the home administrator that you need help. If this is urgent, please call emergency services immediately.",
                )
        else:
            await self.tg_bot.answer_callback_query(cb_id)

    async def _send_checkin_message(self, target_cid: str, rid: int, text: str) -> None:
        kb = {
            "inline_keyboard": [
                [{"text": "✅ У мене все добре", "callback_data": f"lumen_checkin:ok:{rid}"}],
            ]
        }
        if self.tg_bot is not None:
            await self.tg_bot.send_message(target_cid, text, reply_markup=kb)

    async def _run_scheduled_task(
        self,
        *,
        rid: int,
        target_cid: str,
        label: str,
        action_prompt: str,
        speak_flag: bool,
    ) -> None:
        if self.brain is None:
            return
        user = self.users.get(target_cid)
        if user is None:
            print(f"LUMEN_TASK no_user id={rid} target={target_cid}", flush=True)
            return
        full_prompt = (
            f"[ЗАПЛАНОВАНА ЗАДАЧА #{rid}: {label}]\n"
            f"Виконай цю інструкцію, використовуючи доступні інструменти.\n"
            f"Якщо немає нічого нового чи важливого для користувача — відповідай ЛИШЕ словом SILENT.\n\n"
            f"{action_prompt}"
        )
        t0 = time.monotonic()
        ev_tok = TOKEN_CATEGORY.set("events")
        try:
            async with self._get_lock(target_cid):
                res = await self.brain.chat(user, full_prompt)
            answer = (res.text or "").strip()
            llm_ms = int((time.monotonic() - t0) * 1000)
            if is_silent_reply(answer):
                print(f"LUMEN_TASK silent id={rid} target={target_cid} llm_ms={llm_ms}", flush=True)
                return
            await self._send_direct_tg(target_cid, markdown_to_telegram_html(answer))
            if speak_flag:
                clean_tts = strip_markdown_for_tts(answer)
                if clean_tts:
                    await self.speech.speak(
                        SpeechRequest(
                            text=clean_tts,
                            source="reminder",
                            priority="normal",
                            remember=False,
                            play=True,
                        )
                    )
            print(f"LUMEN_TASK done id={rid} target={target_cid} llm_ms={llm_ms} len={len(answer)} speak={speak_flag}", flush=True)
        except Exception as exc:
            print(f"LUMEN_TASK err id={rid} target={target_cid} err={exc}", flush=True)
        finally:
            TOKEN_CATEGORY.reset(ev_tok)

    async def _reminder_loop(self) -> None:
        while True:
            try:
                now_ts = int(time.time())
                # 1. Reminders & scheduled AI tasks (one-time or recurring)
                due = self.storage.get_due_reminders(now_ts)
                for r in due:
                    rid = int(r["id"])
                    target_cid = str(r["target_chat_id"])
                    author_cid = str(r["author_chat_id"])
                    tz_name = str(r.get("timezone") or "Europe/Kyiv")
                    repeat_rule = str(r.get("repeat_rule") or "").strip().lower()
                    action_prompt = str(r.get("action_prompt") or "").strip()
                    speak_flag = bool(r.get("speak"))
                    overdue_sec = now_ts - int(r["fire_at"])
                    late_tag = " (із запізненням)" if overdue_sec > 120 else ""

                    # Reschedule or mark sent BEFORE running any async task to prevent double-firing
                    exp_at = int(r["expires_at"]) if r.get("expires_at") is not None else None
                    nxt = next_fire_ts(int(r["fire_at"]), repeat_rule, tz_name, now_ts=now_ts, expires_at=exp_at)
                    if nxt is not None:
                        self.storage.reschedule_reminder(rid, nxt, sent_at=now_ts)
                    else:
                        self.storage.mark_reminder_sent(rid, sent_at=now_ts)

                    if action_prompt:
                        task = asyncio.create_task(
                            self._run_scheduled_task(
                                rid=rid,
                                target_cid=target_cid,
                                label=str(r.get("text") or ""),
                                action_prompt=action_prompt,
                                speak_flag=speak_flag,
                            )
                        )
                        self._bg_tasks.add(task)
                        task.add_done_callback(self._bg_tasks.discard)
                        continue

                    if author_cid != target_cid:
                        author = self.users.get(author_cid)
                        author_name = author.effective_name if author else "Мешканець"
                        msg = f"⏰{late_tag} <b>{escape_html(author_name)}</b> просить нагадати: {escape_html(r['text'])}"
                    else:
                        msg = f"⏰{late_tag} Нагадую: {escape_html(r['text'])}"
                    try:
                        await self._send_direct_tg(target_cid, msg)
                        self.storage.add_message(target_cid, "model", f"[Нагадування] {r['text']}")
                        if speak_flag:
                            await self.speech.speak(
                                SpeechRequest(
                                    text=str(r["text"]),
                                    source="reminder",
                                    priority="normal",
                                    remember=False,
                                    play=True,
                                )
                            )
                        print(f"LUMEN_REMINDER sent id={rid} target={target_cid} repeat={repeat_rule or 'once'} overdue={overdue_sec}s", flush=True)
                    except Exception as exc:
                        print(f"LUMEN_REMINDER send_err id={rid} err={exc}", flush=True)

                # 2. Daily check-ins (gentle 2-stage ping -> Telegram alert to admin)
                for c in self.storage.get_pending_checkins():
                    rid = int(c["id"])
                    target_cid = str(c["target_chat_id"])
                    stage = int(c.get("escalation_stage") or 0)
                    fire_at = int(c["fire_at"])
                    sent_at = int(c.get("sent_at") or fire_at)
                    tz_name = str(c.get("timezone") or "Europe/Kyiv")
                    try:
                        if stage == 0 and now_ts >= fire_at:
                            txt = f"☀️ {escape_html(c['text'])}"
                            await self._send_checkin_message(target_cid, rid, txt)
                            self.storage.update_checkin_stage(rid, escalation_stage=1, sent_at=now_ts)
                            print(f"LUMEN_CHECKIN stage1 user={target_cid} id={rid}", flush=True)
                        elif stage == 1 and now_ts >= sent_at + CHECKIN_RETRY_SEC:
                            txt = "💛 Ти ще не відгукнулась сьогодні. Коли буде зручно — натисни кнопку або напиши пару слів, щоб я знав, що все добре."
                            await self._send_checkin_message(target_cid, rid, txt)
                            self.storage.update_checkin_stage(rid, escalation_stage=2, sent_at=now_ts)
                            print(f"LUMEN_CHECKIN stage2 user={target_cid} id={rid}", flush=True)
                        elif stage == 2 and now_ts >= sent_at + CHECKIN_RETRY_SEC:
                            target_user = self.users.get(target_cid)
                            t_name = target_user.effective_name if target_user else target_cid
                            msg = f"⚠️ <b>{escape_html(t_name)}</b> сьогодні ще не виходила на зв'язок з Люменом (після 2 повідомлень). Краще подзвони їй."
                            for adm in self.users.list_admins():
                                await self._send_direct_tg(adm.chat_id, msg)
                            nxt = next_daily_fire_ts(fire_at, tz_name, now_ts=now_ts)
                            self.storage.update_checkin_stage(rid, escalation_stage=0, escalated_at=now_ts, fire_at=nxt)
                            print(f"LUMEN_CHECKIN escalated user={target_cid} id={rid} next={nxt}", flush=True)
                    except Exception as exc:
                        print(f"LUMEN_CHECKIN err id={rid} err={exc}", flush=True)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                print(f"LUMEN_REMINDER loop_err={exc}", flush=True)
            await asyncio.sleep(20)

    async def _handle_proactive_camera(self, camera_eid: str, topic: str, message: str) -> None:
        assert self.ha is not None and self.brain is not None
        try:
            photo_bytes, mime = await self.ha.get_camera_snapshot(camera_eid, user=None)
        except Exception as exc:
            print(f"LUMEN_CAM snapshot_err cam={camera_eid} err={exc}", flush=True)
            return
        subscribers = self.users.list_home_event_subscribers()
        try:
            verdict = await self.brain.analyze_camera_event(camera_eid, topic, message, photo_bytes, mime)
            if verdict.strip().upper().strip(".! ") == "SILENT":
                print(f"LUMEN_CAM silent cam={camera_eid} topic={topic}", flush=True)
                return
            caption = f"📷 <b>{escape_html(camera_eid)}</b>: {markdown_to_telegram_html(verdict)}"
            hist_note = f"[Камера {camera_eid}] {verdict}"
        except Exception as exc:
            # Fail-safe: never drop a camera alert if Gemini fails/times out
            print(f"LUMEN_CAM failsafe cam={camera_eid} err={exc}", flush=True)
            caption = f"📷 <b>{escape_html(camera_eid)}</b>: не вдалося проаналізувати, перевір самостійно."
            hist_note = f"[Камера {camera_eid}] не вдалося проаналізувати"
        ext = "png" if "png" in mime else "jpg"
        for sub in subscribers:
            try:
                if self.tg_bot is not None:
                    await self.tg_bot.send_photo(sub.chat_id, photo_bytes, caption=caption, filename=f"cam.{ext}")
                    self.storage.add_message(sub.chat_id, "model", hist_note)
            except Exception as exc:
                print(f"LUMEN_CAM send_err target={sub.chat_id} err={exc}", flush=True)

    async def _proactive_loop(self) -> None:
        assert self.ha is not None and self.brain is not None and self.session is not None
        while True:
            try:
                async with self.session.ws_connect(self.ha.ws_url, heartbeat=30, timeout=15) as ws:
                    hello = await ws.receive_json()
                    if hello.get("type") != "auth_required":
                        raise RuntimeError("Unexpected hello")
                    await ws.send_json({"type": "auth", "access_token": self.sup_token})
                    auth = await ws.receive_json()
                    if auth.get("type") != "auth_ok":
                        raise RuntimeError("WS auth failed")
                    await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": "lumen_notify"})
                    async for raw in ws:
                        if raw.type != aiohttp.WSMsgType.TEXT:
                            continue
                        msg = json.loads(raw.data)
                        if msg.get("type") != "event":
                            continue
                        ev_data = (msg.get("event") or {}).get("data") or {}
                        topic = str(ev_data.get("topic") or "general")
                        text = str(ev_data.get("message") or "").strip()
                        extra = ev_data.get("data") if isinstance(ev_data.get("data"), dict) else {}
                        if extra.get("camera"):
                            await self._handle_proactive_camera(str(extra["camera"]), topic, text)
                            continue
                        if not text:
                            continue
                        if extra.get("silent") is True:
                            self.storage.add_message(HOUSEHOLD_CHAT_ID, "user", f"[Подія дому, {topic}] {text}")
                            print(f"LUMEN_PROACTIVE silent_logged topic={topic}", flush=True)
                            continue
                        hh_user = self.users.get(HOUSEHOLD_CHAT_ID)
                        if hh_user is None:
                            continue
                        prompt = (
                            f"[Системна подія дому, topic={topic}] {text}\n"
                            "Якщо потрібно — тихо виконай дії через інструменти (наприклад, перевір чек Сільпо, викресли куплене зі списку покупок і додай ходові продукти в список «Вдома / Холодильник» через update_home_products). "
                            "Якщо є щось справді корисне чи доречне повідомити мешканцям — напиши стисло й по-дружньому. "
                            "Якщо це рутина і писати в Telegram зайве — відповідай рівно одним словом: SILENT"
                        )
                        async with self._get_lock(HOUSEHOLD_CHAT_ID):
                            res = await self.brain.chat(hh_user, prompt)
                        if res.text.strip().upper().strip(".! ") == "SILENT":
                            print(f"LUMEN_PROACTIVE suppressed_silent topic={topic}", flush=True)
                            continue
                        subscribers = self.users.list_home_event_subscribers()
                        formatted = markdown_to_telegram_html(res.text)
                        for sub in subscribers:
                            try:
                                await self._send_direct_tg(sub.chat_id, formatted)
                                self.storage.add_message(sub.chat_id, "model", res.text)
                            except Exception as exc:
                                print(f"LUMEN_PROACTIVE send_err target={sub.chat_id} err={exc}", flush=True)
                        print(f"LUMEN_PROACTIVE sent topic={topic} recipients={len(subscribers)} len={len(res.text)}", flush=True)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                print(f"LUMEN_PROACTIVE reconnect_wait err={exc}", flush=True)
                await asyncio.sleep(5)

    # --- Admin API (NO /admin/export in v2.0.0!) ---

    async def handle_admin_user_cap(self, request: web.Request) -> web.Response:
        target_cid = request.match_info.get("chat_id", "").strip()
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad_json"}, status=400)
        cap = str(payload.get("capability") or "").strip()
        enabled = bool(payload.get("enabled", True))
        target = self.users.get(target_cid)
        if target is None:
            return web.json_response({"ok": False, "error": "user_not_found"}, status=404)
        caps = set(target.capabilities)
        if enabled:
            caps.add(cap)
        else:
            caps.discard(cap)
        updated = self.users.set_capabilities(target_cid, sorted(caps))
        return web.json_response({"ok": True, "user": updated.to_dict()})

    async def handle_admin_checkin_set(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad_json"}, status=400)
        target_cid = str(payload.get("chat_id") or "").strip()
        hhmm = str(payload.get("time_local") or "10:30").strip()
        text = str(payload.get("text") or "Добрий ранок! Як ти сьогодні? Натисни кнопку або напиши пару слів.").strip()
        target = self.users.get(target_cid)
        if target is None:
            return web.json_response({"ok": False, "error": "user_not_found"}, status=404)
        hour, minute = [int(x) for x in hhmm.split(":", 1)]
        tz = target.zoneinfo()
        now_dt = datetime.now(tz=tz)
        candidate = datetime(now_dt.year, now_dt.month, now_dt.day, hour, minute, tzinfo=tz)
        if candidate <= now_dt:
            candidate = datetime(now_dt.year, now_dt.month, now_dt.day, hour, minute, tzinfo=tz) + timedelta(days=1)
            candidate = datetime(candidate.year, candidate.month, candidate.day, hour, minute, tzinfo=tz)
        # Cancel any previous daily check-in for this user
        for existing in self.storage.get_pending_checkins():
            if str(existing["target_chat_id"]) == target_cid:
                self.storage.cancel_reminder_for_user(int(existing["id"]), target_cid)
        created = self.storage.create_reminder(
            target_chat_id=target_cid,
            author_chat_id=self.default_chat_id or target_cid,
            text=text,
            fire_at=int(candidate.timestamp()),
            tz_name=target.timezone,
            kind="checkin",
            repeat_rule="daily",
        )
        print(f"LUMEN_CHECKIN configured user={target_cid} time={hhmm} tz={target.timezone} id={created['id']}", flush=True)
        return web.json_response({
            "ok": True,
            "checkin": created,
            "next_local": format_local_ts(created["fire_at"], tz),
        })

    def _resolve_admin_scope(self, source: dict[str, Any] | Any) -> str:
        raw_scope = str(source.get("scope") or "").strip().lower()
        if raw_scope == HOUSEHOLD_SCOPE or str(source.get("household") or "").lower() in ("1", "true", "yes"):
            return HOUSEHOLD_SCOPE
        cid = str(source.get("chat_id") or self.default_chat_id or HOUSEHOLD_SCOPE).strip()
        if raw_scope == "short_term":
            return short_term_scope(cid)
        return cid

    async def handle_admin_users(self, request: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "users": [u.to_dict() for u in self.users.list_residents(include_system=True)],
        })

    async def handle_admin_silpo_tools(self, request: web.Request) -> web.Response:
        if not self.silpo or not self.silpo.enabled:
            return web.json_response({"ok": False, "error": "silpo_disabled"}, status=503)
        q = str(request.query.get("query") or "")
        return web.json_response(await self.silpo.list_tools(query=q))

    async def handle_admin_silpo_call(self, request: web.Request) -> web.Response:
        if not self.silpo or not self.silpo.enabled:
            return web.json_response({"ok": False, "error": "silpo_disabled"}, status=503)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad_json"}, status=400)
        tool = str(payload.get("tool") or "").strip()
        args = payload.get("arguments") if isinstance(payload.get("arguments"), dict) else {}
        return web.json_response(await self.silpo.call_tool(tool, args))

    async def handle_admin_memory_list(self, request: web.Request) -> web.Response:
        scope = self._resolve_admin_scope(request.query)
        return web.json_response({
            "ok": True,
            "scope": scope,
            "facts": self.storage.list_facts(scope),
            "today_calls": self.storage.get_today_calls(),
            "max_daily_calls": self.max_daily_calls,
            "tokens": self.storage.get_token_usage_summary(days=7),
        })

    async def handle_admin_memory_set(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad_json"}, status=400)
        key = str(payload.get("key") or "").strip()
        value = str(payload.get("value") or "").strip()
        if not key or not value:
            return web.json_response({"ok": False, "error": "key_and_value_required"}, status=400)
        scope = self._resolve_admin_scope(payload)
        res = self.storage.remember_fact(scope, key, value, author_chat_id=self.default_chat_id or scope)
        print(f"LUMEN_ADMIN memory_set scope={scope} key={res['key']}", flush=True)
        return web.json_response(res)

    async def handle_admin_memory_delete(self, request: web.Request) -> web.Response:
        key = request.match_info.get("key", "").strip()
        if not key:
            return web.json_response({"ok": False, "error": "key_required"}, status=400)
        scope = self._resolve_admin_scope(request.query)
        res = self.storage.forget_fact(scope, key)
        print(f"LUMEN_ADMIN memory_del scope={scope} key={res['key']} deleted={res['deleted']}", flush=True)
        return web.json_response(res)

    async def handle_admin_messages(self, request: web.Request) -> web.Response:
        chat_id = str(request.query.get("chat_id") or self.default_chat_id or "").strip()
        try:
            limit = max(1, min(int(request.query.get("limit", "10")), 50))
        except ValueError:
            limit = 10
        msgs = self.storage.get_recent_messages(chat_id, limit=limit) if chat_id else []
        return web.json_response({"ok": True, "chat_id": chat_id, "messages": msgs})

    async def handle_admin_brief(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "bad_json"}, status=400)
        note = str(payload.get("note") or "").strip()
        if not note:
            return web.json_response({"ok": False, "error": "note_required"}, status=400)
        chat_id = str(payload.get("chat_id") or self.default_chat_id or "").strip()
        if not chat_id:
            return web.json_response({"ok": False, "error": "chat_id_missing"}, status=400)
        self.storage.add_message(chat_id, "user", f"[Нотатка від інженера HA] {note}")
        self.storage.add_message(chat_id, "model", "Прийняв до уваги, дякую.")
        saved_fact = None
        key = str(payload.get("key") or "").strip()
        if key:
            scope = HOUSEHOLD_SCOPE if payload.get("household") else chat_id
            saved_fact = self.storage.remember_fact(scope, key, note, author_chat_id=chat_id)
        print(f"LUMEN_ADMIN brief chat_id={chat_id} key={key or '-'} len={len(note)}", flush=True)
        return web.json_response({"ok": True, "chat_id": chat_id, "saved_fact": saved_fact})

    # --- Home Assistant Ingress Web UI (Memory & Scheduled Tasks) ---

    def _is_ui_authorized(self, request: web.Request) -> bool:
        if request.headers.get("X-Ingress-Path"):
            return True
        remote = str(request.remote or "")
        return remote in ("127.0.0.1", "::1", "172.30.32.2")

    async def handle_ui_index(self, request: web.Request) -> web.Response:
        if not self._is_ui_authorized(request):
            return web.Response(text="Forbidden (use Home Assistant Ingress)", status=403)
        ui_path = os.path.join(os.path.dirname(__file__), "ui.html")
        try:
            with open(ui_path, "r", encoding="utf-8") as fh:
                html = fh.read()
        except Exception:
            return web.Response(text="UI file missing", status=500)
        return web.Response(text=html, content_type="text/html")

    def _ui_scopes(self) -> list[dict[str, str]]:
        scopes = [{"id": HOUSEHOLD_SCOPE, "category": "household", "owner_id": HOUSEHOLD_SCOPE, "owner_name": "Дім", "label": "🏠 Дім"}]
        for u in self.users.list_approved_residents():
            if u.is_system:
                continue
            scopes.append({"id": u.chat_id, "category": "personal", "owner_id": u.chat_id, "owner_name": u.effective_name, "label": f"👤 {u.effective_name}"})
            scopes.append({"id": short_term_scope(u.chat_id), "category": "short_term", "owner_id": u.chat_id, "owner_name": u.effective_name, "label": f"⏳ {u.effective_name} (7 дн)"})
        return scopes

    async def handle_ui_memory_list(self, request: web.Request) -> web.Response:
        if not self._is_ui_authorized(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        scopes = self._ui_scopes()
        facts: list[dict[str, Any]] = []
        for s in scopes:
            for f in self.storage.list_facts(s["id"]):
                facts.append({
                    "scope": s["id"],
                    "category": s["category"],
                    "owner_id": s["owner_id"],
                    "scope_label": s["label"],
                    "key": f["key"],
                    "value": f["value"],
                    "updated_at": f.get("updated_at"),
                })
        return web.json_response({"ok": True, "scopes": scopes, "facts": facts})

    async def handle_ui_memory_save(self, request: web.Request) -> web.Response:
        if not self._is_ui_authorized(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
        scope = str(payload.get("scope") or "").strip()
        key = str(payload.get("key") or "").strip()
        value = str(payload.get("value") or "").strip()
        if not scope or not key or not value:
            return web.json_response({"ok": False, "error": "scope_key_value_required"}, status=400)
        old_scope = str(payload.get("old_scope") or "").strip()
        old_key = str(payload.get("old_key") or "").strip()
        if old_scope and old_key and (old_scope != scope or old_key != key):
            self.storage.forget_fact(old_scope, old_key)
        res = self.storage.remember_fact(scope, key, value, author_chat_id=self.default_chat_id or scope)
        print(f"LUMEN_UI memory_save scope={scope} key={res['key']}", flush=True)
        return web.json_response({"ok": True, "fact": res})

    async def handle_ui_memory_delete(self, request: web.Request) -> web.Response:
        if not self._is_ui_authorized(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
        scope = str(payload.get("scope") or "").strip()
        key = str(payload.get("key") or "").strip()
        if not scope or not key:
            return web.json_response({"ok": False, "error": "scope_key_required"}, status=400)
        res = self.storage.forget_fact(scope, key)
        print(f"LUMEN_UI memory_del scope={scope} key={key} deleted={res['deleted']}", flush=True)
        return web.json_response({"ok": True, **res})

    async def handle_ui_reminders_list(self, request: web.Request) -> web.Response:
        if not self._is_ui_authorized(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        seen: set[int] = set()
        items: list[dict[str, Any]] = []
        for u in self.users.list_approved_residents():
            for r in self.storage.list_reminders_for_user(u.chat_id, include_sent=False):
                rid = int(r["id"])
                if rid in seen:
                    continue
                seen.add(rid)
                t_user = self.users.get(r["target_chat_id"])
                tz = t_user.zoneinfo() if t_user else ZoneInfo(r.get("timezone") or "Europe/Kyiv")
                items.append({
                    "id": rid,
                    "text": r["text"],
                    "kind": r.get("kind") or "reminder",
                    "repeat_rule": r.get("repeat_rule") or "",
                    "action_prompt": r.get("action_prompt") or "",
                    "speak": bool(r.get("speak")),
                    "run_count": int(r.get("run_count") or 0),
                    "fire_at": int(r["fire_at"]),
                    "when_local": format_local_ts(r["fire_at"], tz),
                    "expires_local": format_local_ts(r["expires_at"], tz) if r.get("expires_at") else "",
                    "owner_id": str(r["target_chat_id"]),
                    "for_name": t_user.effective_name if t_user else r["target_chat_id"],
                })
        items.sort(key=lambda x: x["fire_at"])
        return web.json_response({"ok": True, "reminders": items})

    async def handle_ui_reminders_save(self, request: web.Request) -> web.Response:
        if not self._is_ui_authorized(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
        rid = payload.get("id")
        text = str(payload.get("text") or "").strip()
        if not text:
            return web.json_response({"ok": False, "error": "text_required"}, status=400)
        repeat_rule = str(payload.get("repeat_rule") or "").strip().lower()
        action_prompt = str(payload.get("action_prompt") or "").strip()
        speak = bool(payload.get("speak"))
        dur_raw = payload.get("duration_minutes")
        duration_min = int(dur_raw) if dur_raw not in (None, "", 0) else None
        when_raw = str(payload.get("when_local") or "").strip()
        owner_cid = str(self.default_chat_id or "")
        if not owner_cid:
            admins = self.users.list_admins()
            owner_cid = admins[0].chat_id if admins else ""
        if not owner_cid:
            return web.json_response({"ok": False, "error": "no_owner_user"}, status=400)
        owner = self.users.get(owner_cid)
        tz = owner.zoneinfo() if owner else ZoneInfo("Europe/Kyiv")
        tz_name = owner.timezone if owner else "Europe/Kyiv"

        try:
            fire_at = parse_local_datetime(when_raw, tz) if when_raw else int(time.time()) + 600
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"bad_when_local: {exc}"}, status=400)
        expires_at = (fire_at + duration_min * 60) if duration_min is not None else None

        if rid:
            existing = self.storage.get_reminder(int(rid))
            if not existing:
                return web.json_response({"ok": False, "error": "not_found"}, status=404)
            updated = self.storage.update_reminder_for_user(
                int(rid),
                str(existing["target_chat_id"]),
                text=text,
                fire_at=fire_at if when_raw else None,
                tz_name=tz_name,
                repeat_rule=repeat_rule,
                action_prompt=action_prompt,
                speak=speak,
                expires_at=expires_at,
            )
            return web.json_response({"ok": True, "reminder": updated})

        created = self.storage.create_reminder(
            target_chat_id=owner_cid,
            author_chat_id=owner_cid,
            text=text,
            fire_at=fire_at,
            tz_name=tz_name,
            repeat_rule=repeat_rule,
            action_prompt=action_prompt,
            speak=speak,
            expires_at=expires_at,
        )
        return web.json_response({"ok": True, "reminder": created})

    async def handle_ui_reminders_delete(self, request: web.Request) -> web.Response:
        if not self._is_ui_authorized(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        rid = int(request.match_info["id"])
        existing = self.storage.get_reminder(rid)
        if not existing:
            return web.json_response({"ok": False, "error": "not_found"}, status=404)
        ok = self.storage.cancel_reminder_for_user(rid, str(existing["target_chat_id"]))
        return web.json_response({"ok": ok, "id": rid})


def build_app(srv: LumenServer) -> web.Application:
    app = web.Application(client_max_size=4 * 1024 * 1024)
    app.on_startup.append(srv.on_startup)
    app.on_cleanup.append(srv.on_cleanup)
    app.router.add_get("/", srv.handle_ui_index)
    app.router.add_get("/ui", srv.handle_ui_index)
    app.router.add_get("/api/ui/memory", srv.handle_ui_memory_list)
    app.router.add_post("/api/ui/memory", srv.handle_ui_memory_save)
    app.router.add_delete("/api/ui/memory", srv.handle_ui_memory_delete)
    app.router.add_get("/api/ui/reminders", srv.handle_ui_reminders_list)
    app.router.add_post("/api/ui/reminders", srv.handle_ui_reminders_save)
    app.router.add_delete("/api/ui/reminders/{id}", srv.handle_ui_reminders_delete)
    app.router.add_get("/health", srv.handle_health)
    app.router.add_post("/ask", srv.handle_ask)
    app.router.add_post("/stt", srv.handle_stt)
    app.router.add_post("/speak", srv.handle_speak)
    app.router.add_post("/tts", srv.handle_tts)
    app.router.add_post("/news/process", srv.handle_news_process)
    app.router.add_post("/text", srv.handle_text)
    app.router.add_post("/event", srv.handle_event)
    app.router.add_post("/connector", srv.handle_connector)
    app.router.add_post("/conversation", srv.handle_conversation)
    app.router.add_get("/admin/users", srv.handle_admin_users)
    app.router.add_get("/admin/silpo/tools", srv.handle_admin_silpo_tools)
    app.router.add_post("/admin/silpo/call", srv.handle_admin_silpo_call)
    app.router.add_post("/admin/users/{chat_id}/cap", srv.handle_admin_user_cap)
    app.router.add_post("/admin/checkin", srv.handle_admin_checkin_set)
    app.router.add_get("/admin/memory", srv.handle_admin_memory_list)
    app.router.add_post("/admin/memory", srv.handle_admin_memory_set)
    app.router.add_delete("/admin/memory/{key}", srv.handle_admin_memory_delete)
    app.router.add_get("/admin/messages", srv.handle_admin_messages)
    app.router.add_post("/admin/brief", srv.handle_admin_brief)
    return app


def main() -> None:
    srv = LumenServer()
    web.run_app(build_app(srv), host="0.0.0.0", port=8010)


if __name__ == "__main__":
    main()
