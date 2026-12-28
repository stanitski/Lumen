"""Event intake helpers for Lumen's unified HA -> Lumen event architecture.

Golden rule:
- Home Assistant detects raw events and sends them to POST /event.
- For critical events, Lumen can immediately speak a short cached reflex phrase
  ("підкірка") while processing the event in the background with full context.
- During background processing, Lumen may silently remember context (replying
  with SILENT), execute HA tools, speak a short contextual follow-up via
  SpeechCoordinator, and/or notify the admin in Telegram.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .speech import normalize_priority

CRITICAL_EVENTS = frozenset({
    "air_raid_alert",
    "air_raid_clear",
    "power_lost",
    "power_restored",
    "safety_plan_checkin",
    "safety_plan_reminder",
    "safety_plan_emergency",
    "tsun_overload",
})

DEFAULT_INSTANT_PHRASES: dict[str, dict[str, str]] = {
    "uk": {
        "air_raid_alert": "Увага! Повітряна тривога.",
        "air_raid_clear": "Відбій повітряної тривоги.",
        "power_lost": "Зникло зовнішнє живлення. Перейшли на резерв.",
        "power_restored": "Зовнішнє живлення відновлено.",
        "tsun_overload": "Увага! Перевантаження батареї.",
    },
    "en": {
        "air_raid_alert": "Attention! Air raid alert.",
        "air_raid_clear": "Air raid alert is over.",
        "power_lost": "External power lost. Switched to backup.",
        "power_restored": "External power restored.",
        "tsun_overload": "Warning! Battery overload.",
    },
}

_SILENT_RE = re.compile(r"^[\s`*_\[\]\(\)\"'.,!?:;-]*silent[\s`*_\[\]\(\)\"'.,!?:;-]*$", re.IGNORECASE)


def normalize_event_name(value: str | None) -> str:
    raw = str(value or "").strip().lower()
    raw = re.sub(r"[^a-z0-9_.-]+", "_", raw)
    return raw.strip("_.")[:64]


def resolve_event_priority(event_name: str, explicit_priority: str | None = None) -> str:
    if explicit_priority and str(explicit_priority).strip():
        return normalize_priority(explicit_priority)
    if event_name in CRITICAL_EVENTS:
        return "critical"
    return "normal"


def resolve_instant_phrase(
    event_name: str,
    *,
    lang: str = "uk",
    priority: str = "normal",
    explicit_text: str = "",
) -> str:
    clean = str(explicit_text or "").strip()
    if clean:
        return clean
    if normalize_priority(priority) != "critical" and event_name not in CRITICAL_EVENTS:
        return ""
    table = DEFAULT_INSTANT_PHRASES.get(lang) or DEFAULT_INSTANT_PHRASES["en"]
    return table.get(event_name, "")


def is_silent_reply(text: str | None) -> bool:
    clean = str(text or "").strip()
    if not clean:
        return True
    return bool(_SILENT_RE.match(clean))


def build_event_prompt(
    event_name: str,
    data: dict[str, Any] | None = None,
    *,
    priority: str = "normal",
    reflex_spoken: str = "",
    source: str = "home_assistant",
    lang: str = "uk",
) -> str:
    payload_str = json.dumps(data or {}, ensure_ascii=False)
    if len(payload_str) > 3000:
        payload_str = payload_str[:3000] + "..."

    if lang == "uk":
        reflex_line = (
            f'Миттєва фраза ВЖЕ озвучена вголос: "{reflex_spoken}". НЕ повторюй її — додай лише реально корисний контекст або поверни SILENT.\n'
            if reflex_spoken
            else "Ще нічого не озвучувалось.\n"
        )
        return (
            f"[ПОДІЯ ДОМУ]\n"
            f"event: {event_name}\n"
            f"priority: {priority}\n"
            f"source: {source}\n"
            f"data: {payload_str}\n"
            f"{reflex_line}\n"
            f"Інструкція:\n"
            f"1. Перевір релевантний контекст (твоя пам'ять і побажання мешканців, час доби, календар, стан батарей/світла в HA якщо доречно).\n"
            f"2. Якщо подію варто просто тихо запам'ятати (або зараз ніч і про таке просили не будити, або немає що додати до вже сказаної фрази) — "
            f"збережи потрібний факт через save_memory (за потреби) і дай відповідь РІВНО одним словом: SILENT\n"
            f"3. Якщо варто щось сказати вголос — дай коротку, живу й конкретну відповідь (1–3 речення, без markdown і емодзі)."
        )

    reflex_line = (
        f'An instant phrase was ALREADY spoken: "{reflex_spoken}". Do NOT repeat it — only add genuinely useful context or reply SILENT.\n'
        if reflex_spoken
        else "Nothing has been spoken yet.\n"
    )
    return (
        f"[HOME EVENT]\n"
        f"event: {event_name}\n"
        f"priority: {priority}\n"
        f"source: {source}\n"
        f"data: {payload_str}\n"
        f"{reflex_line}\n"
        f"Instructions:\n"
        f"1. Check relevant context (memory/preferences, time of day, calendar, HA battery/power state if relevant).\n"
        f"2. If this should only be silently noted (e.g. quiet hours, user asked not to announce this, or nothing useful to add) — "
        f"save any needed fact via save_memory (if appropriate) and reply with EXACTLY one word: SILENT\n"
        f"3. Otherwise, reply with a short, natural, useful spoken message (1–3 sentences, no markdown or emojis)."
    )
