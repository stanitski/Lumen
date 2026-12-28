"""Async Home Assistant Supervisor API + WebSocket client for Lumen Gemini."""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp

from .users import UserProfile


HEALTH_SENSORS: dict[str, tuple[str, str]] = {}

READABLE_DOMAINS = {
    "sensor", "binary_sensor", "calendar", "weather", "climate",
    "light", "switch", "media_player", "person", "device_tracker",
    "todo", "input_boolean", "input_number", "input_datetime",
    "timer", "zone", "fan", "cover", "vacuum", "lock", "camera",
}

ALWAYS_ALLOWED_READ = {eid for eid, _ in HEALTH_SENSORS.values()}

CONTROL_ALLOWLIST: dict[str, set[str]] = {
    "light": {"turn_on", "turn_off", "toggle"},
    "switch": {"turn_on", "turn_off", "toggle"},
    "climate": {"set_temperature", "set_hvac_mode", "turn_on", "turn_off"},
    "media_player": {
        "media_play", "media_pause", "media_stop",
        "media_next_track", "media_previous_track",
        "volume_set", "volume_mute", "turn_on", "turn_off",
    },
    "scene": {"turn_on"},
    "script": {"turn_on"},
    "input_boolean": {"turn_on", "turn_off", "toggle"},
    "fan": {"turn_on", "turn_off", "set_percentage"},
    "cover": {"open_cover", "close_cover", "stop_cover", "set_cover_position"},
}

DENY_PATTERNS = [
    re.compile(r"_(auto_update|beta_firmware|pre_release|child_lock|diagnose_mode|lens_distortion|media_sync|rich_notifications|privacy_zones)"),
    re.compile(r"^switch\.tapo_camera_(flip|indicator_led|privacy|record_audio|record_to_sd_card|notifications|auto_track|automatically_upgrade_firmware)$"),
]

SAFE_ATTR_KEYS = {
    "friendly_name", "unit_of_measurement", "device_class", "state_class",
    "brightness", "color_temp_kelvin", "rgb_color",
    "current_temperature", "temperature", "hvac_action", "hvac_modes",
    "media_title", "media_artist", "volume_level", "is_volume_muted",
    "battery_level", "percentage", "current_position",
    "latitude", "longitude", "gps_accuracy",
    "endTime", "date", "start_time", "end_time",
}


LOCATION_DOMAINS = {"person", "device_tracker"}
LOCATION_ATTR_KEYS = {"latitude", "longitude", "gps_accuracy"}


def _is_denied(eid: str) -> bool:
    return any(p.search(eid) for p in DENY_PATTERNS)


def _is_user_entity_allowed(eid: str, area: str | None, user: UserProfile | None) -> bool:
    if _is_denied(eid):
        return False
    if user is None:
        return True
    if user.is_entity_denied(eid):
        return False
    if area and user.is_area_denied(area):
        return False
    dom = eid.split(".", 1)[0]
    if dom in LOCATION_DOMAINS and not user.has_cap("location"):
        return False
    return True


class HaClient:
    def __init__(
        self,
        token: str,
        session: aiohttp.ClientSession,
        announce_script: str = "",
        health_sensors: dict[str, Any] | None = None,
    ) -> None:
        self.token = token
        self.session = session
        self.announce_script = str(announce_script or "").strip()
        parsed_hs: dict[str, tuple[str, str]] = {}
        if isinstance(health_sensors, dict):
            for k, v in health_sensors.items():
                if isinstance(v, (list, tuple)) and len(v) >= 1:
                    parsed_hs[str(k)] = (str(v[0]), str(v[1]) if len(v) > 1 else "")
                elif isinstance(v, str) and v.strip():
                    parsed_hs[str(k)] = (v.strip(), "")
        self.health_sensors: dict[str, tuple[str, str]] = parsed_hs or dict(HEALTH_SENSORS)
        self.always_allowed_read: set[str] = {eid for eid, _ in self.health_sensors.values()}
        self.base_url = "http://supervisor/core/api"
        self.ws_url = "ws://supervisor/core/websocket"
        self._meta_cache: dict[str, Any] = {"at": 0.0, "exposed": set(), "entity_area": {}}

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }

    async def rest(self, method: str, path: str, body: Any = None, timeout: int = 12) -> Any:
        url = f"{self.base_url}{path}"
        async with self.session.request(
            method, url, headers=self._headers, json=body, timeout=aiohttp.ClientTimeout(total=timeout)
        ) as resp:
            raw = await resp.text()
            if resp.status < 200 or resp.status >= 300:
                raise RuntimeError(f"HA REST {method} {path} -> HTTP {resp.status}: {raw[:200]}")
            return json.loads(raw) if raw.strip() else None

    async def get_tts_url(
        self,
        message: str,
        engine_id: str = "tts.home_assistant_cloud",
        cache: bool = False,
        timeout: int = 30,
    ) -> dict[str, str]:
        """Generate TTS audio via HA Cloud and return {'url': external_url, 'path': '/api/tts_proxy/...'}."""
        data = await self.rest(
            "POST",
            "/tts_get_url",
            {"engine_id": engine_id, "message": str(message), "cache": bool(cache)},
            timeout=timeout,
        )
        if not isinstance(data, dict) or not data.get("path"):
            raise RuntimeError(f"Unexpected tts_get_url response: {data}")
        return {"url": str(data.get("url") or ""), "path": str(data.get("path") or "")}

    async def download_tts_bytes(self, tts_path: str, timeout: int = 45) -> bytes:
        """Download generated TTS MP3 bytes from HA via internal Supervisor proxy."""
        path = str(tts_path or "").strip()
        if path.startswith("/api/"):
            url = f"http://supervisor/core{path}"
        elif path.startswith("http"):
            url = path
        else:
            url = f"{self.base_url}{path}"
        async with self.session.get(
            url,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            if resp.status != 200:
                raise RuntimeError(f"TTS download HTTP {resp.status} for {path}")
            return await resp.read()

    async def play_media_url(
        self,
        entity_id: str,
        media_url: str,
        media_type: str = "audio/mpeg",
    ) -> None:
        await self.rest(
            "POST",
            "/services/media_player/play_media",
            {
                "entity_id": str(entity_id),
                "media_content_id": str(media_url),
                "media_content_type": str(media_type),
            },
            timeout=15,
        )

    async def get_entity_state(self, entity_id: str) -> str:
        data = await self.rest("GET", f"/states/{entity_id}", timeout=10)
        if isinstance(data, dict):
            return str(data.get("state") or "unknown")
        return "unknown"

    async def get_entity_attrs(self, entity_id: str) -> tuple[str, dict[str, Any]]:
        data = await self.rest("GET", f"/states/{entity_id}", timeout=10)
        if isinstance(data, dict):
            attrs = data.get("attributes")
            return str(data.get("state") or "unknown"), (attrs if isinstance(attrs, dict) else {})
        return "unknown", {}

    async def pause_media(self, entity_id: str) -> None:
        await self.rest(
            "POST",
            "/services/media_player/media_pause",
            {"entity_id": str(entity_id)},
            timeout=10,
        )

    async def resume_media(self, entity_id: str) -> None:
        await self.rest(
            "POST",
            "/services/media_player/media_play",
            {"entity_id": str(entity_id)},
            timeout=10,
        )

    async def set_mute(self, entity_id: str, is_muted: bool) -> None:
        await self.rest(
            "POST",
            "/services/media_player/volume_mute",
            {"entity_id": str(entity_id), "is_volume_muted": bool(is_muted)},
            timeout=10,
        )

    async def seek_media(self, entity_id: str, seek_position: float) -> None:
        await self.rest(
            "POST",
            "/services/media_player/media_seek",
            {"entity_id": str(entity_id), "seek_position": round(max(0.0, float(seek_position)), 1)},
            timeout=10,
        )

    async def set_media_volume(self, entity_id: str, volume_level: float) -> None:
        lvl = max(0.0, min(1.0, float(volume_level)))
        await self.rest(
            "POST",
            "/services/media_player/volume_set",
            {"entity_id": str(entity_id), "volume_level": round(lvl, 2)},
            timeout=10,
        )

    async def ws_call(self, commands: list[tuple[str, dict[str, Any]]]) -> list[Any]:
        """Open a short-lived HA WebSocket, authenticate, run commands, return results."""
        results: list[Any] = []
        async with self.session.ws_connect(self.ws_url, timeout=10) as ws:
            hello = await ws.receive_json()
            if hello.get("type") != "auth_required":
                raise RuntimeError("Unexpected HA WS hello")
            await ws.send_json({"type": "auth", "access_token": self.token})
            auth = await ws.receive_json()
            if auth.get("type") != "auth_ok":
                raise RuntimeError("HA WS auth failed")

            for idx, (cmd_type, params) in enumerate(commands, start=1):
                await ws.send_json({"id": idx, "type": cmd_type, **params})
                while True:
                    msg = await ws.receive_json()
                    if msg.get("type") == "result" and msg.get("id") == idx:
                        if not msg.get("success"):
                            err = (msg.get("error") or {}).get("message", "HA WS error")
                            raise RuntimeError(str(err))
                        results.append(msg.get("result"))
                        break
        return results

    async def get_metadata(self, force: bool = False) -> dict[str, Any]:
        if not force and time.time() - self._meta_cache["at"] < 60:
            return self._meta_cache
        res = await self.ws_call([
            ("homeassistant/expose_entity/list", {}),
            ("config/area_registry/list", {}),
            ("config/device_registry/list", {}),
            ("config/entity_registry/list", {}),
        ])
        exposed_raw = (res[0] or {}).get("exposed_entities", {})
        exposed: set[str] = set()
        for eid, flags in exposed_raw.items():
            if not isinstance(eid, str) or not isinstance(flags, dict) or _is_denied(eid):
                continue
            if flags.get("conversation") or flags.get("cloud.google_assistant"):
                exposed.add(eid)

        areas = {a["area_id"]: a["name"] for a in (res[1] or []) if "area_id" in a and "name" in a}
        dev_area = {d["id"]: d["area_id"] for d in (res[2] or []) if d.get("id") and d.get("area_id")}
        ent_area: dict[str, str] = {}
        for e in (res[3] or []):
            eid = e.get("entity_id")
            if not eid:
                continue
            aid = e.get("area_id") or dev_area.get(e.get("device_id", ""))
            if aid and aid in areas:
                ent_area[eid] = areas[aid]

        self._meta_cache = {"at": time.time(), "exposed": exposed, "entity_area": ent_area}
        return self._meta_cache

    async def get_states_map(self) -> dict[str, dict[str, Any]]:
        items = await self.rest("GET", "/states")
        return {s["entity_id"]: s for s in (items or []) if isinstance(s, dict) and "entity_id" in s}

    async def get_health_snapshot(self) -> dict[str, Any]:
        states = await self.get_states_map()
        metrics: dict[str, Any] = {}
        for key, (eid, expected_unit) in self.health_sensors.items():
            s = states.get(eid)
            if not s:
                metrics[key] = {"status": "missing", "value": None}
                continue
            raw = s.get("state")
            attrs = s.get("attributes") or {}
            unit = attrs.get("unit_of_measurement", expected_unit)
            source_at = attrs.get("endTime") or attrs.get("date")
            if raw in ("unknown", "unavailable", None):
                metrics[key] = {"status": raw or "unknown", "value": None, "unit": "kg" if expected_unit == "g" else unit}
                continue
            try:
                val = float(raw)
                if expected_unit == "g" and unit == "g":
                    val = round(val / 1000.0, 2)
                    unit = "kg"
                else:
                    val = round(val, 2)
                metrics[key] = {
                    "status": "reported",
                    "value": val,
                    "unit": unit,
                    "source_at": source_at,
                    "updated_at": s.get("last_updated"),
                }
            except (ValueError, TypeError):
                metrics[key] = {"status": "invalid", "value": None}
        return {"read_at": datetime.now(timezone.utc).isoformat(), "metrics": metrics}

    def _is_readable(self, eid: str, exposed: set[str]) -> bool:
        if _is_denied(eid):
            return False
        if eid in exposed or eid in self.always_allowed_read:
            return True
        dom = eid.split(".", 1)[0]
        return dom in READABLE_DOMAINS

    async def list_entities(
        self,
        domain: str = "",
        query: str = "",
        area: str = "",
        user: UserProfile | None = None,
    ) -> dict[str, Any]:
        meta = await self.get_metadata()
        states = await self.get_states_map()
        dom_f = domain.strip().lower()
        q_f = query.strip().lower()
        area_f = area.strip().lower()
        out = []
        for eid in sorted(states.keys()):
            if not self._is_readable(eid, meta["exposed"]):
                continue
            ent_area = meta["entity_area"].get(eid)
            if not _is_user_entity_allowed(eid, ent_area, user):
                continue
            s = states[eid]
            dom = eid.split(".", 1)[0]
            if dom_f and dom != dom_f:
                continue
            attrs = s.get("attributes") or {}
            name = str(attrs.get("friendly_name") or eid)
            if area_f and area_f not in (ent_area or "").lower():
                continue
            if q_f and q_f not in f"{eid} {name} {ent_area or ''}".lower():
                continue
            can_ctrl = user is None or user.has_cap("ha_control")
            controllable = can_ctrl and dom in CONTROL_ALLOWLIST and eid in meta["exposed"] and not _is_denied(eid)
            out.append({
                "entity_id": eid,
                "name": name,
                "domain": dom,
                "area": ent_area,
                "state": s.get("state"),
                "unit": attrs.get("unit_of_measurement"),
                "controllable": controllable,
            })
        return {"count": len(out), "entities": out[:80]}

    async def get_states(self, entity_ids: list[str], user: UserProfile | None = None) -> dict[str, Any]:
        meta = await self.get_metadata()
        states = await self.get_states_map()
        allow_loc = user is None or user.has_cap("location")
        out: dict[str, Any] = {}
        for eid in entity_ids[:25]:
            ent_area = meta["entity_area"].get(eid)
            if not self._is_readable(eid, meta["exposed"]) or not _is_user_entity_allowed(eid, ent_area, user):
                out[eid] = {"status": "denied"}
                continue
            s = states.get(eid)
            if not s:
                out[eid] = {"status": "not_found"}
                continue
            attrs = s.get("attributes") or {}
            safe = {
                k: attrs[k]
                for k in SAFE_ATTR_KEYS
                if k in attrs and (allow_loc or k not in LOCATION_ATTR_KEYS)
            }
            out[eid] = {
                "state": s.get("state"),
                "unit": attrs.get("unit_of_measurement"),
                "area": ent_area,
                "source_at": attrs.get("endTime") or attrs.get("date"),
                "last_updated": s.get("last_updated"),
                "attributes": safe,
            }
        return {"states": out}

    async def get_history(
        self,
        entity_ids: list[str],
        range_str: str = "7d",
        user: UserProfile | None = None,
    ) -> dict[str, Any]:
        meta = await self.get_metadata()
        valid = [
            e for e in entity_ids[:8]
            if self._is_readable(e, meta["exposed"])
            and _is_user_entity_allowed(e, meta["entity_area"].get(e), user)
        ]
        if not valid:
            return {"error": "No allowed entity_ids provided"}
        days_map = {"6h": 0.25, "24h": 1, "3d": 3, "7d": 7, "14d": 14, "30d": 30, "90d": 90, "365d": 365}
        days = days_map.get(range_str, 7)
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=days)
        start_iso = start.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")

        results: dict[str, Any] = {}
        if days > 2:
            period = "hour" if days <= 7 else ("day" if days <= 120 else "week")
            ws_res = await self.ws_call([(
                "recorder/statistics_during_period",
                {
                    "start_time": start_iso,
                    "end_time": end_iso,
                    "statistic_ids": valid,
                    "period": period,
                    "types": ["mean", "min", "max", "state", "sum"],
                },
            )])
            stats = ws_res[0] or {}
            for eid in valid:
                rows = stats.get(eid) or []
                pts = []
                for r in rows[-40:]:
                    t = datetime.fromtimestamp(float(r["start"]) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
                    val = r.get("mean") if r.get("mean") is not None else r.get("state")
                    if val is not None:
                        pts.append({"t": t, "v": round(float(val), 3)})
                results[eid] = {"source": "statistics", "period": period, "points": pts}
        else:
            qs = f"filter_entity_id={','.join(valid)}&end_time={end_iso}&minimal_response=1&no_attributes=1"
            hist = await self.rest("GET", f"/history/period/{start_iso}?{qs}", timeout=15)
            by_eid = {s[0]["entity_id"]: s for s in (hist or []) if s and "entity_id" in s[0]}
            for eid in valid:
                series = by_eid.get(eid, [])
                step = max(1, len(series) // 35)
                pts = [{"t": r.get("last_updated", "")[:16], "v": r.get("state")} for r in series[::step][:35]]
                results[eid] = {"source": "history", "points": pts}
        return {"range": range_str, "series": results}

    async def get_shopping_list_raw(self) -> list[dict[str, Any]]:
        res = await self.rest("POST", "/services/todo/get_items?return_response=1", {
            "entity_id": "todo.shopping_list",
            "status": ["needs_action"],
        })
        return ((res or {}).get("service_response") or {}).get("todo.shopping_list", {}).get("items", [])

    async def get_shopping_list(
        self,
        authors_map: dict[str, str] | None = None,
        name_lookup: Any = None,
    ) -> dict[str, Any]:
        raw_items = await self.get_shopping_list_raw()
        items = []
        for it in raw_items:
            summary = str(it.get("summary") or "")
            uid = str(it.get("uid") or "")
            desc = str(it.get("description") or "").strip()
            author_name = ""
            if authors_map and uid in authors_map:
                cid = authors_map[uid]
                author_name = name_lookup(cid) if name_lookup else cid
            elif desc.startswith("Додав:") or desc.startswith("Додала:") or desc.startswith("Додав(ла):"):
                author_name = desc.split(":", 1)[1].strip()
            entry: dict[str, Any] = {"item": summary}
            if author_name:
                entry["added_by"] = author_name
            items.append(entry)
        return {"count": len(items), "items": items}

    async def update_shopping_list(
        self,
        action: str,
        items: list[str],
        author_chat_id: str = "",
        author_name: str = "",
        storage: Any = None,
        name_lookup: Any = None,
    ) -> dict[str, Any]:
        if action not in ("add", "complete", "remove"):
            raise ValueError("action must be add, complete, or remove")
        before_uids: set[str] = set()
        if action == "add" and storage is not None and author_chat_id:
            try:
                before_uids = {str(it.get("uid") or "") for it in await self.get_shopping_list_raw()}
            except Exception:
                before_uids = set()

        for raw in items[:20]:
            text = str(raw).strip()[:120]
            if not text:
                continue
            if action == "add":
                await self.rest("POST", "/services/todo/add_item", {"entity_id": "todo.shopping_list", "item": text})
            elif action == "complete":
                await self.rest("POST", "/services/todo/update_item", {"entity_id": "todo.shopping_list", "item": text, "status": "completed"})
            else:
                await self.rest("POST", "/services/todo/remove_item", {"entity_id": "todo.shopping_list", "item": text})

        if storage is not None:
            try:
                after_items = await self.get_shopping_list_raw()
                after_uids = {str(it.get("uid") or "") for it in after_items}
                if action == "add" and author_chat_id:
                    for it in after_items:
                        uid = str(it.get("uid") or "")
                        if uid and uid not in before_uids:
                            storage.set_shopping_author(uid, str(it.get("summary") or ""), author_chat_id)
                elif action in ("complete", "remove"):
                    existing_authors = storage.get_shopping_authors_map()
                    for old_uid in list(existing_authors.keys()):
                        if old_uid not in after_uids:
                            storage.remove_shopping_author(old_uid)
            except Exception:
                pass

        authors_map = storage.get_shopping_authors_map() if storage is not None else None
        return await self.get_shopping_list(authors_map=authors_map, name_lookup=name_lookup)

    async def resolve_pantry_entity(self, preferred: str = "") -> str | None:
        states = await self.get_states_map()
        pref = str(preferred or "").strip()
        if pref and pref in states:
            return pref
        candidates = sorted(eid for eid in states if eid.startswith("todo.") and eid not in ("todo.shopping_list", "todo.news", "todo.raw_news"))
        keywords = ("kholodil", "kholodyl", "fridge", "pantry", "home_products", "produkt", "холодиль", "продукт", "запас", "кухн")
        for eid in candidates:
            name = str((states[eid].get("attributes") or {}).get("friendly_name") or "").lower()
            hay = f"{eid.lower()} {name}"
            if any(k in hay for k in keywords):
                return eid
        return None

    async def get_pantry_list(self, entity_id: str) -> dict[str, Any]:
        res = await self.rest("POST", "/services/todo/get_items?return_response=1", {
            "entity_id": entity_id,
            "status": ["needs_action"],
        })
        raw_items = ((res or {}).get("service_response") or {}).get(entity_id, {}).get("items", [])
        items = []
        for it in raw_items:
            entry: dict[str, Any] = {"item": str(it.get("summary") or "")}
            desc = str(it.get("description") or "").strip()
            if desc:
                entry["note"] = desc
            items.append(entry)
        return {"entity_id": entity_id, "count": len(items), "items": items}

    async def update_pantry_list(
        self,
        entity_id: str,
        action: str,
        items: list[str],
        note: str = "",
    ) -> dict[str, Any]:
        if action not in ("add", "complete", "remove"):
            raise ValueError("action must be add, complete, or remove")
        clean_note = str(note or "").strip()[:120]
        if action == "add" and not clean_note:
            clean_note = f"Куплено {datetime.now().strftime('%d.%m')}"
        for raw in items[:30]:
            text = str(raw).strip()[:120]
            if not text:
                continue
            if action == "add":
                payload: dict[str, Any] = {"entity_id": entity_id, "item": text}
                if clean_note:
                    payload["description"] = clean_note
                try:
                    await self.rest("POST", "/services/todo/add_item", payload)
                except Exception:
                    # Fallback if a todo integration rejects description
                    await self.rest("POST", "/services/todo/add_item", {"entity_id": entity_id, "item": text})
            elif action == "complete":
                await self.rest("POST", "/services/todo/update_item", {"entity_id": entity_id, "item": text, "status": "completed"})
            else:
                await self.rest("POST", "/services/todo/remove_item", {"entity_id": entity_id, "item": text})
        return await self.get_pantry_list(entity_id)

    async def control_entity(
        self,
        entity_id: str,
        action: str,
        params: dict[str, Any] | None = None,
        user: UserProfile | None = None,
    ) -> dict[str, Any]:
        meta = await self.get_metadata()
        ent_area = meta["entity_area"].get(entity_id)
        if entity_id not in meta["exposed"] or not _is_user_entity_allowed(entity_id, ent_area, user):
            raise ValueError(f"Entity not allowed for control: {entity_id}")
        dom = entity_id.split(".", 1)[0]
        if dom not in CONTROL_ALLOWLIST or action not in CONTROL_ALLOWLIST[dom]:
            raise ValueError(f"Action {action} not allowed for {dom}")
        payload: dict[str, Any] = {"entity_id": entity_id}
        if isinstance(params, dict):
            for k in ("brightness_pct", "color_temp_kelvin", "temperature", "hvac_mode", "volume_level", "is_volume_muted", "percentage", "position"):
                if k in params:
                    payload[k] = params[k]
        await self.rest("POST", f"/services/{dom}/{action}", payload)
        fresh = await self.rest("GET", f"/states/{entity_id}")
        return {"ok": True, "entity_id": entity_id, "action": f"{dom}.{action}", "state": (fresh or {}).get("state")}

    async def get_calendar_events(
        self,
        entity_id: str = "",
        hours_ahead: int = 36,
        hours_back: int = 2,
    ) -> dict[str, Any]:
        states = await self.get_states_map()
        all_cals = sorted(eid for eid in states if eid.startswith("calendar.") and not _is_denied(eid))
        eid = (entity_id or "").strip()
        if eid:
            if eid not in all_cals:
                return {"error": f"Calendar not found: {eid}", "available_calendars": all_cals}
            target_cals = [eid]
        else:
            target_cals = all_cals

        h_ahead = max(1, min(int(hours_ahead or 36), 168))
        h_back = max(0, min(int(hours_back or 2), 48))
        now_utc = datetime.now(timezone.utc)
        start_iso = (now_utc - timedelta(hours=h_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = (now_utc + timedelta(hours=h_ahead)).strftime("%Y-%m-%dT%H:%M:%SZ")

        results = []
        for cal_id in target_cals:
            friendly = (states[cal_id].get("attributes") or {}).get("friendly_name") or cal_id
            try:
                events = await self.rest("GET", f"/calendars/{cal_id}?start={start_iso}&end={end_iso}", timeout=12)
                compact = []
                for ev in (events or [])[:30]:
                    if not isinstance(ev, dict):
                        continue
                    compact.append({
                        "summary": ev.get("summary", ""),
                        "start": (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date"),
                        "end": (ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date"),
                        "description": (ev.get("description") or "")[:200],
                    })
                results.append({"entity_id": cal_id, "name": friendly, "events": compact})
            except Exception as exc:
                results.append({"entity_id": cal_id, "name": friendly, "error": str(exc)})
        return {"calendars": results}

    @staticmethod
    def _clean_for_tts(text: str) -> str:
        out = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
        out = re.sub(r"`([^`]+)`", r"\1", out)
        out = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", out)
        out = re.sub(r"\*\*([^\*]+)\*\*", r"\1", out)
        out = re.sub(r"__([^_]+)__", r"\1", out)
        out = re.sub(r"(?m)^\s*#{1,6}\s+", "", out)
        out = re.sub(r"(?m)^\s*[\*\-•]\s+", "", out)
        out = out.replace("*", "").replace("_", "")
        # Strip most pictographs / emojis so TTS reads cleanly
        out = re.sub(r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF\uFE0F]", "", out)
        out = re.sub(r"[ \t]+", " ", out)
        return out.strip()

    @staticmethod
    def _split_tts_chunks(text: str, max_len: int = 280) -> list[str]:
        parts = [p.strip() for p in re.split(r"(?<=[.!?…])\s+|\n+", text) if p.strip()]
        chunks: list[str] = []
        buf = ""
        for part in parts:
            if len(part) <= max_len:
                if not buf:
                    buf = part
                elif len(buf) + 1 + len(part) <= max_len:
                    buf = f"{buf} {part}"
                else:
                    chunks.append(buf)
                    buf = part
            else:
                if buf:
                    chunks.append(buf)
                    buf = ""
                # Split overly long sentence by words
                words = part.split()
                cur = ""
                for w in words:
                    if not cur:
                        cur = w
                    elif len(cur) + 1 + len(w) <= max_len:
                        cur = f"{cur} {w}"
                    else:
                        chunks.append(cur)
                        cur = w
                if cur:
                    chunks.append(cur)
        if buf:
            chunks.append(buf)
        return chunks

    async def announce(self, message: str, allow_while_sleeping: bool = False) -> dict[str, Any]:
        raw_msg = message.strip()[:4000]
        if not raw_msg:
            raise ValueError("Empty message")
        states = await self.get_states_map()
        sleeping = (states.get("input_boolean.sleeping", {}).get("state") == "on")
        if sleeping and not allow_while_sleeping:
            return {"ok": False, "skipped": True, "reason": "user_is_sleeping"}
        anyone_home = any(
            s.get("state") == "home"
            for eid, s in states.items()
            if eid.startswith("person.")
        )
        if not self.announce_script:
            return {
                "ok": False,
                "skipped": True,
                "reason": "announce_script_not_configured",
                "hint": "Set 'announce_script' in config.json (see examples/announce_script.yaml).",
            }
        tts_clean = self._clean_for_tts(raw_msg) or raw_msg
        chunks = self._split_tts_chunks(tts_clean, max_len=280)
        variables: dict[str, Any] = {"messages": chunks} if len(chunks) > 1 else {"message": chunks[0]}
        await self.rest("POST", "/services/script/turn_on", {
            "entity_id": self.announce_script,
            "variables": variables,
        })
        return {
            "ok": True,
            "sent_via": self.announce_script,
            "message": raw_msg,
            "chunks": len(chunks),
            "delivered_to_telegram": not anyone_home,
        }

    async def send_callback(self, webhook_id: str, payload: dict[str, Any]) -> None:
        url = f"{self.base_url}/webhook/{webhook_id}"
        async with self.session.post(
            url, headers=self._headers, json=payload, timeout=aiohttp.ClientTimeout(total=15)
        ) as resp:
            if resp.status < 200 or resp.status >= 300:
                txt = await resp.text()
                raise RuntimeError(f"HA callback webhook HTTP {resp.status}: {txt[:200]}")

    async def get_camera_snapshot(self, entity_id: str, user: UserProfile | None = None) -> tuple[bytes, str]:
        eid = str(entity_id or "").strip()
        if not eid.startswith("camera."):
            raise ValueError(f"Invalid camera entity_id: {eid}")
        if user is not None and not user.has_cap("cameras"):
            raise PermissionError("Access denied: capability 'cameras' is disabled")
        meta = await self.get_metadata()
        ent_area = meta["entity_area"].get(eid)
        if not _is_user_entity_allowed(eid, ent_area, user):
            raise PermissionError(f"Camera not allowed: {eid}")
        url = f"{self.base_url}/camera_proxy/{eid}"
        async with self.session.get(url, headers={"Authorization": f"Bearer {self.token}"}, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                txt = await resp.text()
                raise RuntimeError(f"HA camera_proxy {eid} -> HTTP {resp.status}: {txt[:160]}")
            data = await resp.read()
            ctype = resp.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
            return data, ctype

    async def fire_event(self, event_type: str, data: dict[str, Any]) -> None:
        await self.rest("POST", f"/events/{event_type}", data, timeout=10)
