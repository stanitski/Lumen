"""Lightweight JSON-based i18n helper for Lumen (supports en, uk, and community PRs)."""
from __future__ import annotations

import json
import os
from typing import Any

LOCALES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "locales")
SUPPORTED_LANGS = ("en", "uk")
DEFAULT_LANG = "en"

_CACHE: dict[str, dict[str, str]] = {}


def normalize_lang(lang: str | None) -> str:
    raw = str(lang or "").strip().lower()
    if raw in ("uk", "ua", "ukr", "ukrainian") or raw.startswith("uk-"):
        return "uk"
    if raw in ("en", "eng", "english") or raw.startswith("en-"):
        return "en"
    if raw in SUPPORTED_LANGS:
        return raw
    return DEFAULT_LANG


def _load_locale(lang: str) -> dict[str, str]:
    code = normalize_lang(lang)
    if code in _CACHE:
        return _CACHE[code]
    path = os.path.join(LOCALES_DIR, f"{code}.json")
    data: dict[str, str] = {}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
            if isinstance(parsed, dict):
                data = {str(k): str(v) for k, v in parsed.items()}
        except Exception:
            data = {}
    _CACHE[code] = data
    return data


def t(key: str, lang: str | None = None, **kwargs: Any) -> str:
    """Translate a key into the requested language with English fallback."""
    code = normalize_lang(lang)
    val = _load_locale(code).get(key)
    if val is None and code != DEFAULT_LANG:
        val = _load_locale(DEFAULT_LANG).get(key)
    if val is None:
        return key
    if kwargs:
        try:
            return val.format(**kwargs)
        except Exception:
            return val
    return val


def cap_label(cap: str, lang: str | None = None) -> str:
    return t(f"cap.{cap}", lang)


def load_guide_text(lang: str | None = None) -> str:
    code = normalize_lang(lang)
    candidates = [
        os.path.join(LOCALES_DIR, "guide", f"{code}.md"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "lumen_guide.md"),
        os.path.join(LOCALES_DIR, "guide", f"{DEFAULT_LANG}.md"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    return fh.read()
            except OSError:
                continue
    return ""
