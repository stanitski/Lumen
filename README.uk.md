# Lumen для Home Assistant

[🇬🇧 English version](README.md)

**Lumen** — це локальний багатокористувацький ШІ-«розум» для **Home Assistant** на базі **Gemini API**. Він працює 24/7 як локальний аддон (`http://local-lumen:8010`) із прямим Telegram-ботом, голосовим агентом Assist/ESPHome (`lumen_conversation`) та єдиним легким ендпойнтом `POST /ask` для автоматизацій.

> **Навіщо Lumen?** Замість того, щоб тримати API-ключі в різних інтеграціях, Lumen об'єднує чат, голос, керування домом, аудіокнижки, навчання, фільтрацію новин, аналіз камер і **облік токенів та орієнтовної вартості в USD по кожному користувачу**.

---

## Скріншоти

| Картка доступів (`/users`) | Облік токенів і витрат (`/tokens`) | Спільні аудіокнижки (`/books`) |
| :---: | :---: | :---: |
| ![Картка доступів](docs/screenshots/users-card.jpg) | ![Облік токенів і витрат](docs/screenshots/tokens-report.jpg) | ![Спільні аудіокнижки](docs/screenshots/audiobook-player.jpg) |

---

## Основні можливості

- **Прямий Telegram-бот (мультикористувач і гнучкі права)**
  - Самореєстрація нових мешканців через схвалення адміністратором.
  - Чиста 12-кнопкова картка **`/users`** (шаблони `Мешканець` / `Гість`, точкові `/deny` і `/allow`, прив'язка `/link` до `person.*`).
  - Базові функції (профіль, особиста пам'ять, нагадування, `/study`, веб-пошук, генерація картинок) доступні всім схваленим користувачам.
  - Приватна історія переписки для кожної людини.
- **Три рівні пам'яті:** `personal`, `short_term` (~7 днів) та `household` (спільна пам'ять дому).
- **Локалізація (`i18n`: `en` + `uk`):** дефолтна мова задається в `config.json` (`"language": "en" | "uk"`), а кожен користувач може перемкнути свою командою **`/lang uk`** або **`/lang en`**.
- **Спільна сімейна бібліотека аудіокнижок (`/books`):** `.epub`, `.fb2`, `.txt`, **особиста закладка для кожного слухача**, Gemini Flash-Lite TTS (`Enzo`), компактний **MP3 `48 kbps`**, **постійний спільний кеш** (`0` токенів при повторі або прослуховуванні іншим мешканцем), дублювання MP3 у Telegram при запуску на колонку та обговорення **строго без спойлерів**.
- **Режим навчання (`/study`):** інтервальне повторення Leitner (`1→2→4→7→14→30` днів), `streak`, текст і голос, 3 темпи (`Бліц`, `10 хв`, `25 хв`).
- **Оптимізація токенів і витрат:** rolling summary, роутер `thinkingBudget`, команда **`/tokens`** із розбивкою по користувачах і орієнтовною сумою в **`$`** (сьогодні / місяць / 7 днів).
- **Комунікація дому та опитування:** повідомлення конкретному мешканцю або всім (без автора), опитування з кнопками в Telegram і автопідсумком.
- **Єдиний `POST /ask` + готові `blueprints/`:** шаблони автоматизацій для погоди, календаря, привітання при поверненні додому, фільтра RSS-новин *(правила фільтрації редагуються прямо в UI Home Assistant!)* та камер.
- **Опціональні інтеграції:** read-only читач Telegram-каналів (`Telethon`) і приклад підключення продуктового MCP (`silpo_mcp.py`).

---

## Швидкий старт

1. У Home Assistant відкрий **Налаштування → Застосунки → Магазин застосунків → ⋮ → Репозиторії** і додай:
   ```text
   https://github.com/stanitski/Lumen
   ```
2. Встанови **Lumen**.
3. У `/addon_configs/local_lumen/` скопіюй:
   - [`examples/config.example.json`](examples/config.example.json) → `config.json` (за потреби вистав `"language": "uk"`, `speaker_entity`, `todo.*` та `health_sensors` — повний опис у [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md));
   - [`examples/secrets.example.json`](examples/secrets.example.json) → `secrets.json` (`chmod 600`) і заповни ключі Gemini та Telegram-бота.
4. Запусти аддон і перевір у логах: `LUMEN started version=3.3.0 ...`.
5. **Повністю самодостатній голос (без зайвих сутностей):** Lumen із коробки закриває і інтелект, і голос одним API-ключем Gemini (`tts_provider: "gemini"`, голос за замовчуванням `Enzo`) — підключай [`examples/rest_commands.yaml`](examples/rest_commands.yaml) для **`POST /ask`** і **`POST /tts`** (озвучує будь-яку фразу на твою колонку й одразу рахує токени в `/tokens`).
   - *Якщо хочеш використовувати власний/безкоштовний TTS у Home Assistant (наприклад, `tts.piper` або інший `tts.*`), просто вкажи свій скрипт у `"announce_script"` в `config.json`.*
6. За бажанням імпортуй готові шаблони з [`blueprints/automation/lumen/`](blueprints/automation/lumen/) (див. повну схему новин у [`docs/NEWS_PIPELINE.md`](docs/NEWS_PIPELINE.md)) та голосову інтеграцію `custom_components/lumen_conversation/`.

7. **Власне слово пробудження «Hey Lumen» (опціонально):** готова модель `microWakeWord` v2 для **Home Assistant Voice PE** лежить у [`wake_words/`](wake_words/) — просто додай `https://raw.githubusercontent.com/stanitski/Lumen/main/wake_words/hey_lumen.json` у секцію `micro_wake_word:` свого ESPHome YAML і проший по Wi-Fi.

---

## Підтримати проєкт

Lumen — безкоштовний open-source проєкт під ліцензією [MIT](LICENSE).
- **Monobank Банка (Україна):** [Підтримати Lumen](https://send.monobank.ua/jar/2rKAQAho8X)
- **Buy Me a Coffee (міжнародна підтримка):** [buymeacoffee.com/stanitski](https://buymeacoffee.com/stanitski)
- **Зірка на GitHub:** допомагає іншим знайти проєкт!
