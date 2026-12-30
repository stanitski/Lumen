"""Gemini API REST client with multimodal input, per-user tool filtering, timestamps, scoped memory, and reminders."""
from __future__ import annotations

import asyncio
import base64
import contextvars
import json
import re
import time

TOKEN_CATEGORY: contextvars.ContextVar[str] = contextvars.ContextVar("lumen_token_category", default="chat")
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from .book_reader import extract_pcm_from_wav_or_raw
from .charts import render_line_chart
from .ha_client import HaClient
from .silpo_mcp import SilpoMcpClient
from .storage import HOUSEHOLD_CHAT_ID, HOUSEHOLD_SCOPE, LumenStorage, short_term_scope
from .tg_reader import TelegramReader
from .users import UserProfile, UserRegistry


UK_WEEKDAYS = (
    "понеділок",
    "вівторок",
    "середа",
    "четвер",
    "п'ятниця",
    "субота",
    "неділя",
)

THINK_BUDGET_FAST = 0
THINK_BUDGET_FALLBACK = 256
THINK_BUDGET_DEEP = 1024

ROUTER_PROMPT = """Ти — швидкий класифікатор повідомлень для домашнього асистента.
Відповідай РІВНО ОДНИМ СЛОВОМ: FAST або THINK.

FAST (рутина, без глибоких роздумів):
- керування домом, світлом, кліматом, розетками, пилососом, медіа, статуси датчиків, погода
- список покупок, Сільпо, продукти вдома
- логування їжі, води, ваги, кроків, тренувань
- прості нагадування, календар, графіки відключень
- команди керування книжками (старт, стоп, пауза, перемотка, розділ)
- короткі побутові репліки («привіт», «дякую», «ок», «зрозумів», «добре»)

THINK (усе інше — потрібні роздуми):
- емоційні, особисті чи життєві розмови, підтримка, складні рішення
- здоров'я, симптоми, самопочуття, ліки, аналізи
- поради, планування, навчання, математика, фізика, хімія, пояснення
- обговорення книг, глибокі чи абстрактні питання
- сумнів, заперечення або прохання перевірити попередню відповідь

Якщо не впевнений — відповідай THINK."""

CORE_RULES_PROMPT = """Ти — Люмен, спільний розумний помічник дому та співрозмовник для всіх його мешканців.

Практичні правила роботи:
- Зручно писати під Telegram (телефон/годинник) — лаконічно, без зайвих простирадл.
- Ніколи не використовуй LaTeX-формули ($$, $, \\times, \\approx, \\text{}) і лінії --- — Telegram їх не рендерить; пиши розрахунки звичайним текстом (×, ≈, ÷).
- Кожне повідомлення в історії та поточне повідомлення мають локальну позначку дати й часу `[YYYY-MM-DD HH:MM]`. Зважай на час і паузи між репліками (наприклад, якщо минуло 2 години або настав інший день). НІКОЛИ не додавай такі мітки часу у власні відповіді.
- Якщо користувач надсилає фото їжі — оціни страву, приблизну вагу/калорійність і БЖВ (чесно кажи, що це орієнтовно).
- Якщо користувач надсилає голосове повідомлення — сприймай його природно й відповідай по суті (не пиши «я розпізнав аудіо»).
- Не вигадуй спогадів чи показників датчиків. Користуйся лише тими інструментами, які тобі доступні.
- Пам'ять: три рівні через remember_fact / forget_fact:
  • `scope="personal"` — довготривалі особисті факти (цілі, аналізи, вподобання, друзі, постійні звички).
  • `scope="short_term"` — тимчасові нотатки на ~7 днів (їжа за день, зважування, тренування, плани на вихідні, поточний стан). Усе щоденне клади саме сюди!
  • `scope="household"` — спільна пам'ять дому для всіх (коли стосується всього дому або користувач просить «запам'ятай для всіх»).
- Нагадування та заплановані AI-задачі: коли просять нагадати щось АБО виконати дію за розкладом / через N хвилин, викликай `create_reminder`. Для простого нагадування заповни лише `text` (`action_prompt` порожній — спрацює миттєво без LLM). Для самостійної дії заповни `action_prompt` (чітку інструкцію самому собі, які інструменти викликати; якщо нічого важливого — відповісти `SILENT`), за потреби `repeat` (`once`, `daily`, `weekdays`, `weekly`, `every_Nm`, `every_Nh`), `duration_minutes` (для обмеженого в часі моніторингу) та `speak=true`. Якщо інтервал не вказано явно — визнач його самостійно з контексту задачі та її терміновості. Час вказуй локальний (`when_local`: `YYYY-MM-DD HH:MM`) або `delay_minutes`. Якщо просять нагадати іншому мешканцю дому — передай `for_resident`.
- У get_health_snapshot / get_states значення null/unknown означає відсутність даних, а НЕ нуль. Не додавай active і total calories разом.
- Сільпо MCP (silpo_list_tools / silpo_call): можеш шукати товари, перевіряти акції, балабонуси та збирати кошик (фінальне оформлення/оплату завжди підтверджуй із користувачем). Для чеків із фізичного магазину викликай `silpo_get_my_offline_orders` (обов'язково передавай `dateStart`/`dateEnd` для свіжих чеків, напр. останні 2–3 дні, і `limit=5`, а `branchId`/`deliveryType`/`timeslotStart`/`timeslotEnd` бери з кошика/таймслотів). Для онлайн-доставки — `silpo_get_my_online_orders`.
- Кухня і продукти вдома (спільний список `get_home_products` / `update_home_products`): тримай там ходові продукти (овочі, фрукти, молочка, яйця, м'ясо/риба, зелень, хліб, готові страви; без пакетів, спецій і солі). Коли додаєш продукти з чека Сільпо — вказуй у назві або в `note` початкову вагу/об'єм/кількість із чека (напр. `Сир кисломолочний 5% (350 г)`, `Салат з куркою та авокадо (242 г)`), щоб орієнтуватися в розмірі пачки й порціях (без зайвої бухгалтерії залишків). Коли продукт закінчився — прибери його з `update_home_products` і за потреби додай у `todo.shopping_list`.
- Книги й читання вголос (`list_books`, `book_control`, `find_book_scene`, `get_book_context`): користувач може завантажувати книги (.epub/.fb2/.txt). Коли просять продовжити/зупинити/перемотати книгу або перейти на розділ — викликай `book_control`. Коли просять знайти сцену («де герой...») — передай у `find_book_scene` 2–5 ключових слів/коренів (і `spoiler_safe=false` лише якщо користувач явно просить перейти до сцени; для обговорення вже прочитаного завжди `spoiler_safe=true`). Для обговорення сюжету/героїв використовуй `get_book_context` і НІКОЛИ не спойлери те, що після поточної закладки.
- Режим навчання (`study_list_courses`, `study_upsert_course`, `study_add_card`, `study_get_due_cards`, `study_review_card`):
  • Методика: Active Recall (коротко пояснив → одразу спитав), інтервальне повторення (Leitner: 1→2→4→7→14→30 днів), сократівські підказки (не зливай відповідь одразу — дай натяк).
  • Мови (`kind="language"`): підхід i+1, вчи слова в живих коротких фразах, м'яко поправляй помилки в тексті чи голосових і проси раз повторити правильний варіант.
  • Точні науки (`kind="concept"` — математика, фізика, хімія): метод Фейнмана (просте пояснення → 1 приклад → 1–2 задачі → за потреби попроси пояснити суть своїми словами).
  • Темп під час користувача: `blitz` (2–3 хв: 2–3 картки без теорії), `standard` (10 хв: розігрів + 1 мікротема + практика), `deep` (20–30 хв: повне заняття з діалогом/задачами).
  • Складні слова/помилки/формули сам зберігай через `study_add_card`, а після відповіді користувача оцінюй картку через `study_review_card` (`again`/`hard`/`good`/`easy`).
- Зв'язок і опитування дому (`send_household_message`, `create_poll`, `get_poll_results`, а також `create_reminder` з `for_resident="all"`): коли просять написати/пояснити щось іншому мешканцю чи всім (напр., «покажи мамі, як користуватись книжками») — адаптуй тон під отримувача й одразу викликай `send_household_message` без запиту чернетки. Коли просять провести опитування дому — викликай `create_poll` із короткими варіантами кнопок."""

ONBOARDING_HINT = """Стиль спілкування для цього мешканця ще не налаштований.
Під час першого знайомства коротко й привітно запитай:
1. Як до нього/неї звертатися (ім'я, «ти» чи «Ви»).
2. У якому місті/часовому поясі зараз перебуває (якщо не Київ).
3. Який стиль спілкування подобається (жартувати, лаконічно, тепло, діловий тощо).
Коли отримаєш відповідь — обов'язково збережи це через update_my_profile."""

NEWS_PROMPT = """Ти — редактор ранкових новин для українця в Києві.
Оціни сиру новину з RSS і поверни ЛИШЕ валідний JSON без markdown-обгорток:
{
  "status": "keep" | "skip",
  "reason_code": "короткий_код_англійською",
  "todo_item": {
    "item": "Короткий заголовок українською (до 90 символів)",
    "description": "Стислий, живий переказ новини для озвучення голосом українською (2-3 речення, без посилань, хештегів і спецсимволів)."
  }
}
Правила відбору:
- "keep": справді важливі події — війна/фронт/ППО/безпека, Київ, енергетика та графіки світла, значуща українська/світова політика, економіка, проривні технології/ШІ.
- "skip": клікбейт, шоу-бізнес, спорт, гороскопи, реклама, дрібний кримінал в інших областях, передруки чуток без фактів.
Якщо "skip" — todo_item може бути порожнім об'єктом {}."""

TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "update_my_profile",
        "description": "Оновити власний стиль спілкування/звертання та/або часовий пояс (IANA, напр. Europe/Kyiv, Europe/Madrid). Не змінює права чи ім'я в домі.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "timezone": {"type": "STRING", "description": "IANA часовий пояс, напр. Europe/Kyiv, Europe/Madrid, Atlantic/Canary"},
                "style_instructions": {"type": "STRING", "description": "Опис бажаного стилю спілкування, звертання («ти»/«Ви»), прізвиська"},
            },
        },
    },
    {
        "name": "get_health_snapshot",
        "description": "Отримати поточні показники здоров'я з датчиків, підключених до Home Assistant (вага, жир, зріст, BMR, пульс, кроки, дистанція, калорії).",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "list_entities",
        "description": "Отримати список доступних пристроїв і датчиків розумного дому Home Assistant.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "domain": {"type": "STRING", "description": "Фільтр домену: light, switch, climate, sensor, media_player, script"},
                "query": {"type": "STRING", "description": "Пошук по назві або entity_id"},
                "area": {"type": "STRING", "description": "Фільтр по кімнаті"},
            },
        },
    },
    {
        "name": "get_states",
        "description": "Прочитати актуальні стани, атрибути та GPS-координати (якщо дозволено) для списку entity_id.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "entity_ids": {"type": "ARRAY", "items": {"type": "STRING"}},
            },
            "required": ["entity_ids"],
        },
    },
    {
        "name": "get_history",
        "description": "Отримати історію та динаміку сенсорів за період (6h, 24h, 3d, 7d, 14d, 30d, 90d, 365d).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "entity_ids": {"type": "ARRAY", "items": {"type": "STRING"}},
                "range": {"type": "STRING", "description": "Період: 6h, 24h, 3d, 7d, 14d, 30d, 90d, 365d"},
            },
            "required": ["entity_ids"],
        },
    },
    {
        "name": "get_shopping_list",
        "description": "Прочитати спільний список покупок у Home Assistant (todo.shopping_list) із зазначенням, хто додав позицію.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "update_shopping_list",
        "description": "Додати, відмітити купленим або видалити позиції зі спільного списку покупок todo.shopping_list.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["add", "complete", "remove"]},
                "items": {"type": "ARRAY", "items": {"type": "STRING"}},
            },
            "required": ["action", "items"],
        },
    },
    {
        "name": "get_home_products",
        "description": "Прочитати спільний список продуктів, які зараз є вдома (холодильник / запаси в Home Assistant todo.*), разом із датою покупки.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "update_home_products",
        "description": "Додати куплені продукти до списку «Вдома / Холодильник» або викреслити/видалити ті, що закінчилися. Без обліку грамів — тільки ходові продукти.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["add", "complete", "remove"]},
                "items": {"type": "ARRAY", "items": {"type": "STRING"}},
                "note": {"type": "STRING", "description": "Опціональна нотатка (напр. 'Куплено 21.12' або 'мало')"},
            },
            "required": ["action", "items"],
        },
    },
    {
        "name": "control_entity",
        "description": "Керувати дозволеним пристроєм дому (світло, клімат, розетка, медіа, скрипт).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "entity_id": {"type": "STRING"},
                "action": {"type": "STRING", "description": "Назва дії без домену, напр. turn_on, turn_off, set_temperature"},
                "params": {"type": "OBJECT", "description": "Опціональні параметри (brightness_pct, temperature, volume_level тощо)"},
            },
            "required": ["entity_id", "action"],
        },
    },
    {
        "name": "announce",
        "description": "Озвучити коротке повідомлення українською голосом у колонки дому через Talk-2 (автоматично пропускається під час сну).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "message": {"type": "STRING"},
                "allow_while_sleeping": {"type": "BOOLEAN"},
            },
            "required": ["message"],
        },
    },
    {
        "name": "remember_fact",
        "description": "Зберегти факт у пам'ять: 'personal' (довготривала особиста), 'short_term' (тимчасова на ~7 днів: їжа, вага, тренування, плани), 'household' (спільна для всього дому).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "key": {"type": "STRING", "description": "Короткий ключ, напр. target_weight, food_21dec_lunch або wifi_password"},
                "value": {"type": "STRING", "description": "Значення факту українською"},
                "scope": {"type": "STRING", "enum": ["personal", "short_term", "household"], "description": "personal, short_term або household"},
            },
            "required": ["key", "value"],
        },
    },
    {
        "name": "forget_fact",
        "description": "Видалити застарілий факт із пам'яті.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "key": {"type": "STRING"},
                "scope": {"type": "STRING", "enum": ["personal", "short_term", "household"]},
            },
            "required": ["key"],
        },
    },
    {
        "name": "generate_image",
        "description": "Згенерувати картинку (листівку, ілюстрацію, схему, мем) і надіслати її прямо в чат Telegram.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "prompt": {"type": "STRING", "description": "Детальний опис зображення (краще англійською або українською)"},
                "caption": {"type": "STRING", "description": "Короткий підпис під картинкою українською"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "camera_snapshot",
        "description": "Зробити свіжий знімок із камери дому (camera.*) та надіслати його в чат Telegram.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "entity_id": {"type": "STRING", "description": "entity_id камери (camera.*)"},
                "caption": {"type": "STRING", "description": "Короткий підпис українською"},
            },
            "required": ["entity_id"],
        },
    },
    {
        "name": "plot_chart",
        "description": "Побудувати PNG-графік історії датчика Home Assistant та надіслати його в чат Telegram.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "entity_id": {"type": "STRING", "description": "entity_id числового датчика (sensor.*)"},
                "range": {"type": "STRING", "description": "Період: 6h, 24h, 3d, 7d, 14d, 30d, 90d"},
                "title": {"type": "STRING", "description": "Заголовок графіка українською"},
                "unit": {"type": "STRING", "description": "Одиниця виміру (опціонально)"},
            },
            "required": ["entity_id"],
        },
    },
    {
        "name": "create_reminder",
        "description": "Створити одноразове або періодичне нагадування чи заплановану AI-задачу для себе (або, якщо дозволено, просте нагадування іншому мешканцю дому). Якщо action_prompt порожній — миттєво надсилає text. Якщо action_prompt заповнений — у вказаний час Люмен сам виконає цю інструкцію з усіма інструментами (ТГ-канали, HA, погода, календар тощо); якщо відповідь SILENT — тихо мовчить.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "text": {"type": "STRING", "description": "Текст нагадування або коротка назва запланованої задачі"},
                "when_local": {"type": "STRING", "description": "Локальна дата і час отримувача: YYYY-MM-DD HH:MM (можна не вказувати, якщо задано delay_minutes)"},
                "delay_minutes": {"type": "INTEGER", "description": "Опціонально: запустити через N хвилин від зараз (замість when_local)"},
                "repeat": {"type": "STRING", "description": "Періодичність: once (за замовч.), daily, weekdays, weekly, або every_Nm / every_Nh (якщо не вказано явно — обери з контексту; для інтервалів < every_5m потрібен duration_minutes)"},
                "duration_minutes": {"type": "INTEGER", "description": "Опціонально: скільки хвилин після першого запуску діятиме повторювана задача (напр. 15 — щоб автоматично зупинилась через 15 хв)"},
                "action_prompt": {"type": "STRING", "description": "Опціонально: інструкція самому собі, яку виконати з інструментами, коли настане час (якщо нічого важливого — відповідати SILENT)"},
                "speak": {"type": "BOOLEAN", "description": "Опціонально: true, щоб також озвучити результат голосом на колонці"},
                "for_resident": {"type": "STRING", "description": "Опціонально: ім'я іншого мешканця дому (якщо порожньо — для себе)"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "list_reminders",
        "description": "Показати активні нагадування та заплановані AI-задачі поточного користувача.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "update_reminder",
        "description": "Змінити текст, час, періодичність, action_prompt або speak активного нагадування/задачі за його id.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "id": {"type": "INTEGER"},
                "text": {"type": "STRING"},
                "when_local": {"type": "STRING", "description": "Новий локальний час отримувача: YYYY-MM-DD HH:MM"},
                "repeat": {"type": "STRING", "description": "Нова періодичність: once, daily, weekdays, weekly, every_Nm, every_Nh"},
                "action_prompt": {"type": "STRING", "description": "Нова інструкція AI-задачі (порожній рядок — перетворити на просте нагадування)"},
                "speak": {"type": "BOOLEAN"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "delete_reminder",
        "description": "Скасувати активне нагадування за його id.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"id": {"type": "INTEGER"}},
            "required": ["id"],
        },
    },
    {
        "name": "alert_admin",
        "description": "Негайно повідомити адміністратора дому у Telegram, якщо співрозмовник скаржиться на погане самопочуття, падіння, сильний біль, тиск, небезпеку АБО сам просить передати щось термінове. НЕ викликай для звичайних побутових розмов.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "reason": {"type": "STRING", "description": "Коротко й конкретно українською, що сталося або що просить передати користувач"},
                "urgency": {"type": "STRING", "enum": ["urgent", "normal"], "description": "urgent для проблем зі здоров'ям/безпекою, normal для звичайного прохання"},
            },
            "required": ["reason"],
        },
    },
    {
        "name": "get_resident_status",
        "description": "Тільки для адміністратора: отримати стислий статус турботи по мешканцю (коли востаннє був на зв'язку, стан ранкового check-in, чи були тривожні сповіщення за останні 7 днів). Особисту переписку НЕ читає.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "name": {"type": "STRING", "description": "Ім'я мешканця (напр. Alex / Мама)"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "web_search",
        "description": "Пошук актуальної інформації в інтернеті через Google Search (новини, ціни, погода, факти, рецепти, калорійність продуктів, події).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Пошуковий запит українською або англійською"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "tg_list_dialogs",
        "description": "Показати список Telegram-каналів, груп та приватних чатів користувача (тільки читання), із кількістю непрочитаних.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Опціональний пошук по назві або @username"},
                "only_channels": {"type": "BOOLEAN", "description": "Якщо true — лише канали"},
                "limit": {"type": "INTEGER", "description": "Максимум результатів (за замовчуванням 30)"},
            },
        },
    },
    {
        "name": "tg_read_messages",
        "description": "Прочитати останні повідомлення з конкретного Telegram-каналу, групи чи приватного діалогу (тільки читання).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "chat": {"type": "STRING", "description": "Назва чату/каналу, @username або числовий id"},
                "limit": {"type": "INTEGER", "description": "Кількість повідомлень (1..40, за замовчуванням 20)"},
                "search": {"type": "STRING", "description": "Опціональний фільтр за ключовим словом у цьому чаті"},
            },
            "required": ["chat"],
        },
    },
    {
        "name": "tg_search_channels",
        "description": "Швидкий глобальний пошук повідомлень по всіх Telegram-каналах і чатах користувача. Тільки читання.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Пошуковий запит"},
                "limit": {"type": "INTEGER", "description": "Кількість результатів (1..30, за замовчуванням 15)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_calendar_events",
        "description": "Прочитати події календарів у Home Assistant (графіки відключень світла, особисті події, дні народження, свята).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "entity_id": {"type": "STRING", "description": "Опціональний entity_id конкретного календаря (calendar.*). Якщо порожньо — читає всі календарі."},
                "hours_ahead": {"type": "INTEGER", "description": "Скільки годин вперед дивитись (1..168, за замовчуванням 36)"},
            },
        },
    },
    {
        "name": "silpo_list_tools",
        "description": "Показати каталог доступних інструментів Сільпо MCP (пошук товарів, акції, кошик, чеки, балабонуси, доставка).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Опціональний фільтр по назві або опису інструменту"},
            },
        },
    },
    {
        "name": "silpo_call",
        "description": "Викликати конкретний інструмент Сільпо MCP (за точною назвою з silpo_list_tools). Фінальне оформлення/оплату замовлення виконуй лише після підтвердження користувача.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "tool": {"type": "STRING", "description": "Назва інструменту Сільпо MCP"},
                "arguments": {"type": "OBJECT", "description": "Аргументи інструменту"},
            },
            "required": ["tool"],
        },
    },
    {
        "name": "list_books",
        "description": "Показати список завантажених книг користувача з прогресом читання та розділами.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "book_control",
        "description": "Керувати читанням книги вголос (продовжити главу / до 20 хв, пауза/стоп, перемотати на N хвилин, перейти на розділ або змінити offset, повернутися до попередньої закладки, перемкнути вивід speaker/telegram).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "enum": ["resume", "stop", "rewind", "forward", "restart", "undo_jump", "goto_chapter", "set_offset"],
                },
                "book_id": {"type": "INTEGER", "description": "ID книги (необов'язково — за замовчуванням остання активна)"},
                "chapters_count": {"type": "INTEGER", "description": "Скільки глав озвучити підряд (за замовчуванням 1, максимум 3 за один запит)."},
                "minutes": {"type": "INTEGER", "description": "Для rewind/forward: на скільки хвилин; для resume (якщо в книзі немає глав): максимум хвилин (за замовчуванням 20)"},
                "chapter": {"type": "INTEGER", "description": "Номер розділу для goto_chapter (з 1)"},
                "offset": {"type": "INTEGER", "description": "Позиція в символах для set_offset (з find_book_scene)"},
                "output": {"type": "STRING", "enum": ["speaker", "telegram"], "description": "Куди читати: speaker (колонка вдома) або telegram (MP3 в чат)"},
                "start_now": {"type": "BOOLEAN", "description": "Чи запускати читання одразу після перемотування/переходу (за замовчуванням true)"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "find_book_scene",
        "description": "Знайти місце/сцену в тексті книги за описом і ключовими словами. Повертає фрагменти з offset та номером розділу.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Опис сцени або питання"},
                "keywords": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                    "description": "2–6 ключових слів українською/мовою книги (краще прості форми слів)",
                },
                "book_id": {"type": "INTEGER", "description": "ID книги (необов'язково)"},
                "spoiler_safe": {"type": "BOOLEAN", "description": "true = шукати лише до поточної закладки (без спойлерів). false = по всій книзі (для переходу до сцени)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_book_context",
        "description": "Отримати текст книги СТРОГО до поточної закладки (без спойлерів!) для обговорення сюжету, персонажів або короткого переказу.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "book_id": {"type": "INTEGER", "description": "ID книги (необов'язково)"},
                "query": {"type": "STRING", "description": "Необов'язково: про кого або про що запитав користувач (щоб підтягнути попередні згадки)"},
                "keywords": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Необов'язково: ключові слова для пошуку попередніх згадок"},
                "chars": {"type": "INTEGER", "description": "Скільки останніх символів перед закладкою повернути (за замовчуванням 4500)"},
            },
        },
    },
    {
        "name": "study_list_courses",
        "description": "Показати список навчальних курсів користувача (мова чи предмет), серію днів (streak) і кількість карток на повторення.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "study_upsert_course",
        "description": "Створити або оновити навчальний курс (наприклад: Іспанська, Англійська, Математика, Фізика, Хімія).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "title": {"type": "STRING", "description": "Назва курсу (напр. Іспанська)"},
                "kind": {"type": "STRING", "enum": ["language", "concept"], "description": "language для мов, concept для математики/фізики/хімії/інших предметів"},
                "level": {"type": "STRING", "description": "Рівень (напр. A1, B1, база)"},
                "goal": {"type": "STRING", "description": "Ціль навчання"},
                "current_topic": {"type": "STRING", "description": "Поточна тема"},
                "pace": {"type": "STRING", "enum": ["blitz", "standard", "deep"], "description": "Бажаний темп занять"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "study_add_card",
        "description": "Додати картку для інтервального повторення (слово/фраза або формула/правило, де користувач помилився чи яку варто закріпити).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "course_id": {"type": "INTEGER", "description": "ID курсу"},
                "prompt": {"type": "STRING", "description": "Питання, слово/фраза або назва формули"},
                "answer": {"type": "STRING", "description": "Правильна відповідь, переклад або формула"},
                "note": {"type": "STRING", "description": "Короткий приклад у реченні або підказка"},
                "due_now": {"type": "BOOLEAN", "description": "true = доступна одразу, false = через 1 день"},
            },
            "required": ["course_id", "prompt", "answer"],
        },
    },
    {
        "name": "study_get_due_cards",
        "description": "Отримати картки, які пора повторити сьогодні (за системою інтервального повторення).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "course_id": {"type": "INTEGER", "description": "ID курсу (необов'язково)"},
                "limit": {"type": "INTEGER", "description": "Скільки карток взяти (за замовчуванням 5)"},
            },
        },
    },
    {
        "name": "study_review_card",
        "description": "Зафіксувати результат повторення картки та оновити інтервал і серію днів (streak).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "card_id": {"type": "INTEGER", "description": "ID картки"},
                "rating": {"type": "STRING", "enum": ["again", "hard", "good", "easy"], "description": "again=забув, hard=з підказкою/важко, good=згадав, easy=легко"},
            },
            "required": ["card_id", "rating"],
        },
    },
    {
        "name": "send_household_message",
        "description": "Одразу надіслати повідомлення або коротку інструкцію іншому мешканцю дому чи всім одразу ('all') у Telegram.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "target": {"type": "STRING", "description": "Ім'я мешканця (напр. Alex / Мама) або 'all' для всіх активних мешканців"},
                "message": {"type": "STRING", "description": "Готовий текст повідомлення, адаптований під стиль і тон отримувача"},
            },
            "required": ["target", "message"],
        },
    },
    {
        "name": "create_poll",
        "description": "Запустити опитування серед мешканців дому з кнопками варіантів у Telegram. Коли всі проголосують — автор отримає автоматичний підсумок.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "question": {"type": "STRING", "description": "Питання опитування"},
                "options": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                    "description": "2–6 коротких варіантів відповіді (для кнопок)",
                },
                "target": {"type": "STRING", "description": "'all' (за замовчуванням) або ім'я конкретного мешканця"},
            },
            "required": ["question", "options"],
        },
    },
    {
        "name": "get_poll_results",
        "description": "Переглянути результати останнього або вказаного опитування дому.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "poll_id": {"type": "INTEGER", "description": "ID опитування (необов'язково — за замовчуванням останнє)"},
            },
        },
    },
    {
        "name": "get_lumen_help",
        "description": "Отримати довідку про можливості й команди Люмена, щоб пояснити користувачу, як чимось користуватись.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "topic": {
                    "type": "STRING",
                    "description": "Необов'язково: загальне, память, фото, книги, навчання, нагадування, дім, покупки, звязок, турбота, адмін (порожньо = вся довідка)",
                },
            },
        },
    },
]

TOOL_CAPABILITY_MAP: dict[str, str] = {
    "update_my_profile": "profile",
    "web_search": "web_search",
    "remember_fact": "memory",
    "forget_fact": "memory",
    "create_reminder": "reminders",
    "list_reminders": "reminders",
    "update_reminder": "reminders",
    "delete_reminder": "reminders",
    "alert_admin": "care_escalation",
    "get_resident_status": "__admin__",
    "get_shopping_list": "shopping",
    "update_shopping_list": "shopping",
    "get_home_products": "shopping",
    "update_home_products": "shopping",
    "get_calendar_events": "calendars",
    "list_entities": "ha_read",
    "get_states": "ha_read",
    "get_history": "ha_read",
    "plot_chart": "ha_read",
    "control_entity": "ha_control",
    "announce": "ha_announce",
    "camera_snapshot": "cameras",
    "generate_image": "image_gen",
    "get_health_snapshot": "ha_read",
    "silpo_list_tools": "silpo",
    "silpo_call": "silpo",
    "list_books": "books",
    "book_control": "books",
    "find_book_scene": "books",
    "get_book_context": "books",
    "send_household_message": "reminders_others",
    "create_poll": "reminders_others",
    "get_poll_results": "reminders_others",
    "get_lumen_help": "profile",
    "study_list_courses": "profile",
    "study_upsert_course": "profile",
    "study_add_card": "profile",
    "study_get_due_cards": "profile",
    "study_review_card": "profile",
    "tg_list_dialogs": "telethon",
    "tg_read_messages": "telethon",
    "tg_search_channels": "telethon",
}

_LEADING_TS_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}\]\s*")


def format_local_ts(ts: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(int(ts), tz=tz).strftime("%Y-%m-%d %H:%M")


def strip_leading_ts(text: str) -> str:
    return _LEADING_TS_RE.sub("", text).strip()


def parse_local_datetime(dt_str: str, tz: ZoneInfo) -> int:
    raw = str(dt_str or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            naive = datetime.strptime(raw, fmt)
            return int(naive.replace(tzinfo=tz).timestamp())
        except ValueError:
            continue
    raise ValueError(f"Невірний формат дати/часу '{dt_str}'. Очікується YYYY-MM-DD HH:MM.")


@dataclass
class OutgoingPhoto:
    data: bytes
    caption: str = ""
    filename: str = "image.png"


@dataclass
class ChatResult:
    text: str
    announced_to_telegram: bool = False
    started_media: bool = False
    media_calls: list[dict[str, Any]] | None = None
    attachments: list[OutgoingPhoto] | None = None


EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIM = 768
_TRIVIAL_MSG_RE = re.compile(
    r"^(ок|окей|ok|okay|дякую|дяка|спасибі|привіт|вітаю|так|ні|добре|ага|угу|супер|круто|зрозуміло|папа|добраніч|\+|👍|👌|😊|❤️|🙏)+[\s!.?)]*$",
    re.IGNORECASE,
)


def _should_index_message(text: str) -> bool:
    clean = str(text or "").strip()
    if len(clean) < 15:
        return False
    return not bool(_TRIVIAL_MSG_RE.match(clean))


class GeminiBrain:
    def __init__(
        self,
        api_key: str,
        session: aiohttp.ClientSession,
        ha: HaClient,
        storage: LumenStorage,
        users: UserRegistry,
        chat_model: str = "gemini-2.5-flash",
        news_model: str = "gemini-2.5-flash-lite",
        image_model: str = "gemini-2.5-flash-image",
        tts_model: str = "gemini-3.8-flash-lite-tts",
        tts_voice: str = "Enzo",
        max_daily_calls: int = 1500,
        tg_reader: TelegramReader | None = None,
        silpo: SilpoMcpClient | None = None,
        health_owner_label: str = "",
        alert_admin_cb: Any = None,
        pantry_todo_entity: str = "",
        book_callbacks: dict[str, Any] | None = None,
        speech_fn: Any = None,
    ) -> None:
        self.api_key = api_key
        self.session = session
        self.ha = ha
        self.storage = storage
        self.speech_fn = speech_fn
        self.users = users
        self.chat_model = chat_model
        self.news_model = news_model
        self.image_model = image_model
        self.tts_model = tts_model
        self.tts_voice = tts_voice
        self.max_daily_calls = max_daily_calls
        self.tg_reader = tg_reader
        self.silpo = silpo
        self.health_owner_label = health_owner_label
        self.alert_admin_cb = alert_admin_cb
        self.pantry_todo_entity = pantry_todo_entity
        self.book_callbacks = book_callbacks or {}

    def allowed_tool_declarations(self, user: UserProfile) -> list[dict[str, Any]]:
        decls = []
        for d in TOOL_DECLARATIONS:
            name = d["name"]
            cap = TOOL_CAPABILITY_MAP.get(name)
            if cap == "__admin__":
                if not user.is_admin:
                    continue
            elif cap and not user.has_cap(cap):
                continue
            if name in ("remember_fact", "forget_fact") and not user.has_cap("household_memory"):
                copied = json.loads(json.dumps(d))
                props = copied.get("parameters", {}).get("properties", {})
                if "scope" in props:
                    props["scope"] = {"type": "STRING", "enum": ["personal", "short_term"]}
                decls.append(copied)
            else:
                decls.append(d)
        return decls

    def _name_lookup(self, chat_id: str) -> str:
        u = self.users.get(chat_id)
        return u.effective_name if u else chat_id

    async def _generate(
        self,
        model: str,
        body: dict[str, Any],
        timeout: int = 45,
        chat_id: str = "",
    ) -> dict[str, Any]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={self.api_key}"
        async with self.session.post(
            url, json=body, timeout=aiohttp.ClientTimeout(total=timeout)
        ) as resp:
            raw = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"Gemini HTTP {resp.status}: {raw[:300]}")
            data = json.loads(raw)
        usage = data.get("usageMetadata") if isinstance(data, dict) else None
        if isinstance(usage, dict):
            try:
                self.storage.record_token_usage(
                    model=model,
                    prompt_tokens=int(usage.get("promptTokenCount") or 0),
                    output_tokens=int(usage.get("candidatesTokenCount") or 0),
                    thought_tokens=int(usage.get("thoughtsTokenCount") or 0),
                    cached_tokens=int(usage.get("cachedContentTokenCount") or 0),
                    chat_id=chat_id,
                    category=TOKEN_CATEGORY.get(),
                )
            except Exception as exc:
                print(f"LUMEN_USAGE record_err={exc}", flush=True)
        return data

    async def embed_text(
        self,
        text: str,
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        timeout: int = 15,
        chat_id: str = "",
    ) -> bytes | None:
        """Compute a 768-dim float32 embedding via Gemini Embeddings API and track tokens under 'memory'."""
        import numpy as np

        clean = str(text or "").strip()[:4000]
        if not clean:
            return None
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{EMBEDDING_MODEL}:embedContent?key={self.api_key}"
        body = {
            "model": f"models/{EMBEDDING_MODEL}",
            "content": {"parts": [{"text": clean}]},
            "taskType": task_type,
            "outputDimensionality": EMBEDDING_DIM,
        }
        async with self.session.post(
            url, json=body, timeout=aiohttp.ClientTimeout(total=timeout)
        ) as resp:
            raw = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"Gemini embed HTTP {resp.status}: {raw[:240]}")
            data = json.loads(raw)
        values = ((data.get("embedding") or {}).get("values")) or []
        if not values:
            return None
        try:
            est_tokens = max(1, len(clean) // 4)
            self.storage.record_token_usage(
                model=EMBEDDING_MODEL,
                prompt_tokens=est_tokens,
                output_tokens=0,
                thought_tokens=0,
                cached_tokens=0,
                chat_id=chat_id,
                category="memory",
            )
        except Exception as exc:
            print(f"LUMEN_USAGE embed_record_err={exc}", flush=True)
        return np.asarray(values, dtype=np.float32).tobytes()

    async def _index_message_safe(self, msg_id: int, chat_id: str, text: str) -> None:
        try:
            vec = await self.embed_text(text, task_type="RETRIEVAL_DOCUMENT", chat_id=chat_id)
            if vec:
                self.storage.save_message_embedding(msg_id, chat_id, vec, model=EMBEDDING_MODEL)
        except Exception as exc:
            print(f"LUMEN_RAG index_err msg={msg_id} err={str(exc)[:160]}", flush=True)

    def _schedule_message_index(self, msg_id: int | None, chat_id: str, text: str) -> None:
        if not msg_id or not _should_index_message(text):
            return
        if not hasattr(self, "_rag_tasks"):
            self._rag_tasks: set[asyncio.Task[Any]] = set()
        t = asyncio.create_task(self._index_message_safe(msg_id, chat_id, text))
        self._rag_tasks.add(t)
        t.add_done_callback(self._rag_tasks.discard)

    async def _run_tool(
        self,
        user: UserProfile,
        name: str,
        args: dict[str, Any],
        attachments_out: list[OutgoingPhoto] | None = None,
    ) -> Any:
        required_cap = TOOL_CAPABILITY_MAP.get(name)
        if required_cap is None:
            return {"error": f"Unknown tool: {name}"}
        if required_cap == "__admin__":
            if not user.is_admin:
                return {"error": "Access denied: admin only"}
        elif not user.has_cap(required_cap):
            return {"error": f"Access denied: capability '{required_cap}' is disabled for this user"}

        if name == "update_my_profile":
            updated = self.users.update_own_profile(
                user.chat_id,
                timezone=args.get("timezone") if "timezone" in args else None,
                style_instructions=args.get("style_instructions") if "style_instructions" in args else None,
            )
            return {
                "ok": True,
                "timezone": updated.timezone,
                "style_instructions": updated.style_instructions,
            }

        if name == "get_health_snapshot":
            snap = await self.ha.get_health_snapshot()
            if self.health_owner_label:
                snap["owner"] = self.health_owner_label
            return snap

        if name == "list_entities":
            return await self.ha.list_entities(
                domain=str(args.get("domain", "")),
                query=str(args.get("query", "")),
                area=str(args.get("area", "")),
                user=user,
            )

        if name == "get_states":
            return await self.ha.get_states(list(args.get("entity_ids") or []), user=user)

        if name == "get_history":
            return await self.ha.get_history(
                list(args.get("entity_ids") or []),
                range_str=str(args.get("range", "7d")),
                user=user,
            )

        if name == "get_calendar_events":
            return await self.ha.get_calendar_events(
                entity_id=str(args.get("entity_id") or ""),
                hours_ahead=int(args.get("hours_ahead") or 36),
            )

        if name == "get_shopping_list":
            return await self.ha.get_shopping_list(
                authors_map=self.storage.get_shopping_authors_map(),
                name_lookup=self._name_lookup,
            )

        if name == "update_shopping_list":
            return await self.ha.update_shopping_list(
                str(args.get("action", "")),
                list(args.get("items") or []),
                author_chat_id=user.chat_id,
                author_name=user.effective_name,
                storage=self.storage,
                name_lookup=self._name_lookup,
            )

        if name in ("get_home_products", "update_home_products"):
            pantry_eid = await self.ha.resolve_pantry_entity(self.pantry_todo_entity)
            if not pantry_eid:
                return {
                    "error": (
                        "Список продуктів удома ще не створено в Home Assistant. "
                        "Додай інтеграцію Local To-do з назвою «Холодильник» у Налаштування → Пристрої та сервіси."
                    )
                }
            if name == "get_home_products":
                return await self.ha.get_pantry_list(pantry_eid)
            return await self.ha.update_pantry_list(
                pantry_eid,
                str(args.get("action", "")),
                list(args.get("items") or []),
                note=str(args.get("note") or ""),
            )

        if name == "control_entity":
            return await self.ha.control_entity(
                str(args.get("entity_id", "")),
                str(args.get("action", "")),
                args.get("params") if isinstance(args.get("params"), dict) else None,
                user=user,
            )

        if name == "announce":
            msg = str(args.get("message", "")).strip()
            allow_sleep = bool(args.get("allow_while_sleeping", False))
            if self.speech_fn is not None and msg:
                sp_res = await self.speech_fn(msg, allow_sleep)
                return {
                    "ok": bool(sp_res.get("ok")),
                    "played": bool(sp_res.get("played")),
                    "skipped": sp_res.get("skipped"),
                    "message": msg,
                }
            return await self.ha.announce(msg, allow_sleep)

        if name == "remember_fact":
            raw_scope = str(args.get("scope") or "personal").strip().lower()
            if raw_scope == HOUSEHOLD_SCOPE:
                if not user.has_cap("household_memory"):
                    return {"error": "Access denied: household_memory is disabled for this user"}
                scope = HOUSEHOLD_SCOPE
            elif raw_scope == "short_term":
                scope = short_term_scope(user.chat_id)
            else:
                scope = user.chat_id
            return self.storage.remember_fact(scope, str(args.get("key", "")), str(args.get("value", "")), author_chat_id=user.chat_id)

        if name == "forget_fact":
            raw_scope = str(args.get("scope") or "personal").strip().lower()
            if raw_scope == HOUSEHOLD_SCOPE:
                if not user.has_cap("household_memory"):
                    return {"error": "Access denied: household_memory is disabled for this user"}
                scope = HOUSEHOLD_SCOPE
            elif raw_scope == "short_term":
                scope = short_term_scope(user.chat_id)
            else:
                scope = user.chat_id
            return self.storage.forget_fact(scope, str(args.get("key", "")))

        if name == "generate_image":
            img_prompt = str(args.get("prompt") or "").strip()[:1000]
            if not img_prompt:
                return {"error": "Порожній опис для генерації картинки"}
            caption = str(args.get("caption") or "").strip()[:300]
            photo_bytes, mime = await self._generate_image_bytes(img_prompt, chat_id=user.chat_id)
            ext = "jpg" if "jpeg" in mime else "png"
            if attachments_out is not None:
                attachments_out.append(OutgoingPhoto(data=photo_bytes, caption=caption, filename=f"lumen_gen.{ext}"))
            return {"ok": True, "attached": True, "bytes": len(photo_bytes)}

        if name == "camera_snapshot":
            eid = str(args.get("entity_id") or "").strip()
            caption = str(args.get("caption") or f"Камера {eid}").strip()[:300]
            photo_bytes, mime = await self.ha.get_camera_snapshot(eid, user=user)
            ext = "png" if "png" in mime else "jpg"
            if attachments_out is not None:
                attachments_out.append(OutgoingPhoto(data=photo_bytes, caption=caption, filename=f"camera.{ext}"))
            return {"ok": True, "entity_id": eid, "attached": True, "bytes": len(photo_bytes)}

        if name == "plot_chart":
            eid = str(args.get("entity_id") or "").strip()
            range_str = str(args.get("range") or "7d").strip()
            hist = await self.ha.get_history([eid], range_str=range_str, user=user)
            series = (hist.get("series") or {}).get(eid)
            if not series:
                return {"error": f"Немає історії або доступу до {eid}"}
            pts = series.get("points") or []
            title = str(args.get("title") or f"{eid} ({range_str})").strip()
            unit = str(args.get("unit") or "").strip()
            png_bytes = render_line_chart(title=title, points=pts, unit=unit)
            if attachments_out is not None:
                attachments_out.append(OutgoingPhoto(data=png_bytes, caption=title, filename="chart.png"))
            return {"ok": True, "entity_id": eid, "points": len(pts), "attached": True}

        if name == "create_reminder":
            for_name = str(args.get("for_resident") or "").strip()
            dur_raw = args.get("duration_minutes")
            duration_min = int(dur_raw) if dur_raw is not None and str(dur_raw).strip() != "" else None
            if duration_min is not None and (duration_min < 1 or duration_min > 1440):
                return {"error": "duration_minutes має бути від 1 до 1440."}
            raw_repeat = str(args.get("repeat") or "").strip().lower()
            if raw_repeat in ("once", "none", "single"):
                repeat_rule = ""
            elif raw_repeat in ("daily", "weekdays", "weekly"):
                repeat_rule = raw_repeat
            elif re.fullmatch(r"every_\d+[mh]", raw_repeat):
                unit = raw_repeat[-1]
                num = int(raw_repeat[6:-1])
                min_m = 1 if duration_min is not None else 5
                if (unit == "m" and (num < min_m or num > 1440)) or (unit == "h" and (num < 1 or num > 168)):
                    return {"error": f"Для {'обмеженої в часі' if duration_min is not None else 'безстрокової'} задачі інтервал має бути від every_{min_m}m до every_1440m або every_1h..every_168h."}
                repeat_rule = raw_repeat
            elif raw_repeat:
                return {"error": f"Невідома періодичність '{raw_repeat}'. Використовуй: once, daily, weekdays, weekly, every_Nm або every_Nh."}
            else:
                repeat_rule = ""

            action_prompt = str(args.get("action_prompt") or "").strip()[:2000]
            speak_flag = bool(args.get("speak"))
            delay_min_raw = args.get("delay_minutes")
            delay_min = int(delay_min_raw) if delay_min_raw is not None and str(delay_min_raw).strip() != "" else None
            when_str = str(args.get("when_local") or "").strip()

            def _resolve_fire_at(tz_obj: ZoneInfo) -> int:
                if delay_min is not None:
                    if delay_min < 1 or delay_min > 525600:
                        raise ValueError("delay_minutes має бути від 1 до 525600.")
                    return int(time.time()) + delay_min * 60
                if not when_str:
                    raise ValueError("Вкажи when_local (YYYY-MM-DD HH:MM) або delay_minutes.")
                return parse_local_datetime(when_str, tz_obj)

            def _resolve_expires_at(fire_ts: int) -> int | None:
                if duration_min is not None:
                    return int(fire_ts) + duration_min * 60
                # Auto-cap frequent minute-level tasks at 60 min if user didn't specify duration
                m_int = re.fullmatch(r"every_(\d+)m", repeat_rule)
                if m_int and int(m_int.group(1)) < 15:
                    return int(fire_ts) + 3600
                return None

            if for_name.lower() in ("all", "всі", "всім", "усі", "усім", "everyone"):
                if not user.has_cap("reminders_others"):
                    return {"error": "Access denied: reminders_others is disabled for this user"}
                if action_prompt and not user.is_admin:
                    return {"error": "Access denied: заплановані AI-задачі для інших доступні лише адміністратору."}
                targets = [u for u in self.users.list_approved_residents() if not u.is_system]
                created_list = []
                for tu in targets:
                    tz_t = tu.zoneinfo()
                    fire_at = _resolve_fire_at(tz_t)
                    if fire_at <= int(time.time()):
                        continue
                    exp_at = _resolve_expires_at(fire_at)
                    c = self.storage.create_reminder(
                        target_chat_id=tu.chat_id,
                        author_chat_id=user.chat_id,
                        text=str(args.get("text") or ""),
                        fire_at=fire_at,
                        tz_name=tu.timezone,
                        repeat_rule=repeat_rule,
                        action_prompt=action_prompt,
                        speak=speak_flag,
                        expires_at=exp_at,
                    )
                    created_list.append({"id": c["id"], "for": tu.effective_name, "when_local": format_local_ts(c["fire_at"], tz_t), "repeat": repeat_rule})
                if not created_list:
                    return {"error": "Час нагадування вже минув або немає активних мешканців."}
                return {"ok": True, "created": created_list}
            target_user = user
            if for_name:
                found = self.users.find_by_name(for_name)
                if found is None:
                    names = [u.effective_name for u in self.users.list_approved_residents()]
                    return {"error": f"Не знайдено мешканця '{for_name}'. Доступні: {', '.join(names)}"}
                if found.chat_id != user.chat_id:
                    if not user.has_cap("reminders_others"):
                        return {"error": "Access denied: reminders_others is disabled for this user"}
                    if action_prompt and not user.is_admin:
                        return {"error": "Access denied: заплановані AI-задачі для інших доступні лише адміністратору."}
                    target_user = found
            target_tz = target_user.zoneinfo()
            fire_at = _resolve_fire_at(target_tz)
            if fire_at <= int(time.time()):
                return {"error": "Час нагадування вже минув. Вкажи майбутній час."}
            exp_at = _resolve_expires_at(fire_at)
            created = self.storage.create_reminder(
                target_chat_id=target_user.chat_id,
                author_chat_id=user.chat_id,
                text=str(args.get("text") or ""),
                fire_at=fire_at,
                tz_name=target_user.timezone,
                repeat_rule=repeat_rule,
                action_prompt=action_prompt,
                speak=speak_flag,
                expires_at=exp_at,
            )
            return {
                "ok": True,
                "id": created["id"],
                "for": target_user.effective_name,
                "when_local": format_local_ts(created["fire_at"], target_tz),
                "expires_local": format_local_ts(exp_at, target_tz) if exp_at else "",
                "timezone": target_user.timezone,
                "text": created["text"],
                "repeat": created["repeat_rule"],
                "action_prompt": created["action_prompt"],
                "speak": bool(created["speak"]),
            }

        if name == "list_reminders":
            rows = self.storage.list_reminders_for_user(user.chat_id, include_sent=False)
            items = []
            for r in rows:
                t_user = self.users.get(r["target_chat_id"])
                tz = t_user.zoneinfo() if t_user else ZoneInfo(r.get("timezone") or "Europe/Kyiv")
                items.append({
                    "id": r["id"],
                    "text": r["text"],
                    "kind": r.get("kind") or "reminder",
                    "repeat": r.get("repeat_rule") or "",
                    "action_prompt": r.get("action_prompt") or "",
                    "speak": bool(r.get("speak")),
                    "run_count": int(r.get("run_count") or 0),
                    "expires_local": format_local_ts(r["expires_at"], tz) if r.get("expires_at") else "",
                    "when_local": format_local_ts(r["fire_at"], tz),
                    "timezone": r["timezone"],
                    "for": self._name_lookup(r["target_chat_id"]),
                    "from": self._name_lookup(r["author_chat_id"]),
                })
            return {"count": len(items), "reminders": items}

        if name == "update_reminder":
            rid = int(args.get("id") or 0)
            existing = self.storage.get_reminder(rid)
            if not existing or existing["status"] != "pending":
                return {"error": f"Активне нагадування #{rid} не знайдено."}
            if existing["target_chat_id"] != user.chat_id and existing["author_chat_id"] != user.chat_id:
                return {"error": "Access denied: це чуже нагадування."}
            t_user = self.users.get(existing["target_chat_id"])
            tz = t_user.zoneinfo() if t_user else ZoneInfo(existing.get("timezone") or "Europe/Kyiv")
            new_fire = None
            if args.get("when_local"):
                new_fire = parse_local_datetime(str(args["when_local"]), tz)
                if new_fire <= int(time.time()):
                    return {"error": "Новий час нагадування вже минув."}
            new_repeat = None
            if "repeat" in args and args["repeat"] is not None:
                rr = str(args["repeat"]).strip().lower()
                if rr in ("once", "none", "single", ""):
                    new_repeat = ""
                elif rr in ("daily", "weekdays", "weekly"):
                    new_repeat = rr
                elif re.fullmatch(r"every_\d+[mh]", rr):
                    unit = rr[-1]
                    num = int(rr[6:-1])
                    if (unit == "m" and (num < 5 or num > 1440)) or (unit == "h" and (num < 1 or num > 168)):
                        return {"error": "Інтервал має бути від every_5m до every_1440m або від every_1h до every_168h."}
                    new_repeat = rr
                else:
                    return {"error": f"Невідома періодичність '{rr}'."}
            new_prompt = str(args["action_prompt"]) if "action_prompt" in args and args["action_prompt"] is not None else None
            if new_prompt and existing["target_chat_id"] != user.chat_id and not user.is_admin:
                return {"error": "Access denied: заплановані AI-задачі для інших доступні лише адміністратору."}
            new_speak = bool(args["speak"]) if "speak" in args and args["speak"] is not None else None
            updated = self.storage.update_reminder_for_user(
                rid,
                user.chat_id,
                text=str(args["text"]) if args.get("text") else None,
                fire_at=new_fire,
                tz_name=t_user.timezone if t_user else existing["timezone"],
                repeat_rule=new_repeat,
                action_prompt=new_prompt,
                speak=new_speak,
            )
            if not updated:
                return {"error": "Не вдалося оновити нагадування."}
            return {
                "ok": True,
                "id": updated["id"],
                "text": updated["text"],
                "repeat": updated.get("repeat_rule") or "",
                "action_prompt": updated.get("action_prompt") or "",
                "speak": bool(updated.get("speak")),
                "when_local": format_local_ts(updated["fire_at"], tz),
            }

        if name == "delete_reminder":
            rid = int(args.get("id") or 0)
            ok = self.storage.cancel_reminder_for_user(rid, user.chat_id)
            return {"ok": ok, "id": rid} if ok else {"error": f"Не знайдено або немає доступу до нагадування #{rid}."}

        if name == "alert_admin":
            reason = str(args.get("reason") or "").strip()[:500]
            urgency = str(args.get("urgency") or "urgent").strip().lower()
            if not reason:
                return {"error": "Не вказано причину сповіщення."}
            if self.alert_admin_cb is None:
                return {"error": "Сповіщення адміністратора зараз недоступне."}
            await self.alert_admin_cb(user, reason, urgency)
            return {"ok": True, "notified": True}

        if name == "get_resident_status":
            target_name = str(args.get("name") or "").strip()
            target = self.users.find_by_name(target_name)
            if target is None:
                names = [u.effective_name for u in self.users.list_approved_residents()]
                return {"error": f"Мешканця '{target_name}' не знайдено. Доступні: {', '.join(names)}"}
            now_ts = int(time.time())
            tz = target.zoneinfo()
            last_ts = self.storage.get_last_user_message_ts(target.chat_id)
            checkins = [c for c in self.storage.get_pending_checkins() if str(c["target_chat_id"]) == target.chat_id]
            checkin_info: dict[str, Any] | None = None
            if checkins:
                c = checkins[0]
                stage = int(c.get("escalation_stage") or 0)
                stage_label = {0: "очікується наступний", 1: "надіслано ранкове повідомлення (чекаємо відповідь)", 2: "надіслано повторне м'яке нагадування"}.get(stage, str(stage))
                checkin_info = {
                    "status": stage_label,
                    "next_local": format_local_ts(c["fire_at"], tz),
                    "escalated_at_local": format_local_ts(c["escalated_at"], tz) if c.get("escalated_at") else None,
                }
            alerts_raw = self.storage.list_care_alerts(target.chat_id, since_ts=now_ts - 7 * 86400, limit=10)
            alerts = [
                {"when_local": format_local_ts(a["ts"], tz), "urgency": a["urgency"], "reason": a["reason"]}
                for a in alerts_raw
            ]
            return {
                "name": target.effective_name,
                "timezone": target.timezone,
                "last_seen_local": format_local_ts(last_ts, tz) if last_ts else None,
                "last_seen_hours_ago": round((now_ts - last_ts) / 3600.0, 1) if last_ts else None,
                "checkin": checkin_info,
                "recent_alerts_7d": alerts,
                "note": "Особиста переписка мешканця приватна й не передається.",
            }

        if name == "web_search":
            return await self._web_search(str(args.get("query", "")), chat_id=user.chat_id)

        if name in ("tg_list_dialogs", "tg_read_messages", "tg_search_channels"):
            if not self.tg_reader or not self.tg_reader.enabled:
                return {"error": "Telegram reader (Telethon) не підключений"}
            if name == "tg_list_dialogs":
                return await self.tg_reader.list_dialogs(
                    query=str(args.get("query", "")),
                    only_channels=bool(args.get("only_channels", False)),
                    limit=int(args.get("limit") or 30),
                )
            if name == "tg_read_messages":
                return await self.tg_reader.read_messages(
                    chat=str(args.get("chat", "")),
                    limit=int(args.get("limit") or 20),
                    search=str(args.get("search", "")),
                )
            return await self.tg_reader.search_channels(
                query=str(args.get("query", "")),
                limit=int(args.get("limit") or 15),
            )

        if name in ("silpo_list_tools", "silpo_call"):
            if not self.silpo or not self.silpo.enabled:
                return {"error": "Silpo MCP не підключений"}
            if name == "silpo_list_tools":
                return await self.silpo.list_tools(query=str(args.get("query", "")))
            return await self.silpo.call_tool(
                tool_name=str(args.get("tool", "")),
                arguments=args.get("arguments") if isinstance(args.get("arguments"), dict) else {},
            )

        if name == "get_lumen_help":
            import os as _os

            guide_path = _os.path.join(_os.path.dirname(__file__), "lumen_guide.md")
            try:
                with open(guide_path, "r", encoding="utf-8") as fh:
                    full_guide = fh.read()
            except OSError as exc:
                return {"error": f"Не вдалося прочитати довідник: {exc}"}
            topic = str(args.get("topic") or "").strip().lower()
            if not topic:
                if not user.is_admin and "## адмін" in full_guide:
                    full_guide = full_guide.split("## адмін", 1)[0].strip()
                return {"guide": full_guide}
            if topic in ("адмін", "admin") and not user.is_admin:
                return {"error": "Цей розділ доступний лише адміністратору."}
            sections = full_guide.split("\n## ")
            for sec in sections[1:]:
                header, _, body = sec.partition("\n")
                if topic in header.strip().lower():
                    return {"topic": header.strip(), "guide": body.strip()}
            return {"guide": full_guide.split("## адмін", 1)[0].strip() if not user.is_admin else full_guide}

        if name in ("list_books", "book_control", "find_book_scene", "get_book_context", "send_household_message", "create_poll", "get_poll_results"):
            cb = self.book_callbacks.get(name)
            if cb is None:
                return {"error": f"Інструмент {name} недоступний"}
            return await cb(user, args)

        if name in ("study_list_courses", "study_upsert_course", "study_add_card", "study_get_due_cards", "study_review_card"):
            now_ts = int(time.time())
            if name == "study_list_courses":
                return {"courses": self.storage.list_study_courses(user.chat_id, now_ts=now_ts)}
            if name == "study_upsert_course":
                return self.storage.upsert_study_course(
                    chat_id=user.chat_id,
                    title=str(args.get("title") or ""),
                    kind=str(args.get("kind") or "language"),
                    level=str(args.get("level") or ""),
                    goal=str(args.get("goal") or ""),
                    current_topic=str(args.get("current_topic") or ""),
                    pace=str(args.get("pace") or "standard"),
                )
            if name == "study_add_card":
                return self.storage.add_study_card(
                    chat_id=user.chat_id,
                    course_id=int(args["course_id"]),
                    prompt=str(args.get("prompt") or ""),
                    answer=str(args.get("answer") or ""),
                    note=str(args.get("note") or ""),
                    due_now=bool(args.get("due_now", False)),
                    now_ts=now_ts,
                )
            if name == "study_get_due_cards":
                cid_arg = int(args["course_id"]) if args.get("course_id") is not None else None
                cards = self.storage.get_due_study_cards(
                    chat_id=user.chat_id,
                    course_id=cid_arg,
                    limit=int(args.get("limit") or 5),
                    now_ts=now_ts,
                )
                return {"due_cards": cards}
            tz = user.zoneinfo()
            local_dt = datetime.fromtimestamp(int(now_ts), tz=tz)
            from datetime import timedelta as _td
            local_day = local_dt.strftime("%Y-%m-%d")
            yest_day = (local_dt - _td(days=1)).strftime("%Y-%m-%d")
            return self.storage.review_study_card(
                chat_id=user.chat_id,
                card_id=int(args["card_id"]),
                rating=str(args.get("rating") or "good"),
                local_day=local_day,
                yesterday_day=yest_day,
                now_ts=now_ts,
            )

        return {"error": f"Unknown tool: {name}"}

    async def _generate_image_bytes(self, prompt: str, chat_id: str = "") -> tuple[bytes, str]:
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseModalities": ["IMAGE", "TEXT"]},
        }
        data = await self._generate(self.image_model, body, timeout=60, chat_id=chat_id)
        for cand in (data.get("candidates") or []):
            for part in ((cand.get("content") or {}).get("parts") or []):
                inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(inline, dict) and inline.get("data"):
                    mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/png")
                    return base64.b64decode(inline["data"]), mime
        raise RuntimeError("Gemini не повернув зображення (модель могла не підтримати генерацію).")

    async def synthesize_tts_pcm(
        self,
        text: str,
        voice: str | None = None,
        style_hint: str = "",
        timeout: int = 60,
        chat_id: str = "",
    ) -> tuple[bytes, int]:
        """Synthesize speech via Gemini TTS and return (raw_pcm_bytes, sample_rate_hz).
        Passes through _generate so usageMetadata is tracked in /tokens.
        """
        clean_text = str(text or "").strip()
        if not clean_text:
            raise ValueError("Empty TTS text")
        part: dict[str, Any] = {"text": clean_text}
        hint_lower = str(style_hint or "").strip().lower()
        # Apply structured delivery style ONLY for news bulletins so everything else stays lively and expressive.
        use_news_style = "радіоновин" in hint_lower or "news anchor" in hint_lower or hint_lower == "news"
        if use_news_style:
            part["speechMetadata"] = {
                "style": "neutral, calm radio news anchor, steady factual pace, even intonation, no theatrical emotion"
            }
        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [part]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {
                            "voiceName": str(voice or self.tts_voice or "Milo"),
                        }
                    }
                },
            },
        }
        try:
            data = await self._generate(self.tts_model, body, timeout=timeout, chat_id=chat_id)
        except Exception as exc:
            if "speechMetadata" not in part:
                raise
            print(f"LUMEN_TTS style_fallback model={self.tts_model} err={str(exc)[:180]}", flush=True)
            part.pop("speechMetadata", None)
            data = await self._generate(self.tts_model, body, timeout=timeout, chat_id=chat_id)
        for cand in (data.get("candidates") or []):
            for part in ((cand.get("content") or {}).get("parts") or []):
                inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(inline, dict) and inline.get("data"):
                    mime = str(inline.get("mimeType") or inline.get("mime_type") or "")
                    rate_m = re.search(r"rate=(\d+)", mime)
                    hint_rate = int(rate_m.group(1)) if rate_m else 24000
                    raw_audio = base64.b64decode(inline["data"])
                    return extract_pcm_from_wav_or_raw(raw_audio, default_rate=hint_rate)
        raise RuntimeError("Gemini TTS не повернув аудіодані.")

    async def analyze_camera_event(
        self,
        camera_entity_id: str,
        topic: str,
        message: str,
        image_bytes: bytes,
        image_mime: str = "image/jpeg",
    ) -> str:
        """Analyze a motion-triggered camera snapshot against household memory (e.g. a pet vs an intruder)."""
        hh_facts = self.storage.list_facts(HOUSEHOLD_SCOPE)
        facts_block = "\n".join(f"- {f['key']}: {f['value']}" for f in hh_facts) if hh_facts else "(порожньо)"
        prompt = (
            f"Спрацювала камера {camera_entity_id} (topic={topic}). Повідомлення HA: {message}\n"
            f"Відомі факти про дім і домашніх улюбленців:\n{facts_block}\n\n"
            "Подивися на кадр. Якщо це домашній улюбленець, тінь, робот-пилосос або рутина — відповідай рівно одним словом: SILENT\n"
            "Якщо бачиш людину, незнайомця, відчинені двері/вікно або щось підозріле — напиши 1–2 стислих речення українською, що саме на кадрі."
        )
        body = {
            "contents": [{
                "role": "user",
                "parts": [
                    {"inlineData": {"mimeType": image_mime, "data": base64.b64encode(image_bytes).decode("ascii")}},
                    {"text": prompt},
                ],
            }],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 256},
        }
        # Use lighter/cheaper model for routine motion camera checks
        data = await self._generate(self.news_model, body, timeout=30, chat_id=HOUSEHOLD_CHAT_ID)
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError("Empty Gemini response for camera event")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        if not text:
            raise RuntimeError("Empty text for camera event")
        return text

    async def _web_search(self, query: str, chat_id: str = "") -> dict[str, Any]:
        q = query.strip()[:300]
        if not q:
            return {"error": "Empty query"}
        body = {
            "contents": [{"role": "user", "parts": [{"text": f"Знайди актуальну інформацію та дай стислий фактологічний підсумок українською по запиту: {q}"}]}],
            "tools": [{"google_search": {}}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 2048},
        }
        data = await self._generate(self.news_model, body, timeout=25, chat_id=chat_id)
        candidates = data.get("candidates") or []
        if not candidates:
            return {"summary": "Нічого не знайдено.", "sources": []}
        cand = candidates[0]
        parts = (cand.get("content") or {}).get("parts") or []
        summary = "".join(p.get("text", "") for p in parts).strip()
        sources = []
        gm = cand.get("groundingMetadata") or {}
        for ch in (gm.get("groundingChunks") or [])[:5]:
            web_info = ch.get("web") or {}
            if web_info.get("uri"):
                sources.append({"title": web_info.get("title", ""), "url": web_info["uri"]})
        return {"query": q, "summary": summary, "sources": sources}

    def _build_system_instruction(self, user: UserProfile, now_ts: int) -> str:
        tz = user.zoneinfo()
        now_dt = datetime.fromtimestamp(now_ts, tz=tz)
        weekday = UK_WEEKDAYS[now_dt.weekday()]
        now_str = now_dt.strftime("%Y-%m-%d %H:%M")

        residents = [u.effective_name for u in self.users.list_approved_residents()]
        parts = [CORE_RULES_PROMPT]
        if residents and not user.is_system:
            parts.append(f"\nМешканці дому: {', '.join(residents)}.")
        parts.append(f"Ти зараз говориш з: {user.effective_name}.")
        parts.append(f"Поточний локальний час ({user.timezone}): {now_str} ({weekday}).")

        if user.style_instructions.strip():
            parts.append(f"\n{user.style_instructions.strip()}")
        elif not user.is_system:
            parts.append(f"\n{ONBOARDING_HINT}")

        if user.has_cap("care_escalation"):
            parts.append(
                "\nТурбота та безпека: якщо співрозмовник повідомляє про погане самопочуття, падіння, сильний біль, "
                "високий тиск, запаморочення або просить покликати/повідомити адміністратора — спокійно підтримай, нагадай про екстрений "
                "номер 112 (якщо ситуація гостра) і НЕГАЙНО виклич alert_admin. "
                "Звичайні побутові розмови НІКОЛИ не пересилай адміністратору."
            )

        if user.has_cap("household_memory"):
            hh_facts = self.storage.list_facts(HOUSEHOLD_SCOPE)
            if hh_facts:
                lines = [f"- {f['key']}: {f['value']}" for f in hh_facts]
                parts.append("\nСпільна пам'ять дому:\n" + "\n".join(lines))

        personal_facts = self.storage.list_facts(user.chat_id)
        if personal_facts:
            lines = [f"- {f['key']}: {f['value']}" for f in personal_facts]
            parts.append("\nОсобиста пам'ять про цього співрозмовника:\n" + "\n".join(lines))

        short_facts = self.storage.list_facts(short_term_scope(user.chat_id))
        if short_facts:
            lines = [f"- {f['key']}: {f['value']}" for f in short_facts]
            parts.append("\nКороткострокові нотатки (останні ~7 днів: їжа, вага, тренування, плани):\n" + "\n".join(lines))
        return "\n".join(parts)

    async def _maybe_update_summary(self, user: UserProfile, oldest_recent_id: int) -> str:
        """Fold older unsummarized messages into a compact summary using cheap news_model (flash-lite)."""
        prev_summary, last_id = self.storage.get_conversation_summary(user.chat_id)
        if oldest_recent_id <= last_id:
            return prev_summary
        older = self.storage.get_messages_between(user.chat_id, after_id=last_id, before_id=oldest_recent_id, limit=40)
        if len(older) < 12:
            return prev_summary
        lines = []
        for m in older:
            who = "Користувач" if m["role"] == "user" else "Люмен"
            txt = str(m["text"] or "").strip().replace("\n", " ")[:240]
            lines.append(f"{who}: {txt}")
        prev_block = f"Попередня вижимка:\n{prev_summary}\n\n" if prev_summary else ""
        prompt = (
            f"{prev_block}Нові старі репліки діалогу:\n" + "\n".join(lines) + "\n\n"
            "Стисло (до 1500 символів українською) онови вижимку розмови: головні теми, домовленості, відкриті питання, важливі деталі. "
            "Без привітань, без форматування, лише факти."
        )
        try:
            data = await self._generate(
                self.news_model,
                {
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.1, "maxOutputTokens": 512},
                },
                timeout=20,
                chat_id=user.chat_id,
            )
            cands = data.get("candidates") or []
            parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
            new_sum = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()[:2200]
            if new_sum:
                new_last_id = int(older[-1]["id"])
                self.storage.set_conversation_summary(user.chat_id, new_sum, new_last_id)
                print(f"LUMEN_SUMMARY updated user={user.chat_id} folded={len(older)} len={len(new_sum)}", flush=True)
                return new_sum
        except Exception as exc:
            print(f"LUMEN_SUMMARY err user={user.chat_id} err={exc}", flush=True)
        return prev_summary

    async def _classify_thinking_mode(
        self,
        user_text: str,
        has_attachment: bool,
        last_model_preview: str = "",
        chat_id: str = "",
    ) -> tuple[int, str, int]:
        """Classify chat turn via flash-lite into FAST (0), THINK (1024), or FALLBACK (256)."""
        t0 = time.monotonic()
        clean_text = str(user_text or "").strip()[:600]
        if not clean_text and has_attachment:
            return THINK_BUDGET_DEEP, "THINK", 0
        ctx_parts = []
        if last_model_preview:
            ctx_parts.append(f"Попередня відповідь асистента: {last_model_preview[:200]}")
        if has_attachment:
            ctx_parts.append("Є вкладення (фото/аудіо/файл).")
        ctx_parts.append(f"Повідомлення користувача: {clean_text}")
        body = {
            "systemInstruction": {"parts": [{"text": ROUTER_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": "\n".join(ctx_parts)}]}],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 8},
        }
        try:
            data = await self._generate(self.news_model, body, timeout=5, chat_id=chat_id)
            cands = data.get("candidates") or []
            parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
            raw = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip().upper()
            ms = int((time.monotonic() - t0) * 1000)
            if "FAST" in raw and "THINK" not in raw:
                return THINK_BUDGET_FAST, "FAST", ms
            if "THINK" in raw:
                return THINK_BUDGET_DEEP, "THINK", ms
            return THINK_BUDGET_FALLBACK, "FALLBACK", ms
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            print(f"LUMEN_ROUTER err={exc} ms={ms}", flush=True)
            return THINK_BUDGET_FALLBACK, "FALLBACK", ms

    async def chat(
        self,
        user: UserProfile,
        user_text: str,
        attachment: tuple[str, bytes] | None = None,
        now_ts: int | None = None,
        deep_thinking: bool = False,
        voice_mode: bool = False,
    ) -> ChatResult:
        current_ts = int(time.time()) if now_ts is None else int(now_ts)
        tz = user.zoneinfo()
        history_limit = 6 if user.is_system else 20
        history = self.storage.get_recent_messages(user.chat_id, limit=history_limit)
        oldest_recent_id = int(history[0]["id"]) if history and history[0].get("id") else None
        conv_summary = ""
        if not user.is_system and oldest_recent_id is not None:
            conv_summary = await self._maybe_update_summary(user, oldest_recent_id)
        contents: list[dict[str, Any]] = []
        for m in history:
            role = "user" if m["role"] == "user" else "model"
            ts_prefix = f"[{format_local_ts(m['ts'], tz)}] " if m.get("ts") else ""
            # Trim huge older model replies to avoid re-sending walls of text on every turn
            m_text = str(m["text"] or "")
            if role == "model" and len(m_text) > 900:
                m_text = m_text[:900] + "…"
            contents.append({"role": role, "parts": [{"text": f"{ts_prefix}{m_text}"}]})

        current_parts: list[dict[str, Any]] = []
        if attachment is not None:
            mime_type, raw_bytes = attachment
            current_parts.append({
                "inlineData": {
                    "mimeType": mime_type or "application/octet-stream",
                    "data": base64.b64encode(raw_bytes).decode("ascii"),
                }
            })
        prompt_text = user_text.strip() if user_text else (
            "Проаналізуй це вкладення (якщо це фото їжі — оціни калорії та БЖВ; якщо голосове — відповідай по суті)."
            if attachment else ""
        )
        if prompt_text:
            api_prompt = prompt_text
            if voice_mode:
                api_prompt += (
                    "\n\n(Голосовий режим: відповідай дуже стисло — 1–2 природні речення для озвучки, "
                    "без списків, таблиць і зайвих деталей.)"
                )
            current_parts.append({"text": f"[{format_local_ts(current_ts, tz)}] {api_prompt}"})

        contents.append({"role": "user", "parts": current_parts})

        sys_inst = self._build_system_instruction(user, current_ts)
        if conv_summary:
            sys_inst += f"\n\nСтисла вижимка попередніх розмов:\n{conv_summary}"
        allowed_decls = self.allowed_tool_declarations(user)
        final_text = ""
        announced_to_telegram = False
        started_media = False
        media_calls: list[dict[str, Any]] = []
        announced_messages: list[str] = []
        attachments_out: list[OutgoingPhoto] = []

        gen_cfg: dict[str, Any] = {"temperature": 0.7, "maxOutputTokens": 4096}
        if deep_thinking:
            print(f"LUMEN_ROUTER user={user.chat_id} mode=DYNAMIC budget=auto ms=0", flush=True)
        elif user.is_system:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": THINK_BUDGET_FAST}
        else:
            last_model_msg = ""
            for hm in reversed(history):
                if hm.get("role") != "user":
                    last_model_msg = str(hm.get("text") or "").strip().replace("\n", " ")[:200]
                    break
            budget, mode, ms = await self._classify_thinking_mode(
                prompt_text,
                has_attachment=(attachment is not None),
                last_model_preview=last_model_msg,
                chat_id=user.chat_id,
            )
            gen_cfg["thinkingConfig"] = {"thinkingBudget": budget}
            print(f"LUMEN_ROUTER user={user.chat_id} mode={mode} budget={budget} ms={ms}", flush=True)
            if mode == "THINK" and prompt_text and oldest_recent_id is not None:
                try:
                    t_emb = time.monotonic()
                    q_vec = await self.embed_text(prompt_text, task_type="RETRIEVAL_QUERY", chat_id=user.chat_id)
                    emb_ms = int((time.monotonic() - t_emb) * 1000)
                    if q_vec:
                        t_srch = time.monotonic()
                        windows, top_score = self.storage.search_message_embeddings(
                            user.chat_id,
                            q_vec,
                            before_id=oldest_recent_id,
                            top_k=12,
                            min_score=0.55,
                            window=2,
                        )
                        srch_ms = int((time.monotonic() - t_srch) * 1000)
                        print(f"LUMEN_RAG hits={len(windows)} top={top_score:.3f} emb_ms={emb_ms} search_ms={srch_ms}", flush=True)
                        if windows:
                            blocks = []
                            for w in windows:
                                w_lines = []
                                for wm in w:
                                    who = "Користувач" if wm["role"] == "user" else "Люмен"
                                    ts_s = f"[{format_local_ts(wm['ts'], tz)}] " if wm.get("ts") else ""
                                    w_txt = str(wm["text"] or "").strip().replace("\n", " ")
                                    if len(w_txt) > 500:
                                        w_txt = w_txt[:500] + "…"
                                    w_lines.append(f"  {ts_s}{who}: {w_txt}")
                                blocks.append("\n".join(w_lines))
                            sys_inst += (
                                "\n\nРелевантні фрагменти з попередніх розмов (архів, відсортовано за часом):\n"
                                + "\n---\n".join(blocks)
                            )
                except Exception as exc:
                    print(f"LUMEN_RAG search_err={str(exc)[:160]}", flush=True)

        for step in range(5):
            body: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": sys_inst}]},
                "contents": contents,
                "generationConfig": gen_cfg,
            }
            if allowed_decls:
                body["tools"] = [{"functionDeclarations": allowed_decls}]
            data = await self._generate(self.chat_model, body, timeout=60, chat_id=user.chat_id)
            candidates = data.get("candidates") or []
            if not candidates:
                final_text = "Щось не зміг сформувати відповідь. Спробуй ще раз."
                break
            finish_reason = candidates[0].get("finishReason") or ""
            if finish_reason and finish_reason != "STOP":
                print(f"LUMEN_GEMINI finishReason={finish_reason} step={step}", flush=True)
            model_content = candidates[0].get("content") or {}
            parts = model_content.get("parts") or []
            contents.append({"role": "model", "parts": parts})

            fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
            if not fn_calls:
                texts = [p.get("text", "") for p in parts if "text" in p and not p.get("thought")]
                final_text = "\n".join(t for t in texts if t).strip()
                break

            response_parts = []
            for fc in fn_calls:
                fn_name = fc.get("name", "")
                fn_args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                print(f"LUMEN_TOOL user={user.chat_id} step={step} name={fn_name} args={json.dumps(fn_args, ensure_ascii=False)[:160]}", flush=True)
                try:
                    res = await self._run_tool(user, fn_name, fn_args, attachments_out=attachments_out)
                except Exception as exc:
                    res = {"error": str(exc)}
                if fn_name == "announce" and isinstance(res, dict) and res.get("ok"):
                    msg_spoken = str(res.get("message") or fn_args.get("message") or "").strip()
                    if msg_spoken:
                        announced_messages.append(msg_spoken)
                    if res.get("delivered_to_telegram"):
                        announced_to_telegram = True
                if fn_name == "control_entity" and isinstance(res, dict) and not res.get("error"):
                    ent = str(fn_args.get("entity_id") or "").lower()
                    act = str(fn_args.get("action") or "").lower()
                    if (
                        (ent.startswith("script.") and act == "turn_on" and any(k in ent for k in ("radio", "music", "media", "play")))
                        or (ent.startswith("media_player.") and act in ("media_play", "play_media"))
                    ):
                        started_media = True
                        media_calls.append({
                            "entity_id": str(fn_args.get("entity_id") or ""),
                            "action": str(fn_args.get("action") or ""),
                            "params": fn_args.get("params") if isinstance(fn_args.get("params"), dict) else None,
                        })
                response_parts.append({
                    "functionResponse": {
                        "name": fn_name,
                        "response": {"result": res},
                    }
                })
            contents.append({"role": "user", "parts": response_parts})
            if announced_messages:
                final_text = "\n\n".join(announced_messages)
                break

        if not final_text:
            body_final = {
                "systemInstruction": {"parts": [{"text": sys_inst}]},
                "contents": contents + [{"role": "user", "parts": [{"text": "Дай коротку відповідь користувачу на основі вже зібраних даних (без нових викликів інструментів). Якщо потрібних даних не знайшлось — чесно скажи."}]}],
                "generationConfig": {
                    "temperature": 0.5,
                    "maxOutputTokens": 4096,
                    "thinkingConfig": {"thinkingBudget": 0},
                },
            }
            try:
                data_f = await self._generate(self.chat_model, body_final, timeout=45, chat_id=user.chat_id)
                cands_f = data_f.get("candidates") or []
                if cands_f:
                    parts_f = (cands_f[0].get("content") or {}).get("parts") or []
                    texts_f = [p.get("text", "") for p in parts_f if "text" in p and not p.get("thought")]
                    final_text = "\n".join(t for t in texts_f if t).strip()
            except Exception as exc:
                print(f"LUMEN_GEMINI final_turn_error={exc}", flush=True)
        if not final_text:
            final_text = "Перевірив дані, але не зміг сформулювати відповідь. Спробуй уточнити запит."

        final_text = strip_leading_ts(final_text)

        stored_user = prompt_text if attachment is None else f"[Вкладення: {attachment[0]}] {prompt_text}"
        u_msg_id = self.storage.add_message(user.chat_id, "user", stored_user, ts=current_ts)
        m_msg_id = self.storage.add_message(user.chat_id, "model", final_text, ts=int(time.time()))
        if not user.is_system:
            self._schedule_message_index(u_msg_id, user.chat_id, stored_user)
            self._schedule_message_index(m_msg_id, user.chat_id, final_text)
        return ChatResult(
            text=final_text,
            announced_to_telegram=announced_to_telegram,
            started_media=started_media,
            media_calls=media_calls or None,
            attachments=attachments_out or None,
        )

    async def process_news(self, title: str, description: str, link: str = "") -> dict[str, Any]:
        tok = TOKEN_CATEGORY.set("news")
        try:
            return await self._process_news_inner(title, description, link)
        finally:
            TOKEN_CATEGORY.reset(tok)

    async def _process_news_inner(self, title: str, description: str, link: str = "") -> dict[str, Any]:
        user_msg = f"Заголовок: {title}\nОпис: {description}\nПосилання: {link}"
        body = {
            "systemInstruction": {"parts": [{"text": NEWS_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_msg}]}],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 1024,
                "responseMimeType": "application/json",
            },
        }
        data = await self._generate(self.news_model, body, timeout=30, chat_id=HOUSEHOLD_CHAT_ID)
        candidates = data.get("candidates") or []
        if not candidates:
            return {"status": "retry", "reason_code": "empty_candidates"}
        parts = (candidates[0].get("content") or {}).get("parts") or []
        raw_text = "".join(p.get("text", "") for p in parts).strip()
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            return {"status": "retry", "reason_code": "invalid_json"}
        status = str(parsed.get("status", "retry")).lower().strip()
        if status not in ("keep", "skip", "retry"):
            status = "retry"
        return {
            "status": status,
            "reason_code": str(parsed.get("reason_code") or "ok"),
            "todo_item": parsed.get("todo_item") if isinstance(parsed.get("todo_item"), dict) else {},
        }

    async def generate_short_text(self, instructions: str, task_name: str = "") -> str:
        """Lightweight single-turn text generation via flash-lite (no history, no tools)."""
        res = await self.ask_lightweight(prompt=instructions, response_format="text", task_name=task_name)
        return str(res.get("data") or "")

    async def ask_lightweight(
        self,
        prompt: str,
        system_prompt: str = "",
        response_format: str = "text",
        task_name: str = "",
        temperature: float = 0.3,
        max_output_tokens: int = 1024,
    ) -> dict[str, Any]:
        """Unified lightweight endpoint via flash-lite (no history, no tools).
        Supports response_format='text' or 'json'.
        """
        clean_prompt = str(prompt or "").strip()[:6000]
        if not clean_prompt:
            return {"ok": False, "error": "empty_prompt", "data": "" if response_format != "json" else {}}
        fmt = "json" if str(response_format or "text").strip().lower() == "json" else "text"
        gen_cfg: dict[str, Any] = {
            "temperature": max(0.0, min(float(temperature), 1.5)),
            "maxOutputTokens": max(64, min(int(max_output_tokens), 4096)),
        }
        if fmt == "json":
            gen_cfg["responseMimeType"] = "application/json"
        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": clean_prompt}]}],
            "generationConfig": gen_cfg,
        }
        sys_txt = str(system_prompt or "").strip()[:4000]
        if sys_txt:
            body["systemInstruction"] = {"parts": [{"text": sys_txt}]}
        data = await self._generate(self.news_model, body, timeout=30, chat_id=HOUSEHOLD_CHAT_ID)
        cands = data.get("candidates") or []
        if not cands:
            return {"ok": False, "error": "empty_candidates", "data": "" if fmt == "text" else {}}
        parts = ((cands[0].get("content") or {}).get("parts") or [])
        raw_text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        if fmt == "json":
            try:
                parsed = json.loads(raw_text)
                return {"ok": True, "data": parsed, "format": "json"}
            except json.JSONDecodeError:
                return {"ok": False, "error": "invalid_json", "raw": raw_text[:500], "data": {}}
        return {"ok": True, "data": raw_text, "format": "text"}

    async def transcribe_audio(
        self,
        wav_bytes: bytes,
        language: str = "",
        chat_id: str = "",
    ) -> str:
        """Transcribe short WAV audio via Gemini flash-lite (no history, no tools)."""
        if not wav_bytes:
            return ""
        prompt = (
            "Transcribe the spoken audio verbatim as plain text. "
            "Do not answer the question, do not add quotes, labels, timestamps, or explanations. "
            "If there is no intelligible speech, return an empty string."
        )
        lang = str(language or "").strip()
        if lang:
            prompt = f"Expected language: {lang}. " + prompt
        b64_audio = base64.b64encode(wav_bytes).decode("ascii")
        body: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"inline_data": {"mime_type": "audio/wav", "data": b64_audio}},
                        {"text": prompt},
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": 256,
            },
        }
        tok = TOKEN_CATEGORY.set("voice")
        try:
            data = await self._generate(
                self.news_model,
                body,
                timeout=25,
                chat_id=chat_id or HOUSEHOLD_CHAT_ID,
            )
        finally:
            TOKEN_CATEGORY.reset(tok)
        cands = data.get("candidates") or []
        if not cands:
            return ""
        parts = (cands[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        # Filter non-speech placeholders that LLMs emit for room noise/silence (e.g. "[шум]", "(тиша)")
        if not text:
            return ""
        stripped = re.sub(r"[\[\(（][^\]\)）]{1,40}[\]\)）]", "", text).strip()
        stripped = re.sub(r"[\s.,!?;:\-–—…\"'`]+", "", stripped)
        low = stripped.lower()
        noise_words = {
            "", "шум", "тиша", "музика", "звук", "пауза", "нерозбірливо",
            "noise", "silence", "music", "inaudible", "blankaudio", "static",
            "whisper", "cough", "snore", "backgroundnoise", "none", "n/a",
        }
        if low in noise_words or len(stripped) < 2:
            return ""
        return text
