# Lumen User Guide

## general
Lumen is a household AI assistant in Telegram for everyone at home.
- Chat using text, voice messages, photos, and documents.
- No need to memorize commands — Lumen understands natural language.
- Every person has a private chat history, personal memory, preferred tone, and timezone.
- Useful commands: `/profile` (name, style, timezone), `/memory`, `/reset` (clear chat history without losing memory).

## memory
Lumen has three memory tiers:
- **Personal memory** (`personal`): goals, preferences, important facts, friends.
- **Short-term notes** (`short_term`, ~7 days): meals, weight, workouts, current plans.
- **Shared home memory** (`household`): facts visible to everyone at home.
Use `/memory` to view saved items.

## books
Shared family audiobook library with **personal bookmarks per listener**.
- Supported formats: `.epub`, `.fb2`, `.txt`.
- Send a book file directly in Telegram — Lumen saves it in `/books` and offers:
  - `🎧 Telegram (1 chapter)` — compact MP3 (`48 kbps`) with full rewind/pause support.
  - `🔊 Speaker (1 chapter)` — plays on the home speaker and sends a copy to Telegram for easy resume.
- Generated chapters are cached permanently so replays and other household members pay **$0**.
- Ask naturally: "read chapter 5", "read 3 chapters", "rewind 10 minutes", "where did we stop?" (**strictly spoiler-free**).

## study
Personal spaced-repetition tutor for languages and school/work subjects (`/study`).
- Leitner SRS schedule (`1 → 2 → 4 → 7 → 14 → 30 days`) with streak tracking.
- Supports text and voice practice in 3 paces: `Blitz`, `10 min`, `25 min`.

## home
*(Available only to users with granted permissions in `/users`)*
- Read sensors and generate PNG charts.
- Control lights, plugs, climate, blinds, vacuums, media, and scripts.
- Voice control via Assist / ESPHome Voice (`lumen_conversation`).
- On-demand camera snapshots and smart motion alerts via `flash-lite`.

## comms
*(Requires Messages & polls permission)*
- Send messages or quick instructions to another resident or everyone at once.
- Create household polls with inline Telegram buttons and automatic summary to the author.

## admin
*(Admin only)*
- `/users` — clean 12-button capability card per resident, `Resident` / `Guest` presets, blocking, and `Home alerts`.
- `/deny <name> <pattern>`, `/allow <name> <pattern>` — per-entity or area restrictions.
- `/link <name> person.xxx` — link Telegram user to a Home Assistant `person.*` entity.
- `/tokens` (or `/usage`) — Gemini token usage and estimated USD cost per user (today, month, 7 days).
