import asyncio
import json
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

if "telethon" not in sys.modules:
    _tl = types.ModuleType("telethon")
    _tl.__path__ = []
    _tl.TelegramClient = object
    _tl_tl = types.ModuleType("telethon.tl")
    _tl_tl.__path__ = []
    _tl_types = types.ModuleType("telethon.tl.types")
    for _cls in ("Channel", "Chat", "User"):
        setattr(_tl_types, _cls, object)
    sys.modules["telethon"] = _tl
    sys.modules["telethon.tl"] = _tl_tl
    sys.modules["telethon.tl.types"] = _tl_types

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lumen"))

from app.events import (  # noqa: E402
    build_event_prompt,
    is_silent_reply,
    normalize_event_name,
    resolve_event_priority,
    resolve_instant_phrase,
)
from app.server import LumenServer  # noqa: E402


class TestEventsHelpers(unittest.TestCase):
    def test_normalize_event_name(self):
        self.assertEqual(normalize_event_name("  Power Lost! "), "power_lost")
        self.assertEqual(normalize_event_name("weather.changed"), "weather.changed")
        self.assertEqual(normalize_event_name(""), "")

    def test_resolve_event_priority(self):
        self.assertEqual(resolve_event_priority("air_raid_alert"), "critical")
        self.assertEqual(resolve_event_priority("weather_changed"), "normal")
        self.assertEqual(resolve_event_priority("weather_changed", "low"), "low")
        self.assertEqual(resolve_event_priority("air_raid_alert", "normal"), "normal")

    def test_resolve_instant_phrase(self):
        self.assertIn("тривога", resolve_instant_phrase("air_raid_alert", lang="uk").lower())
        self.assertIn("air raid", resolve_instant_phrase("air_raid_alert", lang="en").lower())
        self.assertEqual(resolve_instant_phrase("weather_changed", lang="uk"), "")
        self.assertEqual(
            resolve_instant_phrase("weather_changed", lang="uk", explicit_text="Увага!"),
            "Увага!",
        )

    def test_is_silent_reply(self):
        self.assertTrue(is_silent_reply(""))
        self.assertTrue(is_silent_reply("SILENT"))
        self.assertTrue(is_silent_reply("  `silent.`  "))
        self.assertFalse(is_silent_reply("Сьогодні буде дощ, візьми парасолю."))

    def test_build_event_prompt_includes_reflex_note(self):
        p = build_event_prompt(
            "power_lost",
            {"battery": 85},
            priority="critical",
            reflex_spoken="Зникло зовнішнє живлення.",
            lang="uk",
        )
        self.assertIn("power_lost", p)
        self.assertIn('"battery": 85', p)
        self.assertIn("ВЖЕ озвучена", p)
        self.assertIn("SILENT", p)


class TestHandleEvent(unittest.IsolatedAsyncioTestCase):
    def _make_server(self, reply_text: str):
        srv = LumenServer.__new__(LumenServer)
        srv.language = "uk"
        srv._bg_tasks = set()
        srv._user_locks = {}
        srv.tg_bot = SimpleNamespace(send_message=AsyncMock())
        srv.speech = SimpleNamespace(speak=AsyncMock(return_value={"ok": True, "played": True}))
        srv.users = SimpleNamespace(
            get=lambda cid: SimpleNamespace(chat_id=cid),
            list_admins=lambda: [SimpleNamespace(chat_id="123")],
        )
        srv.brain = SimpleNamespace(chat=AsyncMock(return_value=SimpleNamespace(text=reply_text)))
        return srv

    async def test_handle_event_empty_returns_400(self):
        srv = self._make_server("SILENT")
        req = SimpleNamespace(json=AsyncMock(return_value={"data": {"a": 1}}))
        resp = await srv.handle_event(req)
        self.assertEqual(resp.status, 400)
        body = json.loads(resp.text)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"], "empty_event")

    async def test_handle_event_critical_reflex_plus_silent_think(self):
        srv = self._make_server("SILENT")
        req = SimpleNamespace(
            json=AsyncMock(return_value={"event": "power_lost", "data": {"soc": 90}})
        )
        resp = await srv.handle_event(req)
        self.assertEqual(resp.status, 202)
        body = json.loads(resp.text)
        self.assertTrue(body["ok"])
        self.assertTrue(body["reflex"])
        self.assertEqual(body["priority"], "critical")

        await asyncio.gather(*list(srv._bg_tasks))

        # Only the instant reflex phrase should be spoken (LLM returned SILENT)
        self.assertEqual(srv.speech.speak.await_count, 1)
        spoken_req = srv.speech.speak.await_args.args[0]
        self.assertEqual(spoken_req.priority, "critical")
        self.assertEqual(spoken_req.cache_key, "ev_power_lost")
        self.assertTrue(spoken_req.allow_while_sleeping)
        self.assertEqual(srv.brain.chat.await_count, 1)
        self.assertEqual(srv.tg_bot.send_message.await_count, 1)

    async def test_handle_event_contextual_speaks_followup(self):
        srv = self._make_server("У тебе о 12 спортзал, а надворі дощ — візьми парасолю.")
        req = SimpleNamespace(
            json=AsyncMock(
                return_value={
                    "event": "weather_changed",
                    "data": {"from": "cloudy", "to": "rainy"},
                }
            )
        )
        resp = await srv.handle_event(req)
        self.assertEqual(resp.status, 202)
        body = json.loads(resp.text)
        self.assertFalse(body["reflex"])

        await asyncio.gather(*list(srv._bg_tasks))

        self.assertEqual(srv.brain.chat.await_count, 1)
        self.assertEqual(srv.speech.speak.await_count, 1)
        spoken_req = srv.speech.speak.await_args.args[0]
        self.assertIn("парасолю", spoken_req.text)
        self.assertEqual(spoken_req.source, "weather_changed")
        self.assertFalse(spoken_req.allow_while_sleeping)


if __name__ == "__main__":
    unittest.main()
