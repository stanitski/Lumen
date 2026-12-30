import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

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

from app.server import LumenServer, next_fire_ts  # noqa: E402
from app.storage import LumenStorage  # noqa: E402


class TestNextFireTs(unittest.TestCase):
    def test_once_returns_none(self):
        self.assertIsNone(next_fire_ts(1700000000, "", "Europe/Kyiv", now_ts=1700000000))
        self.assertIsNone(next_fire_ts(1700000000, "once", "Europe/Kyiv", now_ts=1700000000))

    def test_daily_and_weekly(self):
        tz = ZoneInfo("Europe/Kyiv")
        base = int(datetime(2026, 12, 30, 12, 0, tzinfo=tz).timestamp())
        nxt_d = datetime.fromtimestamp(next_fire_ts(base, "daily", "Europe/Kyiv", now_ts=base + 10), tz=tz)
        self.assertEqual((nxt_d.year, nxt_d.month, nxt_d.day, nxt_d.hour, nxt_d.minute), (2026, 12, 31, 12, 0))
        nxt_w = datetime.fromtimestamp(next_fire_ts(base, "weekly", "Europe/Kyiv", now_ts=base + 10), tz=tz)
        self.assertEqual((nxt_w.year, nxt_w.month, nxt_w.day, nxt_w.hour, nxt_w.minute), (2027, 1, 6, 12, 0))

    def test_weekdays_skips_weekend(self):
        tz = ZoneInfo("Europe/Kyiv")
        # 2027-01-01 is Friday
        fri = int(datetime(2027, 1, 1, 9, 30, tzinfo=tz).timestamp())
        nxt = datetime.fromtimestamp(next_fire_ts(fri, "weekdays", "Europe/Kyiv", now_ts=fri + 5), tz=tz)
        self.assertEqual((nxt.year, nxt.month, nxt.day, nxt.hour, nxt.minute), (2027, 1, 4, 9, 30))

    def test_intervals_and_floor(self):
        base = 1700000000
        self.assertEqual(next_fire_ts(base, "every_15m", "Europe/Kyiv", now_ts=base + 10), base + 900)
        self.assertEqual(next_fire_ts(base, "every_2h", "Europe/Kyiv", now_ts=base + 10), base + 7200)
        # Safety floor: minimum 5 minutes (300s) when unbounded
        self.assertEqual(next_fire_ts(base, "every_1m", "Europe/Kyiv", now_ts=base + 10), base + 300)
        # Allow 1-minute polling when explicitly bounded by expires_at
        self.assertEqual(next_fire_ts(base, "every_1m", "Europe/Kyiv", now_ts=base + 10, expires_at=base + 900), base + 60)
        # Stop when next occurrence exceeds expires_at
        self.assertIsNone(next_fire_ts(base + 880, "every_1m", "Europe/Kyiv", now_ts=base + 885, expires_at=base + 900))


class TestScheduledTaskStorage(unittest.TestCase):
    def test_create_update_reschedule(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = str(Path(td) / "test.db")
            st = LumenStorage(db_path)
            c = st.create_reminder(
                target_chat_id="123",
                author_chat_id="123",
                text="Перевірка ТГ",
                fire_at=1700000000,
                tz_name="Europe/Kyiv",
                repeat_rule="daily",
                action_prompt="Перевір ТГ-канали на балістику",
                speak=True,
                expires_at=1700100000,
            )
            self.assertEqual(c["repeat_rule"], "daily")
            self.assertEqual(c["action_prompt"], "Перевір ТГ-канали на балістику")
            self.assertEqual(c["speak"], 1)
            self.assertEqual(c["expires_at"], 1700100000)
            self.assertEqual(c["run_count"], 0)

            st.reschedule_reminder(c["id"], 1700086400, sent_at=1700000005)
            after = st.get_reminder(c["id"])
            self.assertEqual(after["status"], "pending")
            self.assertEqual(after["fire_at"], 1700086400)
            self.assertEqual(after["run_count"], 1)

            st.mark_reminder_sent(c["id"], sent_at=1700086405)
            done = st.get_reminder(c["id"])
            self.assertEqual(done["status"], "sent")
            self.assertEqual(done["run_count"], 2)

            c2 = st.create_reminder(
                target_chat_id="123",
                author_chat_id="123",
                text="Тимчасовий",
                fire_at=1700000000,
                tz_name="Europe/Kyiv",
            )
            upd = st.update_reminder_for_user(c2["id"], "123", repeat_rule="weekdays", action_prompt="", speak=False)
            self.assertEqual(upd["repeat_rule"], "weekdays")
            self.assertEqual(upd["action_prompt"], "")
            self.assertEqual(upd["speak"], 0)


class TestRunScheduledTask(unittest.IsolatedAsyncioTestCase):
    def _make_srv(self, reply_text: str):
        srv = LumenServer.__new__(LumenServer)
        srv._user_locks = {}
        srv.users = SimpleNamespace(get=lambda cid: SimpleNamespace(chat_id=cid))
        srv.brain = SimpleNamespace(chat=AsyncMock(return_value=SimpleNamespace(text=reply_text)))
        srv._send_direct_tg = AsyncMock()
        srv.speech = SimpleNamespace(speak=AsyncMock())
        return srv

    async def test_silent_reply_sends_nothing(self):
        srv = self._make_srv("SILENT")
        await srv._run_scheduled_task(rid=1, target_cid="123", label="ТГ", action_prompt="Перевір ТГ", speak_flag=True)
        srv._send_direct_tg.assert_not_awaited()
        srv.speech.speak.assert_not_awaited()

    async def test_non_silent_sends_tg_and_speaks(self):
        srv = self._make_srv("У каналах повідомили про загрозу.")
        await srv._run_scheduled_task(rid=2, target_cid="123", label="ТГ", action_prompt="Перевір ТГ", speak_flag=True)
        srv._send_direct_tg.assert_awaited_once()
        srv.speech.speak.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
