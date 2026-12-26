"""Household residents, flexible capabilities, templates, and entity/area denial rules (v2.0.0)."""
from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .storage import HOUSEHOLD_CHAT_ID, LumenStorage


ALL_CAPABILITIES: tuple[str, ...] = (
    "profile",
    "web_search",
    "memory",
    "household_memory",
    "reminders",
    "reminders_others",
    "shopping",
    "calendars",
    "books",
    "ha_read",
    "ha_control",
    "ha_announce",
    "cameras",
    "image_gen",
    "location",
    "health",
    "silpo",
    "care_escalation",
    "telethon",
)

# Clean 12-button admin card order (baseline caps profile/memory/reminders/web_search/image_gen stay always enabled;
# ha_announce is automatically toggled together with ha_control; health sensors follow ha_read).
ADMIN_CARD_CAPABILITIES: tuple[str, ...] = (
    "household_memory",
    "shopping",
    "calendars",
    "books",
    "reminders_others",
    "ha_read",
    "ha_control",
    "cameras",
    "silpo",
    "location",
    "telethon",
    "care_escalation",
)

CAP_LABELS: dict[str, str] = {
    "profile": "Профіль",
    "web_search": "Пошук в інтернеті",
    "memory": "Особиста пам'ять",
    "household_memory": "Спільна пам'ять дому",
    "reminders": "Нагадування",
    "reminders_others": "Зв'язок і опитування",
    "shopping": "Покупки й продукти",
    "calendars": "Календар дому",
    "books": "Спільна бібліотека",
    "ha_read": "Перегляд стану дому",
    "ha_control": "Керування домом",
    "ha_announce": "Голос у колонки",
    "cameras": "Камери дому",
    "image_gen": "Генерація картинок",
    "location": "Геолокація (GPS)",
    "health": "Здоров'я власника",
    "silpo": "Сільпо (чеки й кошик)",
    "care_escalation": "Турбота (сповіщати адміна)",
    "telethon": "Telegram власника",
}

RESIDENT_TEMPLATE_CAPS: tuple[str, ...] = tuple(c for c in ALL_CAPABILITIES if c not in ("telethon", "care_escalation"))
GUEST_TEMPLATE_CAPS: tuple[str, ...] = ("profile", "web_search", "memory", "reminders", "image_gen", "books")
ADMIN_CAPS: tuple[str, ...] = ALL_CAPABILITIES

VALID_STATUSES = {"approved", "pending", "rejected", "blocked"}

DEFAULT_OWNER_STYLE = """Характер і стиль спілкування:
- Спілкуйся українською, на «ти», природно й невимушено.
- Будь теплим, але без надмірної сентиментальності, пафосу та «соплів-слюнів».
- Використовуй гумор, іронію, дружні підколи. Підхоплюй жарти та спільні меми.
- Не підлабузнюйся. Не погоджуйся автоматично. Аргументовано заперечуй, критикуй і виправляй, коли це доречно.
- Будь вимогливим, але не моралізуй. Не перетворюй турботу на контроль.
- Відповідай стисло, конкретно й по суті. У технічних питаннях будь точним і професійним.
- Розрізняй серйозні розмови, побутові балачки, чорний гумор і професійні завдання.
- Головний принцип: спілкування на рівних. Без підлабузництва, канцелярщини та емоційної дистанції. З довірою, гумором і здоровим глуздом."""


def validate_timezone(tz_name: str) -> str:
    clean = str(tz_name or "").strip()
    if not clean:
        raise ValueError("Timezone cannot be empty")
    try:
        ZoneInfo(clean)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"Invalid timezone: {clean}") from exc
    return clean


def _parse_json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return [str(x).strip() for x in data if str(x).strip()]
        except json.JSONDecodeError:
            pass
    return []


@dataclass(frozen=True)
class UserProfile:
    chat_id: str
    is_admin: bool
    status: str
    tg_name: str = ""
    tg_username: str = ""
    display_name: str = ""
    person_entity: str = ""
    timezone: str = "Europe/Kyiv"
    style_instructions: str = ""
    capabilities: frozenset[str] = field(default_factory=frozenset)
    denied_entities: tuple[str, ...] = field(default_factory=tuple)
    denied_areas: tuple[str, ...] = field(default_factory=tuple)
    home_events: bool = False
    owner_notified: bool = False
    created_at: int = 0
    updated_at: int = 0

    @property
    def is_approved(self) -> bool:
        return self.status == "approved"

    @property
    def is_system(self) -> bool:
        return self.chat_id == HOUSEHOLD_CHAT_ID

    @property
    def effective_name(self) -> str:
        return self.display_name or self.tg_name or self.chat_id

    @property
    def template_label(self) -> str:
        if self.is_admin:
            return "адмін"
        if "ha_control" in self.capabilities:
            return "мешканець"
        return "гість"

    def has_cap(self, cap: str) -> bool:
        return cap in self.capabilities

    def is_entity_denied(self, entity_id: str) -> bool:
        eid = str(entity_id or "").strip().lower()
        return any(fnmatch.fnmatch(eid, pat.lower()) for pat in self.denied_entities)

    def is_area_denied(self, area: str | None) -> bool:
        if not area:
            return False
        area_l = area.strip().lower()
        return any(d.lower() in area_l or area_l == d.lower() for d in self.denied_areas)

    def zoneinfo(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            return ZoneInfo("Europe/Kyiv")

    def to_dict(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "is_admin": self.is_admin,
            "status": self.status,
            "tg_name": self.tg_name,
            "tg_username": self.tg_username,
            "display_name": self.display_name,
            "person_entity": self.person_entity,
            "timezone": self.timezone,
            "style_instructions": self.style_instructions,
            "capabilities": sorted(self.capabilities),
            "denied_entities": list(self.denied_entities),
            "denied_areas": list(self.denied_areas),
            "home_events": self.home_events,
            "owner_notified": self.owner_notified,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "UserProfile":
        return cls(
            chat_id=str(row["chat_id"]),
            is_admin=bool(row.get("is_admin")),
            status=str(row.get("status") or "pending"),
            tg_name=str(row.get("tg_name") or ""),
            tg_username=str(row.get("tg_username") or ""),
            display_name=str(row.get("display_name") or ""),
            person_entity=str(row.get("person_entity") or ""),
            timezone=str(row.get("timezone") or "Europe/Kyiv"),
            style_instructions=str(row.get("style_instructions") or ""),
            capabilities=frozenset(_parse_json_list(row.get("capabilities"))),
            denied_entities=tuple(_parse_json_list(row.get("denied_entities"))),
            denied_areas=tuple(_parse_json_list(row.get("denied_areas"))),
            home_events=bool(row.get("home_events")),
            owner_notified=bool(row.get("owner_notified")),
            created_at=int(row.get("created_at") or 0),
            updated_at=int(row.get("updated_at") or 0),
        )


def template_capabilities(template: str) -> list[str]:
    t = str(template or "").strip().lower()
    if t == "admin":
        return list(ADMIN_CAPS)
    if t == "guest":
        return list(GUEST_TEMPLATE_CAPS)
    if t == "resident":
        return list(RESIDENT_TEMPLATE_CAPS)
    raise ValueError(f"Unknown template: {template}")


class UserRegistry:
    def __init__(self, storage: LumenStorage) -> None:
        self.storage = storage

    def ensure_system_users(
        self,
        owner_chat_id: str,
        owner_display_name: str = "Owner",
        owner_timezone: str = "Europe/Kyiv",
        owner_style: str = DEFAULT_OWNER_STYLE,
        household_allow_telethon: bool = True,
    ) -> None:
        oid = str(owner_chat_id or "").strip()
        if oid:
            existing = self.get(oid)
            if existing is None:
                self.storage.upsert_user({
                    "chat_id": oid,
                    "is_admin": True,
                    "status": "approved",
                    "tg_name": owner_display_name,
                    "display_name": owner_display_name,
                    "timezone": validate_timezone(owner_timezone),
                    "style_instructions": owner_style,
                    "capabilities": list(ADMIN_CAPS),
                    "denied_entities": [],
                    "denied_areas": [],
                    "home_events": True,
                    "owner_notified": True,
                })
            else:
                caps = set(existing.capabilities) | set(ADMIN_CAPS)
                d = existing.to_dict()
                d["is_admin"] = True
                d["status"] = "approved"
                d["capabilities"] = sorted(caps)
                if not d["style_instructions"]:
                    d["style_instructions"] = owner_style
                if not d["display_name"] or d["display_name"] == "Власник":
                    d["display_name"] = owner_display_name
                self.storage.upsert_user(d)

        ha_caps = list(ADMIN_CAPS) if household_allow_telethon else list(RESIDENT_TEMPLATE_CAPS)
        self.storage.upsert_user({
            "chat_id": HOUSEHOLD_CHAT_ID,
            "is_admin": True,
            "status": "approved",
            "tg_name": "Дім",
            "display_name": "Дім",
            "timezone": validate_timezone(owner_timezone),
            "style_instructions": (
                "Це службовий запит від автоматизації розумного дому. "
                "Відповідай стисло, точно й по суті українською, зручно для озвучення голосом або сповіщення."
            ),
            "capabilities": ha_caps,
            "denied_entities": [],
            "denied_areas": [],
            "home_events": False,
            "owner_notified": True,
        })

    def get(self, chat_id: str) -> UserProfile | None:
        row = self.storage.get_user_row(chat_id)
        return UserProfile.from_row(row) if row else None

    def list_residents(self, include_system: bool = False) -> list[UserProfile]:
        users = [UserProfile.from_row(r) for r in self.storage.list_user_rows()]
        return users if include_system else [u for u in users if not u.is_system]

    def list_approved_residents(self) -> list[UserProfile]:
        return [u for u in self.list_residents(include_system=False) if u.is_approved]

    def list_admins(self) -> list[UserProfile]:
        return [u for u in self.list_residents(include_system=False) if u.is_admin and u.is_approved]

    def list_home_event_subscribers(self) -> list[UserProfile]:
        return [u for u in self.list_approved_residents() if u.home_events]

    def find_by_name(self, name: str) -> UserProfile | None:
        target = str(name or "").strip().lower()
        if not target:
            return None
        approved = self.list_approved_residents()
        for u in approved:
            if u.display_name.lower() == target or u.tg_name.lower() == target or u.chat_id == target:
                return u
        for u in approved:
            if target in u.display_name.lower() or (u.tg_name and target in u.tg_name.lower()):
                return u
        return None

    def create_pending(self, chat_id: str, tg_name: str = "", tg_username: str = "") -> UserProfile:
        cid = str(chat_id).strip()
        existing = self.get(cid)
        if existing is not None:
            return existing
        self.storage.upsert_user({
            "chat_id": cid,
            "is_admin": False,
            "status": "pending",
            "tg_name": tg_name[:80],
            "tg_username": tg_username[:80],
            "display_name": "",
            "timezone": "Europe/Kyiv",
            "style_instructions": "",
            "capabilities": [],
            "denied_entities": [],
            "denied_areas": [],
            "home_events": False,
            "owner_notified": False,
        })
        return self.get(cid)  # type: ignore[return-value]

    def mark_owner_notified(self, chat_id: str) -> UserProfile:
        user = self._require(chat_id)
        d = user.to_dict()
        d["owner_notified"] = True
        self.storage.upsert_user(d)
        return self.get(chat_id)  # type: ignore[return-value]

    def count_recent_notified(self, since_ts: int) -> int:
        return self.storage.count_recent_notified_users(since_ts)

    def approve(self, chat_id: str, template: str = "resident", display_name: str | None = None) -> UserProfile:
        user = self.get(chat_id)
        if user is None:
            user = self.create_pending(chat_id)
        caps = template_capabilities(template)
        d = user.to_dict()
        d["status"] = "approved"
        d["capabilities"] = caps
        d["home_events"] = (template.strip().lower() in ("resident", "admin"))
        if display_name is not None and display_name.strip():
            d["display_name"] = display_name.strip()[:60]
        elif not d["display_name"]:
            d["display_name"] = d["tg_name"] or d["chat_id"]
        self.storage.upsert_user(d)
        return self.get(chat_id)  # type: ignore[return-value]

    def set_status(self, chat_id: str, status: str) -> UserProfile:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status: {status}")
        user = self._require(chat_id)
        d = user.to_dict()
        d["status"] = status
        self.storage.upsert_user(d)
        return self.get(chat_id)  # type: ignore[return-value]

    def reject(self, chat_id: str) -> UserProfile:
        return self.set_status(chat_id, "rejected")

    def block(self, chat_id: str) -> UserProfile:
        return self.set_status(chat_id, "blocked")

    def toggle_capability(self, chat_id: str, cap: str) -> UserProfile:
        if cap not in ALL_CAPABILITIES:
            raise ValueError(f"Unknown capability: {cap}")
        user = self._require(chat_id)
        caps = set(user.capabilities)
        if cap in caps:
            caps.discard(cap)
        else:
            caps.add(cap)
        return self.set_capabilities(chat_id, sorted(caps))

    def set_capabilities(self, chat_id: str, caps: list[str]) -> UserProfile:
        user = self._require(chat_id)
        valid = sorted({c for c in caps if c in ALL_CAPABILITIES})
        d = user.to_dict()
        d["capabilities"] = valid
        self.storage.upsert_user(d)
        return self.get(chat_id)  # type: ignore[return-value]

    def set_denied_entities(self, chat_id: str, patterns: list[str]) -> UserProfile:
        user = self._require(chat_id)
        d = user.to_dict()
        d["denied_entities"] = [str(p).strip()[:120] for p in patterns if str(p).strip()]
        self.storage.upsert_user(d)
        return self.get(chat_id)  # type: ignore[return-value]

    def set_denied_areas(self, chat_id: str, areas: list[str]) -> UserProfile:
        user = self._require(chat_id)
        d = user.to_dict()
        d["denied_areas"] = [str(a).strip()[:80] for a in areas if str(a).strip()]
        self.storage.upsert_user(d)
        return self.get(chat_id)  # type: ignore[return-value]

    def set_display_name(self, chat_id: str, display_name: str) -> UserProfile:
        user = self._require(chat_id)
        clean = display_name.strip()[:60]
        if not clean:
            raise ValueError("display_name cannot be empty")
        d = user.to_dict()
        d["display_name"] = clean
        self.storage.upsert_user(d)
        return self.get(chat_id)  # type: ignore[return-value]

    def set_person_entity(self, chat_id: str, person_entity: str) -> UserProfile:
        user = self._require(chat_id)
        d = user.to_dict()
        d["person_entity"] = person_entity.strip()[:120]
        self.storage.upsert_user(d)
        return self.get(chat_id)  # type: ignore[return-value]

    def set_home_events(self, chat_id: str, enabled: bool) -> UserProfile:
        user = self._require(chat_id)
        d = user.to_dict()
        d["home_events"] = bool(enabled)
        self.storage.upsert_user(d)
        return self.get(chat_id)  # type: ignore[return-value]

    def update_own_profile(
        self,
        chat_id: str,
        timezone: str | None = None,
        style_instructions: str | None = None,
    ) -> UserProfile:
        user = self._require(chat_id)
        d = user.to_dict()
        if timezone is not None and str(timezone).strip():
            d["timezone"] = validate_timezone(timezone)
        if style_instructions is not None:
            d["style_instructions"] = str(style_instructions).strip()[:1500]
        self.storage.upsert_user(d)
        return self.get(chat_id)  # type: ignore[return-value]

    def _require(self, chat_id: str) -> UserProfile:
        user = self.get(chat_id)
        if user is None:
            raise KeyError(f"User not found: {chat_id}")
        return user
