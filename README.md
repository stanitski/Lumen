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
LUMEN started version=3.3.0 lang=en ...
```

### 3. (Optional) Self-Contained Voice & Announcements
Lumen is **fully self-contained out of the box** — one Gemini API key powers both reasoning and natural speech (`tts_provider: "gemini"`, default voice `Enzo`). No `tts.piper`, Nabu Casa, or custom announcement scripts are required:
- Add [`examples/rest_commands.yaml`](examples/rest_commands.yaml) to call **`POST /ask`** (text/JSON) and **`POST /tts`** (speaks via built-in Gemini TTS on any `media_player.*` speaker, automatically tracked in `/tokens`).
- **Voice Agent (`lumen_conversation`):** Copy `custom_components/lumen_conversation/` into `/config/custom_components/`, restart HA, and add the **Lumen** integration in **Settings → Devices & Services**.
- **Want to use your own free/local HA TTS instead?** You can optionally set `"announce_script": "script.your_script"` in `config.json` (e.g. using `tts.piper` or another Home Assistant `tts.*` engine).

### 4. (Optional) Import Ready-to-Use Blueprints
Import any blueprint from [`blueprints/automation/lumen/`](blueprints/automation/lumen/):
- `weather_summary.yaml`
- `calendar_summary.yaml`
- `arrive_home_greeting.yaml`
- `news_filter.yaml` *(edit your news preferences directly in the HA UI! See [`docs/NEWS_PIPELINE.md`](docs/NEWS_PIPELINE.md) for the full RSS → filter → morning TTS diagram.)*
- `camera_motion_alert.yaml`

### 5. (Optional) Custom Wake Word: "Hey Lumen"
A pre-trained `microWakeWord` v2 model for **Home Assistant Voice PE** is included in [`wake_words/`](wake_words/)!
Add this to your Voice PE ESPHome YAML, flash over Wi-Fi (OTA), and select **Hey Lumen** in Home Assistant:
```yaml
micro_wake_word:
  models:
    - model: https://raw.githubusercontent.com/stanitski/Lumen/main/wake_words/hey_lumen.json
      id: hey_lumen
```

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
