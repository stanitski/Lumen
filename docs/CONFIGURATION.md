# Lumen Configuration Reference

This guide documents all options in `/addon_configs/local_lumen/config.json` and the optional Home Assistant entities that work together with Lumen.

---

## `config.json` Fields

| Field | Example | Description |
|---|---|---|
| `language` | `"en"` / `"uk"` | Default UI & system language. Each user can override it in Telegram with `/lang en` or `/lang uk`. |
| `chat_model` | `"gemini-3.8-flash"` | Main conversational model (supports tools, vision, and dynamic `thinkingBudget`). |
| `news_model` | `"gemini-3.5-flash-lite"` | Cheap/fast model used by `POST /ask`, rolling summaries, thinking router, and camera checks. |
| `image_model` | `"gemini-2.5-flash-image"` | Model used for image generation (`generate_image`). |
| `tts_provider` | `"gemini"` | Built-in TTS provider (`"gemini"` uses your Gemini API key with zero extra HA entities). |
| `tts_model` | `"gemini-3.8-flash-lite-tts"` | Gemini TTS model for audiobooks and `POST /tts`. |
| `tts_voice` | `"Enzo"` | Default voice name for Gemini TTS. |
| `voice_id_enabled` | `false` | Enables offline speaker identification (**Voice ID**) via `sherpa-onnx` (~29 MB ONNX model downloaded once to `/data/voice_models/`). |
| `voice_id_threshold` | `0.45` | Cosine similarity cutoff (`0.0–1.0`) for matching a resident's voice on the room microphone. Start in `log_only` mode to tune for your room. |
| `voice_id_log_only` | `true` | When `true`, logs `LUMEN_VOICE_ID` scores without switching user profiles (great for initial calibration with residents & guests). Set `false` to activate personalization. |
| `voice_mirror_to_telegram` | `true` | When Voice ID recognizes a specific resident, automatically mirrors the spoken question & reply to their private Telegram chat (`0` extra tokens). Never sent for guests/`household`. |
| `proactive_enabled` | `true` | Enables Home Assistant WebSocket listener for `lumen_notify` events (smart cameras, proactive notifications). |
| `owner_display_name` | `"Owner"` | Display name assigned to the admin user on first boot. |
| `speaker_entity` | `"media_player.living_room_speaker"` | Default Home Assistant `media_player.*` used for audiobook playback, voice replies, and `POST /speak`. |
| `speaker_group_entity` | `""` *(optional)* | Speaker group (e.g. `"media_player.home_group"`) paused and resumed by `SpeechCoordinator` when music/radio is playing. |
| `tv_entity` | `""` *(optional)* | TV `media_player.*` paused (or muted) by `SpeechCoordinator` while Lumen speaks. |
| `tv_remote_entity` | `""` *(optional)* | Secondary/Cast remote `media_player.*` preferred for pausing/unmuting the TV when active. |
| `book_tts_url` | `""` *(optional)* | URL of optional local GPU audiobook TTS server (see `tools/local_tts_server.py`, e.g. `"http://10.0.0.100:8020"`). When empty, the `Studio / Narrator` toggle in `/books` stays hidden. |
| `book_tts_voice` | `"mykyta"` *(optional)* | Default voice name sent to the optional local audiobook TTS server. |
| `book_tts_wake_entity` | `""` *(optional)* | Optional HA button/script entity (Wake-on-LAN) triggered by Lumen to wake the local TTS PC if unreachable. |
| `announce_script` | `""` *(optional)* | Legacy fallback HA script entity if you explicitly want to bypass built-in Gemini TTS / `SpeechCoordinator`. |
| `shopping_list_entity` | `"todo.shopping_list"` | Home Assistant shopping list entity used by shopping tools. |
| `pantry_todo_entity` | `"todo.pantry"` | Optional `todo.*` list of groceries currently available at home (for pantry tracking and meal suggestions). |
| `news_todo_entity` | `"todo.news"` | Optional `todo.*` list for storing filtered news items (used with `blueprints/automation/lumen/news_filter.yaml`). |
| `health_sensors` | `{"weight": ["sensor.my_scale_weight", "kg"]}` | Optional map of `metric_key: ["entity_id", "unit"]` exposed to the `get_health_snapshot` tool. Leave `{}` to disable. |

---

## Optional Home Assistant Entities & Helpers

None of these are required — Lumen gracefully skips anything that does not exist in your Home Assistant instance:

1. **Lists (`local_todo` / `shopping_list`):**
   - `todo.shopping_list` — shared shopping list (built-in in HA).
   - `todo.pantry` — optional list of items currently in your fridge/pantry.
   - `todo.news` — optional list for approved morning news summaries.
2. **Volume & Quiet-Hours Helpers (optional):**
   - `input_boolean.sleeping` — when `on`, Lumen uses `tts_volume_night` and avoids unsolicited speaker announcements.
   - `input_number.tts_volume_day` / `input_number.tts_volume_night` — target speaker volume (`0.0–1.0`) applied automatically before TTS playback and restored afterwards.
3. **Resident Linking:**
   - Use `/link <name> person.xxx` in Telegram to link a resident to their Home Assistant `person.*` entity.
4. **Custom Event (`lux_notify`):**
   - Emitted by `blueprints/automation/lumen/camera_motion_alert.yaml` to trigger `flash-lite` snapshot analysis (`SILENT` for routine/pets, Telegram photo alert for unusual activity).

---

## Mobile App Setup (Location & Health Sensors)

To let Lumen use a resident's **GPS location** or **phone/watch health sensors**:

1. **Install the Home Assistant Companion App** (iOS / Android) and log in to your Home Assistant server.
2. **Enable Location (GPS):**
   - In the app: **Settings → Companion App → Manage sensors → Location sensors → Background location** → **On**.
   - In your phone OS settings: grant Location permission **Always / Allow all the time** (and disable aggressive battery optimization for the app).
3. **Enable Health / Activity Sensors (optional):**
   - **Android:** **Settings → Companion App → Manage sensors** → enable **Health Connect** / **Steps sensor** / **Heart rate** (or link your smartwatch via Health Connect).
   - **iOS:** enable **Motion & Fitness** permissions and relevant sensors in **Manage sensors**.
   - Copy the created entity IDs (e.g. `sensor.my_watch_steps`) into `health_sensors` in `config.json`.
4. **Link the Resident in Lumen:**
   - Make sure the phone's `device_tracker.*` is attached to the resident's `person.*` entity in Home Assistant.
   - As admin in Telegram, run:
     ```text
     /link Alex person.alex
     ```
   - Open `/users` → select the resident → toggle **`Location (GPS)`** on (only if you want Lumen to see their GPS).

---

## Full Voice Setup (No Nabu Casa Required)

Lumen can run the **entire voice pipeline** on its own — offline wake word, Gemini STT, offline speaker identification, Gemini reasoning, and Gemini TTS:

1. **Install `lumen_conversation` (provides both `conversation.lumen` & `stt.lumen`):**
   - Copy `custom_components/lumen_conversation/` into `/config/custom_components/` and restart Home Assistant.
   - Add the **Lumen** integration in **Settings → Devices & Services**.
   - During setup, choose whether Lumen should speak replies through your configured `speaker_entity` (`speak_via_speaker: true`, using Gemini TTS `Enzo`) or return speech text to the satellite itself (`speak_via_speaker: false`).
2. **Create / Update the Assist Pipeline:**
   - Go to **Settings → Voice assistants → Lumen** (or create a new assistant).
   - **Conversation agent:** `Lumen` (`conversation.lumen`).
   - **Speech-to-text (STT):** `Lumen` (`stt.lumen` — powered by Gemini `flash-lite`, zero Nabu Casa needed!).
3. **Add the Custom Wake Word `"Hey Lumen"` (Home Assistant Voice PE):**
   - Add this to your Voice PE ESPHome YAML:
     ```yaml
     micro_wake_word:
       models:
         - model: https://raw.githubusercontent.com/stanitski/Lumen/main/wake_words/hey_lumen.json
           id: hey_lumen
     ```
   - > **Tip for HA Green / Raspberry Pi (4 GB RAM):** compiling `esp-tflite-micro` on all cores can hit out-of-memory (`Killed signal terminated program cc1plus`). Either add `compile_process_limit: 1` under `esphome:` (slower, safe) or compile on a desktop PC with `esphome run` (~4 min first build, ~45 s incremental OTA updates).
   - After flashing, select **Hey Lumen** in **Settings → Devices & Services → ESPHome → Home Assistant Voice → Wake word**.
   - Default `probability_cutoff` is **`0.90`** (tuned to resist TV & speaker echo). Lumen also includes a built-in TTS self-echo guard and an optional unknown-speaker guard (ignores unrecognized voices/TV unless `input_boolean.guest_mode` is `on`).
4. **Enable Offline Speaker Identification (Voice ID):**
   - Set `"voice_id_enabled": true` in `config.json` and restart the **Lumen** add-on.
   - In Telegram, run **`/voice enroll`**, then say **"Hey Lumen"** and **3 short phrases (3–5 s each)** directly into your **Voice PE microphone** (enrolling on the same microphone you speak into gives dramatically better accuracy than phone voice notes!). Lumen stays silent during enrollment and confirms `1/3`, `2/3`, `3/3` in Telegram.
   - Check `LUMEN_VOICE_ID` scores in the add-on logs, tune `voice_id_threshold` (usually `0.45–0.60`), and set `"voice_id_log_only": false` when ready!
   - Commands: `/voice` (status & admin list), `/voice enroll`, `/voice cancel`, `/voice delete`.
   - When recognized, Lumen automatically switches to that resident's personal memory, tools, and optionally mirrors the Q&A to their Telegram (`voice_mirror_to_telegram: true`). Unknown voices / guests safely fall back to the shared `household` profile with no Telegram mirroring.

---

## Event-Driven HA Automations (`POST /event`)

Recommended architecture for connecting Home Assistant automations to Lumen:

> **Home Assistant** detects raw events and executes fast hardware reflexes.  
> **Lumen** is the single brain and single voice — automations do **not** call TTS or LLMs directly. They simply notify Lumen via `rest_command.lumen_event`.

### Example `rest_command.lumen_event`

```yaml
rest_command:
  lumen_event:
    url: http://local-lumen:8010/event
    method: POST
    timeout: 15
    content_type: application/json
    payload: |
      {
        "event": {{ event | default('', true) | tojson }},
        "priority": {{ priority | default('', true) | tojson }},
        "source": {{ source | default('home_assistant', true) | tojson }},
        "instant_text": {{ instant_text | default('', true) | tojson }},
        "think": {{ think | default(true) | bool | tojson }},
        "notify_telegram": {{ notify_telegram | default(false) | bool | tojson }},
        "data": {{ event_data | default({}, true) | tojson }}
      }
```

### How `POST /event` Works (Returns `202 Accepted` Immediately)

1. **Instant reflex path (for `critical` events):** events such as `air_raid_alert`, `air_raid_clear`, `power_lost`, `power_restored`, and `tsun_overload` immediately speak a short cached phrase (`cache_key="ev_<event>"`) via `SpeechCoordinator` (bypasses sleeping, mirrors to admin Telegram).
2. **Background thinking path (`think: true`):** Lumen evaluates the event with full context (household & personal memory, user rules like *"don't tell me about weather at night"*, calendar, HA sensors) and chooses one of:
   - **`SILENT`**: quietly saves any relevant fact via `save_memory` without disturbing anyone;
   - **Follow-up speech**: speaks a short, natural 1–3 sentence message via `SpeechCoordinator`;
   - **Actions**: calls HA tools (for example, `script.radio` **after** a `good_morning` brief finishes speaking, or turning on lights on `arrived_home`).

### Unified `SpeechCoordinator` (`POST /speak`)

All spoken output (events, voice replies, `announce` tool, news, audiobooks) passes through a single lock with:
- **Media & TV arbitration:** snapshots `speaker_group_entity` / `speaker_entity` (with audiobook seek position) and optional `tv_entity` / `tv_remote_entity`, pauses/mutes **before** raising TTS volume, drains Cast audio buffer (`0.55 s`), speaks, restores volume, and resumes playback.
- **`skip_media_restore: true`** (used by sequential news reading) keeps media paused across items with a **20-second idle auto-restore watchdog** so stopping a script mid-way never leaves playback stuck.
- **Permanent phrase caching** (`phrase_*.mp3`) for repeated alerts (`$0` on replay).

---

## Optional: Local GPU Audiobook TTS (`Studio / Narrator`)

By default, Lumen runs completely on the Gemini API (no extra PC required). If you have a local NVIDIA GPU machine and listen to long audiobooks:

1. Run [`tools/local_tts_server.py`](../tools/local_tts_server.py) on your GPU PC (uses `Oriado08/ukrainian-f5-tts-multi`).
2. Set `book_tts_url` (and optionally `book_tts_voice` / `book_tts_wake_entity`) in `config.json` and rebuild Lumen.
3. A **`🎭 Studio / 📖 Narrator`** toggle button appears in each `/books` card (stored per book, with separate MP3 caches). When `book_tts_url` is empty, the button stays hidden.
