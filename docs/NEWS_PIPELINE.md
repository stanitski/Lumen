# News Filtering & Morning Briefing Pipeline

This example shows how to combine **Home Assistant Feedreader**, **`todo` lists**, and **Lumen's `POST /ask` + `POST /tts`** into a fully automated, low-cost morning news briefing.

```mermaid
flowchart LR
    RSS["RSS Feeds\n(Feedreader)"] --> RAW["todo.raw_news\n(buffer)"]
    RAW --> ASK["Lumen POST /ask\n(flash-lite, JSON)"]
    ASK -->|keep| NEWS["todo.news\n(approved items)"]
    ASK -->|skip| DROP["Discard"]
    NEWS --> BRIEF["Morning Automation\nPOST /tts (Enzo)"]
```

---

## Step 1 — Create Two Local To-Do Lists
In **Home Assistant → Settings → Devices & Services → Local To-do**, create:
- `Raw News` (`todo.raw_news`) — temporary queue for incoming RSS entries.
- `News` (`todo.news`) — curated items approved by Lumen.

## Step 2 — Add Your RSS Feeds
Add the built-in **Feedreader** integration for the feeds you follow (each creates an `event.*` entity).

## Step 3 — Filter Incoming Articles with `POST /ask`
Import [`blueprints/automation/lumen/news_filter.yaml`](../blueprints/automation/lumen/news_filter.yaml) and edit the **News filtering rules** field directly in the HA UI — no Python edits needed!

Example JSON contract returned by Lumen:
```json
{
  "ok": true,
  "format": "json",
  "data": {
    "status": "keep",
    "reason_code": "energy_infrastructure",
    "todo_item": {
      "item": "New solar station opened for city hospital",
      "description": "A hospital installed a backup solar array to stay powered during grid outages."
    }
  }
}
```

> **Cost tip:** `POST /ask` uses `gemini-3.5-flash-lite` with no chat history or tools (~200–300 tokens per article), so filtering dozens of headlines per day costs fractions of a cent.

## Step 4 — Read the Morning Briefing Aloud
Schedule a morning automation to read approved items from `todo.news` via [`rest_command.lumen_tts`](../examples/rest_commands.yaml):

```yaml
action:
  - action: todo.get_items
    target:
      entity_id: todo.news
    data:
      status: needs_action
    response_variable: news_items
  - action: rest_command.lumen_tts
    data:
      text: >
        {% for item in news_items['todo.news']['items'] %}
          {{ item.summary }}. {{ item.description | default('') }}
        {% endfor %}
```
