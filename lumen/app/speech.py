"""Unified Speech Coordinator for Lumen.

Single point of control for all spoken output in the home:
- Priority ordering (critical > normal > low) with a single speaker lock
- Priority- and sleep-aware Gemini TTS style hints
- Optional contextual rewriting via flash-lite (aware of what is playing, time, sleep mode)
- Permanent phrase caching for repeated announcements (cache_key -> $0 on replay)
- Safe media arbitration: pause BEFORE volume change, restore volume BEFORE resuming media
  (supports both speaker groups like radio and direct speaker audiobooks with seek position)
- Optional recording of spoken announcements in household history (remember=True/False)
- Unified self-echo guard timestamp so Voice PE ignores Lumen's own announcements
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .storage import HOUSEHOLD_CHAT_ID

PRIORITY_RANK = {
    "critical": 0,
    "normal": 1,
    "low": 2,
}

DEFAULT_STYLE_HINTS = {
    "critical": "Говори чітко, зібрано та впевнено, трохи швидшим рівним темпом, без крику. Зберігай природну українську вимову.",
    "normal": "Говори спокійно, тепло і природно, у розмовному тоні. Зберігай природну українську вимову.",
    "low": "Говори м'яко, спокійно і неквапливо. Зберігай природну українську вимову.",
    "power": "Говори спокійно, коротко та ділово, без зайвих емоцій. Зберігай природну українську вимову.",
    "news": "Читай нейтрально, сухо і чітко, як диктор радіоновин. Рівний фактичний темп, без подкаст-інтонацій і театральності. Зберігай природну українську вимову.",
    "weather": "Говори свіжо, стримано-дружньо та ділово. Зберігай природну українську вимову.",
    "calendar": "Говори свіжо, стримано-дружньо та ділово. Зберігай природну українську вимову.",
    "reminder": "Говори доброзичливо та чітко, з легким акцентом на дії. Зберігай природну українську вимову.",
    "arrive": "Говори тепло, невимушено та коротко. Зберігай природну українську вимову.",
    "service": "Говори ультра-коротко, нейтрально і по-діловому. Зберігай природну українську вимову.",
    "book": "Читай плавно, тепло та рівно, як спокійний диктор аудіокниги без перегравання. Зберігай природну українську вимову.",
}


def normalize_priority(value: str | None) -> str:
    p = str(value or "normal").strip().lower()
    if p in ("urgent", "high", "alert", "emergency", "critical"):
        return "critical"
    if p in ("low", "quiet", "background", "info"):
        return "low"
    return "normal"


def resolve_style_hint(
    priority: str = "normal",
    source: str = "automation",
    sleeping: bool = False,
    explicit_hint: str = "",
) -> str:
    clean_explicit = str(explicit_hint or "").strip()
    if clean_explicit:
        return clean_explicit
    if source in DEFAULT_STYLE_HINTS:
        base = DEFAULT_STYLE_HINTS[source]
    else:
        base = DEFAULT_STYLE_HINTS.get(normalize_priority(priority), DEFAULT_STYLE_HINTS["normal"])
    if sleeping and normalize_priority(priority) != "critical":
        base += " Говори тихіше та м'якше, зараз ніч."
    return base


def phrase_cache_filename(cache_key: str, text: str, voice: str, model: str) -> str:
    safe_key = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(cache_key or "").strip())[:40].strip("_")
    digest = hashlib.sha1(f"{voice}|{model}|{text}".encode("utf-8")).hexdigest()[:12]
    prefix = f"phrase_{safe_key}_{digest}" if safe_key else f"phrase_{digest}"
    return f"{prefix}.mp3"


@dataclass
class SpeechRequest:
    text: str
    source: str = "automation"
    priority: str = "normal"
    contextual: bool = False
    cache_key: str = ""
    style_hint: str = ""
    speaker: str = ""
    voice: str = ""
    remember: bool = True
    allow_while_sleeping: bool = False
    play: bool = True
    pre_synthesized_media: tuple[str, str] | None = None
    skip_media_restore: bool = False
    created_at: float = field(default_factory=time.time)


@dataclass
class MediaSnapshot:
    entity_id: str
    content_id: str
    content_type: str
    position: float = 0.0
    duration: float = 0.0


@dataclass
class TvSnapshot:
    entity_id: str
    action: str  # "pause" or "mute"


class SpeechCoordinator:
    """Serializes speaker announcements with media arbitration, caching, and echo guard."""

    def __init__(
        self,
        *,
        synthesize_fn: Callable[[str, str, str, str], Awaitable[tuple[str, str]]],
        ha_getter: Callable[[], Any],
        storage: Any,
        speaker_entity: str,
        speaker_group_entity: str = "",
        tv_entity: str = "",
        tv_remote_entity: str = "",
        tts_voice: str = "Milo",
        tts_model: str = "gemini-3.8-flash-lite-tts",
        media_dir: str = "/media/lumen_tts",
        rewrite_fn: Callable[[str, dict[str, Any]], Awaitable[str]] | None = None,
        apply_volume_fn: Callable[[str, str], Awaitable[float | None]] | None = None,
        restore_volume_fn: Callable[[float | None], Awaitable[None]] | None = None,
        is_sleeping_fn: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self._synthesize_fn = synthesize_fn
        self._ha_getter = ha_getter
        self.storage = storage
        self.speaker_entity = speaker_entity
        self.speaker_group_entity = speaker_group_entity
        self.tv_entity = tv_entity
        self.tv_remote_entity = tv_remote_entity
        self.tts_voice = tts_voice
        self.tts_model = tts_model
        self.media_dir = media_dir
        self._rewrite_fn = rewrite_fn
        self._apply_volume_fn = apply_volume_fn
        self._restore_volume_fn = restore_volume_fn
        self._is_sleeping_fn = is_sleeping_fn

        self._lock = asyncio.Lock()
        self.is_speaking: bool = False
        self.cooldown_until: float = 0.0
        self.last_spoken_text: str = ""
        self.last_spoken_ts: float = 0.0
        self.last_spoken_source: str = ""
        self._paused_media: MediaSnapshot | None = None
        self._paused_tv: TvSnapshot | None = None
        self._pending_restore_task: asyncio.Task | None = None
        self.pending_restore_delay: float = 20.0

    def should_ignore_echo(self) -> bool:
        return bool(self.is_speaking or time.time() < self.cooldown_until)

    async def snapshot_media(self, speaker: str) -> MediaSnapshot | None:
        ha = self._ha_getter()
        if not ha:
            return None
        candidates: list[str] = []
        if self.speaker_group_entity:
            candidates.append(self.speaker_group_entity)
        if speaker and speaker not in candidates:
            candidates.append(speaker)
        for target in candidates:
            try:
                st, attrs = await ha.get_entity_attrs(target)
                if st not in ("playing", "buffering"):
                    continue
                cid = str(attrs.get("media_content_id") or "").strip()
                if not cid or "phrase_" in cid:
                    continue
                # Skip short conversation TTS clips, but keep audiobooks (book_*.mp3)!
                if "lumen_tts" in cid and "book_" not in cid:
                    continue
                ctype = str(attrs.get("media_content_type") or "audio/mp3").strip()
                pos = float(attrs.get("media_position") or 0.0)
                dur = float(attrs.get("media_duration") or 0.0)
                print(
                    f"LUMEN_SPEECH media_saved target={target} type={ctype} pos={pos:.1f} dur={dur:.1f} id={cid[:100]}",
                    flush=True,
                )
                return MediaSnapshot(entity_id=target, content_id=cid, content_type=ctype, position=pos, duration=dur)
            except Exception as exc:
                print(f"LUMEN_SPEECH media_save_err target={target} err={exc}", flush=True)
        return None

    async def pause_media(self, snap: MediaSnapshot | None) -> None:
        ha = self._ha_getter()
        if not ha or not snap:
            return
        try:
            await ha.pause_media(snap.entity_id)
            for _ in range(10):
                await asyncio.sleep(0.15)
                if await ha.get_entity_state(snap.entity_id) not in ("playing", "buffering"):
                    break
            # Let Cast audio buffer drain before raising TTS volume (prevents radio volume spike)
            await asyncio.sleep(0.55)
        except Exception as exc:
            print(f"LUMEN_SPEECH media_pause_err target={snap.entity_id} err={exc}", flush=True)

    async def restore_media(self, snap: MediaSnapshot | None) -> None:
        ha = self._ha_getter()
        if not ha or not snap:
            return
        try:
            await ha.play_media_url(snap.entity_id, snap.content_id, media_type=snap.content_type)
            if snap.duration > 0 and snap.position > 5.0 and snap.position < (snap.duration - 2.0):
                for _ in range(15):
                    await asyncio.sleep(0.3)
                    if await ha.get_entity_state(snap.entity_id) in ("playing", "buffering"):
                        break
                try:
                    await ha.seek_media(snap.entity_id, snap.position)
                    print(f"LUMEN_SPEECH media_seek target={snap.entity_id} pos={snap.position:.1f}", flush=True)
                except Exception as exc:
                    print(f"LUMEN_SPEECH media_seek_err target={snap.entity_id} err={exc}", flush=True)
            print(f"LUMEN_SPEECH media_restored target={snap.entity_id} id={snap.content_id[:100]}", flush=True)
        except Exception as exc:
            print(f"LUMEN_SPEECH media_restore_err target={snap.entity_id} err={exc}", flush=True)

    def _get_cached_phrase(self, cache_key: str, text: str, voice: str) -> tuple[str, str] | None:
        if not cache_key or not os.path.isdir(self.media_dir):
            return None
        fname = phrase_cache_filename(cache_key, text, voice, self.tts_model)
        fpath = os.path.join(self.media_dir, fname)
        if os.path.isfile(fpath) and os.path.getsize(fpath) > 256:
            return f"media-source://media_source/local/lumen_tts/{fname}", "audio/mpeg"
        return None

    async def snapshot_tv(self) -> TvSnapshot | None:
        ha = self._ha_getter()
        if not ha or not (self.tv_entity or self.tv_remote_entity):
            return None
        try:
            st_tv, attrs_tv = ("unknown", {})
            st_rem, attrs_rem = ("unknown", {})
            if self.tv_entity:
                st_tv, attrs_tv = await ha.get_entity_attrs(self.tv_entity)
            if self.tv_remote_entity:
                st_rem, attrs_rem = await ha.get_entity_attrs(self.tv_remote_entity)
        except Exception as exc:
            print(f"LUMEN_SPEECH tv_save_err={exc}", flush=True)
            return None

        rem_alive = bool(self.tv_remote_entity) and st_rem not in ("unknown", "unavailable", "off", "standby")
        control_target = self.tv_remote_entity if rem_alive else (self.tv_entity or self.tv_remote_entity)
        if not control_target:
            return None

        is_playing = st_tv in ("playing", "buffering") or st_rem in ("playing", "buffering")
        is_on = is_playing or st_tv in ("on", "paused", "idle") or rem_alive
        was_muted = bool(attrs_rem.get("is_volume_muted")) if rem_alive else bool(attrs_tv.get("is_volume_muted"))

        if is_playing:
            print(f"LUMEN_SPEECH tv_saved target={control_target} action=pause", flush=True)
            return TvSnapshot(entity_id=control_target, action="pause")
        if is_on and not was_muted:
            print(f"LUMEN_SPEECH tv_saved target={control_target} action=mute", flush=True)
            return TvSnapshot(entity_id=control_target, action="mute")
        return None

    async def pause_tv(self, tv_snap: TvSnapshot | None) -> None:
        ha = self._ha_getter()
        if not ha or not tv_snap:
            return
        try:
            if tv_snap.action == "pause":
                await ha.pause_media(tv_snap.entity_id)
            else:
                await ha.set_mute(tv_snap.entity_id, True)
            print(f"LUMEN_SPEECH tv_suspended target={tv_snap.entity_id} action={tv_snap.action}", flush=True)
        except Exception as exc:
            print(f"LUMEN_SPEECH tv_pause_err target={tv_snap.entity_id} err={exc}", flush=True)

    async def restore_tv(self, tv_snap: TvSnapshot | None) -> None:
        ha = self._ha_getter()
        if not ha or not tv_snap:
            return
        try:
            if tv_snap.action == "pause":
                await ha.resume_media(tv_snap.entity_id)
            else:
                await ha.set_mute(tv_snap.entity_id, False)
            print(f"LUMEN_SPEECH tv_restored target={tv_snap.entity_id} action={tv_snap.action}", flush=True)
        except Exception as exc:
            print(f"LUMEN_SPEECH tv_restore_err target={tv_snap.entity_id} err={exc}", flush=True)

    def _cancel_pending_restore(self) -> None:
        if self._pending_restore_task is not None and not self._pending_restore_task.done():
            self._pending_restore_task.cancel()
        self._pending_restore_task = None

    def _schedule_pending_restore(self) -> None:
        self._cancel_pending_restore()
        if self._paused_media is None and self._paused_tv is None:
            return

        async def _watchdog() -> None:
            try:
                await asyncio.sleep(self.pending_restore_delay)
                async with self._lock:
                    media = self._paused_media
                    tv = self._paused_tv
                    self._paused_media = None
                    self._paused_tv = None
                    if media or tv:
                        print("LUMEN_SPEECH auto_restore_after_idle", flush=True)
                        await self.restore_media(media)
                        await self.restore_tv(tv)
            except asyncio.CancelledError:
                return

        try:
            self._pending_restore_task = asyncio.create_task(_watchdog())
        except RuntimeError:
            self._pending_restore_task = None

    async def speak(self, req: SpeechRequest) -> dict[str, Any]:
        t0 = time.monotonic()
        prio = normalize_priority(req.priority)
        speaker = str(req.speaker or self.speaker_entity or "").strip()
        voice = str(req.voice or self.tts_voice or "Milo").strip()
        raw_text = str(req.text or "").strip()
        if not raw_text:
            return {"ok": False, "error": "empty_text", "played": False}

        sleeping = False
        if self._is_sleeping_fn is not None:
            try:
                sleeping = bool(await self._is_sleeping_fn())
            except Exception:
                sleeping = False

        if sleeping and prio == "low" and not req.allow_while_sleeping:
            print(f"LUMEN_SPEECH skipped=sleeping source={req.source} prio={prio}", flush=True)
            return {"ok": True, "played": False, "skipped": "sleeping", "text": raw_text}

        async with self._lock:
            self._cancel_pending_restore()
            final_text = raw_text
            snap: MediaSnapshot | None = self._paused_media
            tv_snap: TvSnapshot | None = self._paused_tv
            if req.play and speaker:
                if snap is None:
                    snap = await self.snapshot_media(speaker)
                if tv_snap is None:
                    tv_snap = await self.snapshot_tv()

            # Optional contextual rewrite (skipped for critical alerts so they stay instant!)
            if req.contextual and prio != "critical" and self._rewrite_fn is not None:
                ctx = {
                    "source": req.source,
                    "priority": prio,
                    "sleeping": sleeping,
                    "playing_media": snap.content_id if snap else "",
                    "playing_book": bool(snap and "book_" in snap.content_id),
                    "last_spoken": self.last_spoken_text if (time.time() - self.last_spoken_ts) < 600 else "",
                }
                try:
                    rewritten = (await self._rewrite_fn(raw_text, ctx)).strip()
                    if rewritten:
                        final_text = rewritten
                except Exception as exc:
                    print(f"LUMEN_SPEECH rewrite_err={exc}", flush=True)

            style_hint = resolve_style_hint(
                priority=prio,
                source=req.source,
                sleeping=sleeping,
                explicit_hint=req.style_hint,
            )

            synth_ms = 0
            cached_hit = False
            if req.pre_synthesized_media is not None:
                media_id, media_type = req.pre_synthesized_media
            else:
                cached = self._get_cached_phrase(req.cache_key, final_text, voice)
                if cached is not None:
                    media_id, media_type = cached
                    cached_hit = True
                else:
                    ts_start = time.monotonic()
                    media_id, media_type = await self._synthesize_fn(final_text, style_hint, voice, req.cache_key)
                    synth_ms = int((time.monotonic() - ts_start) * 1000)

            played = False
            if req.play and speaker:
                ha = self._ha_getter()
                self.is_speaking = True
                prev_vol: float | None = None
                try:
                    # 1. Pause active media and TV FIRST so volume change never spikes audio!
                    if self._paused_media is None:
                        await self.pause_media(snap)
                    if self._paused_tv is None:
                        await self.pause_tv(tv_snap)
                    # 2. Apply target volume
                    if self._apply_volume_fn is not None:
                        prev_vol = await self._apply_volume_fn(speaker, prio)
                    # 3. Play TTS audio
                    await ha.play_media_url(speaker, media_id, media_type=media_type)
                    played = True
                    # 4. Wait until playback starts and finishes
                    started = False
                    for _ in range(20):
                        await asyncio.sleep(0.35)
                        if await ha.get_entity_state(speaker) in ("playing", "buffering"):
                            started = True
                            break
                    if started:
                        waited = 0.0
                        while waited < 120.0:
                            await asyncio.sleep(0.6)
                            waited += 0.6
                            if await ha.get_entity_state(speaker) not in ("playing", "buffering"):
                                break
                finally:
                    # 5. Restore quiet volume FIRST
                    if self._restore_volume_fn is not None:
                        await self._restore_volume_fn(prev_vol)
                    # 6. Restore previous radio/group or audiobook (with seek!) and TV
                    if req.skip_media_restore:
                        self._paused_media = snap
                        self._paused_tv = tv_snap
                        self._schedule_pending_restore()
                    else:
                        await self.restore_media(snap)
                        await self.restore_tv(tv_snap)
                        self._paused_media = None
                        self._paused_tv = None
                    self.is_speaking = False
                    self.cooldown_until = time.time() + 1.5

            if req.remember and self.storage is not None and final_text:
                try:
                    self.storage.add_message(HOUSEHOLD_CHAT_ID, "model", f"[voice:{req.source}] {final_text}")
                except Exception as exc:
                    print(f"LUMEN_SPEECH remember_err={exc}", flush=True)

            self.last_spoken_text = final_text
            self.last_spoken_ts = time.time()
            self.last_spoken_source = req.source
            total_ms = int((time.monotonic() - t0) * 1000)
            print(
                f"LUMEN_SPEECH done source={req.source} prio={prio} voice={voice} cached={cached_hit} "
                f"remember={req.remember} played={played} synth_ms={synth_ms} total_ms={total_ms}",
                flush=True,
            )
            return {
                "ok": True,
                "played": played,
                "text": final_text,
                "voice": voice,
                "priority": prio,
                "source": req.source,
                "cached": cached_hit,
                "media_id": media_id,
                "media_type": media_type,
                "synth_ms": synth_ms,
                "total_ms": total_ms,
            }
