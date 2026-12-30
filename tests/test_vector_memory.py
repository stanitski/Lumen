import sys
import tempfile
import types
import unittest
from pathlib import Path

import numpy as np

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

from app.gemini import _should_index_message  # noqa: E402
from app.storage import LumenStorage  # noqa: E402


def _unit_vec(idx: int, dim: int = 8) -> bytes:
    arr = np.zeros(dim, dtype=np.float32)
    arr[idx] = 1.0
    return arr.tobytes()


class TestVectorMemory(unittest.TestCase):
    def test_should_index_message_filters_noise(self):
        self.assertFalse(_should_index_message("ок"))
        self.assertFalse(_should_index_message("Дякую!"))
        self.assertFalse(_should_index_message("короткий"))
        self.assertTrue(_should_index_message("У жовтні лікар радив перевірити вітамін D через місяць."))

    def test_search_windows_merging_and_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            st = LumenStorage(str(Path(td) / "test.db"))
            ids = []
            for i in range(10):
                mid = st.add_message("user1", "user" if i % 2 == 0 else "model", f"Повідомлення номер {i} про важливу тему.")
                ids.append(mid)
            # Another user's message with identical vector — must never leak!
            other_id = st.add_message("user2", "user", "Секретна нотатка іншого мешканця")
            st.save_message_embedding(other_id, "user2", _unit_vec(0))

            # Index messages 2 and 4 with the same target vector -> ±2 windows overlap and should merge into 1
            st.save_message_embedding(ids[2], "user1", _unit_vec(0))
            st.save_message_embedding(ids[4], "user1", _unit_vec(0))
            # Index message 7 with orthogonal vector -> should NOT match min_score=0.55
            st.save_message_embedding(ids[7], "user1", _unit_vec(3))

            windows, top_score = st.search_message_embeddings(
                "user1",
                _unit_vec(0),
                before_id=ids[9],
                top_k=12,
                min_score=0.55,
                window=2,
            )
            self.assertAlmostEqual(top_score, 1.0, places=4)
            # Merged window covers indices 0..6 (since 2±2 = [0..4] and 4±2 = [2..6])
            self.assertEqual(len(windows), 1)
            got_ids = [m["id"] for m in windows[0]]
            self.assertEqual(got_ids, ids[0:7])
            self.assertNotIn(other_id, got_ids)

            # before_id excludes hits at or after cutoff
            windows_empty, score_empty = st.search_message_embeddings(
                "user1", _unit_vec(0), before_id=ids[2], top_k=12, min_score=0.55, window=2
            )
            self.assertEqual(windows_empty, [])
            self.assertEqual(score_empty, 0.0)


if __name__ == "__main__":
    unittest.main()
