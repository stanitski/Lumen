# Lumen for Home Assistant

[🇺🇦 Українська версія](README.uk.md)

**Lumen** is a self-hosted, multi-user AI brain for **Home Assistant** powered by the **Gemini API**. It runs 24/7 as a local add-on (`http://local-lumen:8010`) with a direct Telegram bot, an Assist/ESPHome voice agent (`lumen_conversation`), and a single lightweight `POST /ask` endpoint for smart home automations.

> **Why Lumen?** Instead of scattering API keys across multiple integrations, Lumen centralizes chat, voice, smart-home tools, audiobooks, spaced-repetition study, news filtering, camera checks, and **per-user token & USD cost tracking** in one place.

---

## Screenshots

| Permissions Card (`/users`) | Token & Cost Tracking (`/tokens`) | Shared Audiobooks (`/books`) |
| :---: | :---: | :---: |
| ![Permissions Card](docs/screenshots/users-card.jpg) | ![Token & Cost Tracking](docs/screenshots/tokens-report.jpg) | ![Shared Audiobooks](docs/screenshots/audiobook-player.jpg) |

---

## Features

- **Direct Telegram Bot (multi-user & role-based)**
  - Self-registration with admin approval.
  - Clean 12-button **`/users`** permissions card (`Resident` / `Guest` presets, per-entity/area `/deny` & `/allow`, `/link` to `person.*`).
  - Baseline features (`profile`, `memory`, `reminders`, `/study`, web search, image generation) work out of the box for every approved user.
  - Strictly private chat history per user.
- **3-Tier Memory**
  - `personal` (long-term facts), `short_term` (~7 days notes for meals/plans/workouts), and `household` (shared home memory).
- **Internationalization (`i18n`: EN + UK)**
  - Default language is `en`; switch globally in `config.json` (`"language": "en" | "uk"`) or per user with **`/lang en`** / **`/lang uk`**.
  - Easy to add new languages by dropping a JSON file in `lumen/app/locales/`.
- **Shared Family Audiobook Library (`/books`)**
  - Supports `.epub`, `.fb2`, and `.txt` with **personal bookmarks per listener**.
  - Powered by **Gemini Flash-Lite TTS** (configurable voice, default `Enzo`) with RIFF/C2PA stripping, smooth fade edges, and compact **48 kbps MP3** encoding via `ffmpeg`.
  - **Permanent shared chapter cache** (`/media/lumen_tts/book_*.mp3`) — replays and other household members cost **$0**.
  - Plays on your Home Assistant Cast speaker and always sends a copy to Telegram so you can rewind or resume after interruptions.
  - Chapter cap (max 3 chapters per request) prevents accidental runaway TTS spend.
  - Strictly **spoiler-free** recap & scene search.
- **Spaced-Repetition Study Tutor (`/study`)**
  - Leitner SRS (`1 → 2 → 4 → 7 → 14 → 30 days`), streak tracking, text & voice practice, and 3 paces (`Blitz`, `10 min`, `25 min`).
- **Smart Token & Cost Optimization**
  - Rolling conversation summary via `flash-lite` keeps chat prompts lean.
  - `flash-lite` thinking router dynamically sets `thinkingBudget` (`FAST=0`, `THINK=1024`, `FALLBACK=256`).
  - **`/tokens`** (`/usage`) shows Gemini usage and **estimated USD cost per user** (today, current month, 7 days).
- **Household Communication & Polls**
  - Send messages/instructions to a specific resident or everyone (`"all"` excludes author).
  - Interactive Telegram polls with automatic summary to the author once everyone votes.
- **Self-Contained Full Voice Stack (No Nabu Casa Required!)**
  - **Custom offline wake word `"Hey Lumen"`** (`microWakeWord` v2) for Home Assistant Voice PE (`probability_cutoff: 0.95`).
  - **Built-in STT (`stt.lumen` / `POST /stt`)** powered by Gemini `flash-lite` — works in any language with zero Nabu Casa subscription.
  - **Offline Speaker Identification (`Voice ID`)** powered by `sherpa-onnx` (~29 MB CAM++ ONNX model, stores only compact embeddings in SQLite). Enroll directly from your **Voice PE microphone** via `/voice enroll` (quiet 3-sample flow!).
  - **Personal Routing & Safe Guest Fallback:** recognized residents get their personal memory, health, and books; unknown voices/guests safely fall back to the shared `household` profile.
  - **Telegram Voice Mirroring (`voice_mirror_to_telegram`):** recognized voice conversations are mirrored straight to that resident's Telegram chat (`0` extra tokens) so answers, numbers, and lists are always at hand.
  - **TTS Self-Echo Guard & Concise Voice Mode:** ignores its own speaker output and automatically asks Gemini for crisp 1–2 sentence spoken answers (keeps full reasoning & web search!).
- **Event-Driven HA Automations (`POST /event`) & Unified `SpeechCoordinator` (`POST /speak`)**
  - **Single brain, single voice:** Home Assistant automations simply send raw events via `rest_command.lumen_event` (`202 Accepted` immediately). No TTS or LLM sprawl in HA YAML.
  - **Reflex + background thinking:** critical events (`air_raid_alert`, `power_lost`, `power_restored`, `tsun_overload`) immediately speak a cached phrase via `SpeechCoordinator`, then Lumen evaluates context (memory, calendar, battery/power state) and either stays `SILENT`, saves context, speaks a concise follow-up, or triggers HA actions.
  - **Smart media & TV arbitration:** pauses/mutes music, speaker groups, audiobooks (with seek position!), and optional TV/YouTube (`tv_entity` / `tv_remote_entity`) **before** raising volume, drains the Cast buffer, restores volume, and resumes playback. Supports `skip_media_restore` for multi-item news with a **20 s idle auto-restore watchdog**.
  - **Deferred media start:** actions like `script.radio` triggered during a `good_morning` brief automatically run **after** Lumen finishes speaking.
  - **Per-category `/tokens` report:** tracks spend for Audiobooks, News, Home events, Voice, and Chat separately (month + today in parentheses).
  - **Optional local GPU audiobook mode (`Studio / Narrator`):** pair with `tools/local_tts_server.py` (`book_tts_url`) to switch individual books in `/books` between Gemini Studio voice and local GPU TTS, with chapter / `±20 min` navigation arrows and auto-pinned latest MP3.
- **Unified Lightweight `POST /ask` Endpoint + Blueprints**
  - Single endpoint on `flash-lite` (no history/tools) supporting `response_format: "text"` or `"json"`.
  - Ready-to-use Home Assistant blueprints for weather, calendar, welcome-home greetings, RSS news filtering, and smart camera motion alerts.
- **Optional Integrations**
  - Read-only Telegram channel reader via Telethon (`telegram_api_id` / `telegram_api_hash`).
  - Grocery MCP client example (`silpo_mcp.py` included as a reference for building your own store MCP connector).

---

## Quick Start

### 1. Add Add-on Repository in Home Assistant
1. Go to **Settings → Add-ons → Add-on Store → ⋮ → Repositories**.
2. Add:
   ```text
   https://github.com/stanitski/Lumen
   ```
3. Install **Lumen** and wait for the build to complete.

### 2. Create Config & Secrets
In `/addon_configs/local_lumen/` (or `/app_configs/local_lumen/`):
- Copy [`examples/config.example.json`](examples/config.example.json) → `config.json` and adjust `language`, models, `tts_voice`, `speaker_entity`, `owner_display_name`, and optional `todo.*` / `health_sensors`. See [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) for the full reference.
- Copy [`examples/secrets.example.json`](examples/secrets.example.json) → `secrets.json` (`chmod 600`) and fill in:
  - `gemini_api_key` (from Google AI Studio)
  - `telegram_bot_token` (from `@BotFather`)
  - `default_telegram_chat_id` (your Telegram numeric user ID)
  - `lumen_callback_webhook_id` (any random secret string)

Start the **Lumen** add-on and check the logs for:
```text
LUMEN started version=3.5.0 lang=en ...
```

### 3. (Optional) Self-Contained Voice, STT, Wake Word & Voice ID
Lumen is **fully self-contained out of the box** — one Gemini API key powers chat, **speech-to-text (`stt.lumen`)**, and natural speech (**`tts_provider: "gemini"`**, default voice `Enzo`). No Nabu Casa, `tts.piper`, or custom announcement scripts are required:
- Add [`examples/rest_commands.yaml`](examples/rest_commands.yaml) to call **`POST /ask`** (text/JSON) and **`POST /tts`** (speaks via built-in Gemini TTS on any `media_player.*` speaker, automatically tracked in `/tokens`).
- **Voice Agent + STT (`lumen_conversation`):** Copy `custom_components/lumen_conversation/` into `/config/custom_components/`, restart HA, and add the **Lumen** integration in **Settings → Devices & Services**. It registers both **`conversation.lumen`** and **`stt.lumen`**.
- **Assist Pipeline:** Go to **Settings → Voice assistants → Lumen** and select **Lumen** for both **Conversation agent** and **Speech-to-text (STT)**.
- **Want to use your own free/local HA TTS instead?** You can optionally set `"announce_script": "script.your_script"` in `config.json` (e.g. using `tts.piper` or another Home Assistant `tts.*` engine).
- **Offline Voice ID:** Set `"voice_id_enabled": true` in `config.json`, send `/voice enroll` in Telegram, and speak 3 short phrases directly into Voice PE (see [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) for tuning & tips).

### 4. (Optional) Import Ready-to-Use Blueprints
Import any blueprint from [`blueprints/automation/lumen/`](blueprints/automation/lumen/):
- `weather_summary.yaml`
- `calendar_summary.yaml`
- `arrive_home_greeting.yaml`
- `news_filter.yaml` *(edit your news preferences directly in the HA UI! See [`docs/NEWS_PIPELINE.md`](docs/NEWS_PIPELINE.md) for the full RSS → filter → morning TTS diagram.)*
- `camera_motion_alert.yaml`

### 5. (Optional) Custom Wake Word: "Hey Lumen"
A pre-trained `microWakeWord` v2 model for **Home Assistant Voice PE** is included in [`wake_words/`](wake_words/) — **and ready-to-flash generic firmware binaries (no Wi-Fi/secrets, no compiling needed!) are attached to the [latest GitHub Release](https://github.com/stanitski/Lumen/releases/latest):**
- `home-assistant-voice-lumen.factory.bin` *(for first-time USB-C flashing via Chrome/ESP Web Tools or `esptool`)*
- `home-assistant-voice-lumen.ota.bin` *(for wireless OTA flashing)*

Or, if you manage your Voice PE inside ESPHome Builder, just add this to its YAML and flash over Wi-Fi (OTA):
```yaml
micro_wake_word:
  models:
    - model: https://raw.githubusercontent.com/stanitski/Lumen/main/wake_words/hey_lumen.json
      id: hey_lumen
```
> **Low-RAM tip (HA Green / Raspberry Pi):** if ESPHome crashes with `Killed signal terminated program cc1plus`, add `compile_process_limit: 1` under `esphome:` or compile on a desktop PC (`esphome run`, ~4 min first build, ~45 s subsequent OTA updates). See [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) for the full guide.

---

## Architecture Overview

```text
Telegram Users ──► tg_bot.py ──┐
HA Voice (Assist) ──────────────┼──► Lumen Add-on (aiohttp :8010) ──► Gemini API
HA Blueprints (POST /ask) ─────┘        ├── SQLite (users, memory, books, study, tokens)
                                        ├── /media/lumen_tts (permanent MP3 cache, 48k)
                                        └── Home Assistant API & WebSocket
```

---

## Support the Project

Lumen is free and open-source under the [MIT License](LICENSE).
If it saves you time or makes your smart home smarter, you can support future development:

- **Buy Me a Coffee (International):** [buymeacoffee.com/stanitski](https://buymeacoffee.com/stanitski)
- **Monobank Jar (Ukraine):** [Support Lumen on Monobank](https://send.monobank.ua/jar/2rKAQAho8X)
- **GitHub Stars:** Star this repo to help others discover Lumen!

---

## Roadmap
- [ ] Optional WhatsApp Cloud API messenger adapter (`adapters/whatsapp.py`)
- [ ] Generic configurable HTTP/JSON-RPC MCP connector for any grocery/service store
- [ ] Community translations (`es`, `pl`, `de`, `fr`) — PRs welcome!
- [ ] Optional per-user monthly USD soft alerts & budgets
