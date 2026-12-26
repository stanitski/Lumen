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
| `proactive_enabled` | `true` | Enables Home Assistant WebSocket listener for `lux_notify` events (smart cameras, proactive notifications). |
| `owner_display_name` | `"Owner"` | Display name assigned to the admin user on first boot. |
| `speaker_entity` | `"media_player.living_room_speaker"` | Default Home Assistant `media_player.*` used for audiobook playback, voice replies, and `POST /tts`. |
| `announce_script` | `""` *(optional)* | Custom HA script entity (e.g. `"script.my_announce"`) if you want to use your own free/local HA TTS (`tts.piper`, etc.) instead of built-in Gemini TTS. |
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
