"""SQLite storage for Lumen v2.0.0: users, messages, long/short/household facts, reminders, shopping authors, kv."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any


SCHEMA_VERSION = 13
HOUSEHOLD_SCOPE = "household"
HOUSEHOLD_CHAT_ID = "household-automation"
SHORT_TERM_PREFIX = "short:"
SHORT_TERM_TTL_SEC = 7 * 86400
SHORT_TERM_MAX_ITEMS = 30
_SHORT_TERM_KEY_PREFIXES = ("food_", "weight_", "workout_", "schedule_")
STUDY_INTERVAL_DAYS = (1, 2, 4, 7, 14, 30)


def short_term_scope(chat_id: str) -> str:
    return f"{SHORT_TERM_PREFIX}{str(chat_id).strip()}"


class LumenStorage:
    def __init__(self, db_path: str = "/data/lumen.sqlite", owner_chat_id: str = "") -> None:
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.db_path = db_path
        self.owner_chat_id = str(owner_chat_id or "").strip()
        self._init_and_migrate()

    @contextlib.contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _backup_before_migration(self) -> str | None:
        if not os.path.isfile(self.db_path) or os.path.getsize(self.db_path) == 0:
            return None
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_path = f"{self.db_path}.bak-{ts}"
        src = sqlite3.connect(self.db_path, timeout=10.0)
        dst = sqlite3.connect(backup_path, timeout=10.0)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        print(f"LUMEN_STORAGE pre_migration_backup={backup_path}", flush=True)
        return backup_path

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return [str(r[1]) for r in rows]

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        return row is not None

    def _init_and_migrate(self) -> None:
        needs_backup = False
        if os.path.isfile(self.db_path) and os.path.getsize(self.db_path) > 0:
            with self._conn() as probe:
                if self._table_exists(probe, "facts") and "scope" not in self._table_columns(probe, "facts"):
                    needs_backup = True
                if self._table_exists(probe, "schema_version"):
                    r = probe.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
                    cur_v = int(r["v"]) if r and r["v"] is not None else 0
                    if cur_v < SCHEMA_VERSION:
                        needs_backup = True
                elif self._table_exists(probe, "messages") or self._table_exists(probe, "facts"):
                    needs_backup = True

        if needs_backup:
            self._backup_before_migration()

        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_version (
                    version INTEGER PRIMARY KEY
                );

                CREATE TABLE IF NOT EXISTS users (
                    chat_id TEXT PRIMARY KEY,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    tg_name TEXT NOT NULL DEFAULT '',
                    tg_username TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    person_entity TEXT NOT NULL DEFAULT '',
                    timezone TEXT NOT NULL DEFAULT 'Europe/Kyiv',
                    style_instructions TEXT NOT NULL DEFAULT '',
                    capabilities TEXT NOT NULL DEFAULT '[]',
                    denied_entities TEXT NOT NULL DEFAULT '[]',
                    denied_areas TEXT NOT NULL DEFAULT '[]',
                    home_events INTEGER NOT NULL DEFAULT 0,
                    owner_notified INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    text TEXT NOT NULL,
                    ts INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_chat_id ON messages(chat_id, id DESC);

                CREATE TABLE IF NOT EXISTS daily_usage (
                    day TEXT PRIMARY KEY,
                    calls INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    target_chat_id TEXT NOT NULL,
                    author_chat_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    fire_at INTEGER NOT NULL,
                    timezone TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    kind TEXT NOT NULL DEFAULT 'reminder',
                    repeat_rule TEXT NOT NULL DEFAULT '',
                    action_prompt TEXT NOT NULL DEFAULT '',
                    speak INTEGER NOT NULL DEFAULT 0,
                    expires_at INTEGER,
                    run_count INTEGER NOT NULL DEFAULT 0,
                    escalation_stage INTEGER NOT NULL DEFAULT 0,
                    escalated_at INTEGER,
                    created_at INTEGER NOT NULL,
                    sent_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(status, fire_at);
                CREATE INDEX IF NOT EXISTS idx_reminders_target ON reminders(target_chat_id, status);

                CREATE TABLE IF NOT EXISTS shopping_authors (
                    item_uid TEXT PRIMARY KEY,
                    item_summary TEXT NOT NULL DEFAULT '',
                    author_chat_id TEXT NOT NULL,
                    added_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS care_alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    urgency TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    ts INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_care_alerts_chat ON care_alerts(chat_id, ts DESC);

                CREATE TABLE IF NOT EXISTS books (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    fmt TEXT NOT NULL,
                    text_path TEXT NOT NULL,
                    total_chars INTEGER NOT NULL DEFAULT 0,
                    current_offset INTEGER NOT NULL DEFAULT 0,
                    prev_offset INTEGER NOT NULL DEFAULT 0,
                    chapters_json TEXT NOT NULL DEFAULT '[]',
                    preferred_output TEXT NOT NULL DEFAULT 'speaker',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_books_chat ON books(chat_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS book_progress (
                    book_id INTEGER NOT NULL,
                    chat_id TEXT NOT NULL,
                    current_offset INTEGER NOT NULL DEFAULT 0,
                    prev_offset INTEGER NOT NULL DEFAULT 0,
                    preferred_output TEXT NOT NULL DEFAULT 'telegram',
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (book_id, chat_id)
                );
                CREATE INDEX IF NOT EXISTS idx_book_progress_chat ON book_progress(chat_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS household_polls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    author_chat_id TEXT NOT NULL,
                    question TEXT NOT NULL,
                    options_json TEXT NOT NULL DEFAULT '[]',
                    target_chat_ids_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at INTEGER NOT NULL,
                    closed_at INTEGER
                );

                CREATE TABLE IF NOT EXISTS household_poll_votes (
                    poll_id INTEGER NOT NULL,
                    chat_id TEXT NOT NULL,
                    option_idx INTEGER,
                    answer_text TEXT NOT NULL DEFAULT '',
                    voted_at INTEGER NOT NULL,
                    PRIMARY KEY (poll_id, chat_id)
                );

                CREATE TABLE IF NOT EXISTS study_courses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'language',
                    level TEXT NOT NULL DEFAULT '',
                    goal TEXT NOT NULL DEFAULT '',
                    current_topic TEXT NOT NULL DEFAULT '',
                    pace TEXT NOT NULL DEFAULT 'standard',
                    streak_days INTEGER NOT NULL DEFAULT 0,
                    last_studied_day TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_study_courses_chat ON study_courses(chat_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS study_cards (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    course_id INTEGER NOT NULL,
                    chat_id TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    box INTEGER NOT NULL DEFAULT 0,
                    next_review_ts INTEGER NOT NULL,
                    reps INTEGER NOT NULL DEFAULT 0,
                    lapses INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_study_cards_due ON study_cards(chat_id, course_id, next_review_ts);

                CREATE TABLE IF NOT EXISTS token_usage (
                    day TEXT NOT NULL,
                    chat_id TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL,
                    calls INTEGER NOT NULL DEFAULT 0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    thought_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (day, chat_id, model)
                );
                CREATE TABLE IF NOT EXISTS token_usage_by_category (
                    day TEXT NOT NULL,
                    category TEXT NOT NULL,
                    model TEXT NOT NULL,
                    calls INTEGER NOT NULL DEFAULT 0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    thought_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (day, category, model)
                );
                """
            )

            owner_scope = self.owner_chat_id or HOUSEHOLD_SCOPE
            if not self._table_exists(conn, "facts"):
                conn.execute(
                    """
                    CREATE TABLE facts (
                        scope TEXT NOT NULL,
                        key TEXT NOT NULL,
                        value TEXT NOT NULL,
                        author_chat_id TEXT NOT NULL DEFAULT '',
                        updated_at INTEGER NOT NULL,
                        PRIMARY KEY (scope, key)
                    )
                    """
                )
            elif "scope" not in self._table_columns(conn, "facts"):
                conn.execute("ALTER TABLE facts RENAME TO facts_legacy_v1")
                conn.execute(
                    """
                    CREATE TABLE facts (
                        scope TEXT NOT NULL,
                        key TEXT NOT NULL,
                        value TEXT NOT NULL,
                        author_chat_id TEXT NOT NULL DEFAULT '',
                        updated_at INTEGER NOT NULL,
                        PRIMARY KEY (scope, key)
                    )
                    """
                )
                rows = conn.execute("SELECT key, value, updated_at FROM facts_legacy_v1").fetchall()
                for r in rows:
                    conn.execute(
                        "INSERT OR REPLACE INTO facts(scope, key, value, author_chat_id, updated_at) VALUES (?, ?, ?, ?, ?)",
                        (owner_scope, r["key"], r["value"], owner_scope, int(r["updated_at"] or 0)),
                    )
                conn.execute("DROP TABLE facts_legacy_v1")
                print(f"LUMEN_STORAGE migrated_facts count={len(rows)} scope={owner_scope}", flush=True)

            cur_ha = conn.execute(
                "UPDATE messages SET chat_id = ? WHERE chat_id = 'home-assistant'",
                (HOUSEHOLD_CHAT_ID,),
            )
            if cur_ha.rowcount > 0:
                print(f"LUMEN_STORAGE migrated_ha_messages count={cur_ha.rowcount}", flush=True)

            ver_row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
            current_ver = int(ver_row["v"]) if ver_row and ver_row["v"] is not None else 0

            # v2 migration: grant cameras/image_gen capabilities to existing users & move temp logs to short_term
            if current_ver < 2:
                user_rows = conn.execute("SELECT chat_id, status, capabilities FROM users").fetchall()
                upgraded_users = 0
                for ur in user_rows:
                    if ur["status"] != "approved":
                        continue
                    try:
                        caps = set(json.loads(ur["capabilities"] or "[]"))
                    except json.JSONDecodeError:
                        caps = set()
                    before = set(caps)
                    caps.add("image_gen")
                    if "ha_read" in caps:
                        caps.add("cameras")
                    if caps != before:
                        conn.execute(
                            "UPDATE users SET capabilities = ? WHERE chat_id = ?",
                            (json.dumps(sorted(caps), ensure_ascii=False), ur["chat_id"]),
                        )
                        upgraded_users += 1
                if upgraded_users:
                    print(f"LUMEN_STORAGE v2_upgraded_user_caps count={upgraded_users}", flush=True)

                # Move daily food/weight/workout/schedule entries out of long-term personal facts into short_term
                fact_rows = conn.execute("SELECT scope, key, value, author_chat_id, updated_at FROM facts").fetchall()
                moved = 0
                for fr in fact_rows:
                    sc = str(fr["scope"])
                    k = str(fr["key"])
                    if sc == HOUSEHOLD_SCOPE or sc.startswith(SHORT_TERM_PREFIX):
                        continue
                    if k.startswith(_SHORT_TERM_KEY_PREFIXES):
                        new_scope = short_term_scope(sc)
                        conn.execute(
                            "INSERT OR REPLACE INTO facts(scope, key, value, author_chat_id, updated_at) VALUES (?, ?, ?, ?, ?)",
                            (new_scope, k, fr["value"], fr["author_chat_id"], fr["updated_at"]),
                        )
                        conn.execute("DELETE FROM facts WHERE scope = ? AND key = ?", (sc, k))
                        moved += 1
                if moved:
                    print(f"LUMEN_STORAGE v2_moved_short_term count={moved}", flush=True)

                conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (2)")
                print("LUMEN_STORAGE schema_version=2", flush=True)

            # v3 migration: add kind/repeat_rule/escalation_stage/escalated_at columns to reminders
            if current_ver < 3:
                rem_cols = self._table_columns(conn, "reminders")
                if "kind" not in rem_cols:
                    conn.execute("ALTER TABLE reminders ADD COLUMN kind TEXT NOT NULL DEFAULT 'reminder'")
                if "repeat_rule" not in rem_cols:
                    conn.execute("ALTER TABLE reminders ADD COLUMN repeat_rule TEXT NOT NULL DEFAULT ''")
                if "escalation_stage" not in rem_cols:
                    conn.execute("ALTER TABLE reminders ADD COLUMN escalation_stage INTEGER NOT NULL DEFAULT 0")
                if "escalated_at" not in rem_cols:
                    conn.execute("ALTER TABLE reminders ADD COLUMN escalated_at INTEGER")
                conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (3)")
                print("LUMEN_STORAGE schema_version=3", flush=True)

            # v4 migration: books table created above via CREATE TABLE IF NOT EXISTS
            if current_ver < 4:
                conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (4)")
                print("LUMEN_STORAGE schema_version=4", flush=True)

            # v5 migration: study_courses & study_cards tables created above
            if current_ver < 5:
                conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (5)")
                print("LUMEN_STORAGE schema_version=5", flush=True)

            # v6 migration: token_usage table created above
            if current_ver < 6:
                conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (6)")
                print("LUMEN_STORAGE schema_version=6", flush=True)

            # v7 migration: shared books library with per-user book_progress bookmarks
            if current_ver < 7:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO book_progress(book_id, chat_id, current_offset, prev_offset, preferred_output, updated_at)
                    SELECT id, chat_id, current_offset, prev_offset, preferred_output, updated_at FROM books
                    """
                )
                conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (7)")
                print("LUMEN_STORAGE schema_version=7", flush=True)

            # v8 migration: grant 'books' capability to all existing approved users + household_polls tables created above
            if current_ver < 8:
                urows = conn.execute("SELECT chat_id, capabilities FROM users WHERE status = 'approved'").fetchall()
                upgraded = 0
                for ur in urows:
                    try:
                        caps = set(json.loads(ur["capabilities"] or "[]"))
                    except json.JSONDecodeError:
                        caps = set()
                    if "books" not in caps:
                        caps.add("books")
                        conn.execute(
                            "UPDATE users SET capabilities = ? WHERE chat_id = ?",
                            (json.dumps(sorted(caps), ensure_ascii=False), ur["chat_id"]),
                        )
                        upgraded += 1
                if upgraded:
                    print(f"LUMEN_STORAGE v8_granted_books count={upgraded}", flush=True)
                conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (8)")
                print("LUMEN_STORAGE schema_version=8", flush=True)

            # v9 migration: add chat_id to token_usage (assign existing history to owner_chat_id)
            if current_ver < 9:
                cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(token_usage)").fetchall()}
                if "chat_id" not in cols:
                    default_owner = self.owner_chat_id or HOUSEHOLD_CHAT_ID
                    conn.execute(
                        """
                        CREATE TABLE token_usage_v9 (
                            day TEXT NOT NULL,
                            chat_id TEXT NOT NULL DEFAULT '',
                            model TEXT NOT NULL,
                            calls INTEGER NOT NULL DEFAULT 0,
                            prompt_tokens INTEGER NOT NULL DEFAULT 0,
                            output_tokens INTEGER NOT NULL DEFAULT 0,
                            thought_tokens INTEGER NOT NULL DEFAULT 0,
                            cached_tokens INTEGER NOT NULL DEFAULT 0,
                            PRIMARY KEY (day, chat_id, model)
                        )
                        """
                    )
                    conn.execute(
                        """
                        INSERT INTO token_usage_v9(day, chat_id, model, calls, prompt_tokens, output_tokens, thought_tokens, cached_tokens)
                        SELECT day, ?, model, calls, prompt_tokens, output_tokens, thought_tokens, cached_tokens
                        FROM token_usage
                        """,
                        (default_owner,),
                    )
                    conn.execute("DROP TABLE token_usage")
                    conn.execute("ALTER TABLE token_usage_v9 RENAME TO token_usage")
                    print(f"LUMEN_STORAGE v9_token_usage_migrated owner={default_owner}", flush=True)
                conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (9)")
                print("LUMEN_STORAGE schema_version=9", flush=True)

            # v10 migration: voice_profiles table for offline speaker identification (Voice ID)
            if current_ver < 10:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS voice_profiles (
                        chat_id TEXT PRIMARY KEY,
                        embedding_json TEXT NOT NULL,
                        samples_count INTEGER NOT NULL DEFAULT 0,
                        model_name TEXT NOT NULL DEFAULT '',
                        updated_at INTEGER NOT NULL
                    )
                    """
                )
                conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (10)")
                print("LUMEN_STORAGE schema_version=10", flush=True)

            # v11 migration: add action_prompt & speak columns to reminders (scheduled AI tasks)
            if current_ver < 11:
                rem_cols = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(reminders)").fetchall()
                }
                if "action_prompt" not in rem_cols:
                    conn.execute("ALTER TABLE reminders ADD COLUMN action_prompt TEXT NOT NULL DEFAULT ''")
                if "speak" not in rem_cols:
                    conn.execute("ALTER TABLE reminders ADD COLUMN speak INTEGER NOT NULL DEFAULT 0")
                conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (11)")
                print("LUMEN_STORAGE schema_version=11", flush=True)

            # v12 migration: add expires_at & run_count to reminders for bounded monitoring & loop visibility
            if current_ver < 12:
                rem_cols = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(reminders)").fetchall()
                }
                if "expires_at" not in rem_cols:
                    conn.execute("ALTER TABLE reminders ADD COLUMN expires_at INTEGER")
                if "run_count" not in rem_cols:
                    conn.execute("ALTER TABLE reminders ADD COLUMN run_count INTEGER NOT NULL DEFAULT 0")
                conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (12)")
                print("LUMEN_STORAGE schema_version=12", flush=True)

            # v13 migration: message_embeddings table for vector archive search (THINK mode RAG)
            if current_ver < 13:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS message_embeddings (
                        message_id INTEGER PRIMARY KEY,
                        chat_id TEXT NOT NULL,
                        vec BLOB NOT NULL,
                        model TEXT NOT NULL DEFAULT '',
                        created_at INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_msg_emb_chat ON message_embeddings(chat_id)"
                )
                conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,))
                print(f"LUMEN_STORAGE schema_version={SCHEMA_VERSION}", flush=True)

    # --- Messages (strictly per chat_id) ---

    def add_message(self, chat_id: str, role: str, text: str, ts: int | None = None) -> int | None:
        clean_chat = str(chat_id).strip()
        clean_text = text.strip()
        if not clean_chat or not clean_text:
            return None
        stamp = int(time.time()) if ts is None else int(ts)
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO messages(chat_id, role, text, ts) VALUES (?, ?, ?, ?)",
                (clean_chat, role, clean_text[:8000], stamp),
            )
            msg_id = int(cur.lastrowid) if cur.lastrowid is not None else None
            conn.execute(
                """
                DELETE FROM messages
                WHERE chat_id = ? AND id NOT IN (
                    SELECT id FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT 5000
                )
                """,
                (clean_chat, clean_chat),
            )
            conn.execute(
                """
                DELETE FROM message_embeddings
                WHERE chat_id = ? AND message_id NOT IN (
                    SELECT id FROM messages WHERE chat_id = ?
                )
                """,
                (clean_chat, clean_chat),
            )
        return msg_id

    def save_message_embedding(
        self,
        message_id: int,
        chat_id: str,
        vec_bytes: bytes,
        model: str = "gemini-embedding-001",
    ) -> None:
        if not message_id or not vec_bytes:
            return
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO message_embeddings(message_id, chat_id, vec, model, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (int(message_id), str(chat_id), bytes(vec_bytes), str(model or ""), int(time.time())),
            )

    def search_message_embeddings(
        self,
        chat_id: str,
        query_vec_bytes: bytes,
        *,
        before_id: int | None = None,
        top_k: int = 12,
        min_score: float = 0.55,
        window: int = 2,
    ) -> tuple[list[list[dict[str, Any]]], float]:
        """Search archived message embeddings for a single chat_id using cosine similarity.
        Returns (merged_windows_sorted_chronologically, top_score).
        """
        import numpy as np

        if not query_vec_bytes:
            return [], 0.0
        q = np.frombuffer(query_vec_bytes, dtype=np.float32)
        q_norm = float(np.linalg.norm(q))
        if q.size == 0 or q_norm == 0.0:
            return [], 0.0
        q_unit = q / q_norm

        params: list[Any] = [str(chat_id)]
        where = "chat_id = ?"
        if before_id is not None:
            where += " AND message_id < ?"
            params.append(int(before_id))

        with self._conn() as conn:
            emb_rows = conn.execute(
                f"SELECT message_id, vec FROM message_embeddings WHERE {where}",
                tuple(params),
            ).fetchall()
            if not emb_rows:
                return [], 0.0

            scored: list[tuple[float, int]] = []
            for r in emb_rows:
                v = np.frombuffer(r["vec"], dtype=np.float32)
                if v.size != q.size:
                    continue
                v_norm = float(np.linalg.norm(v))
                if v_norm == 0.0:
                    continue
                score = float(np.dot(q_unit, v / v_norm))
                if score >= min_score:
                    scored.append((score, int(r["message_id"])))

            if not scored:
                return [], 0.0

            scored.sort(key=lambda x: x[0], reverse=True)
            top_score = scored[0][0]
            top_hits = scored[: max(1, int(top_k))]

            # Fetch all message IDs for this chat before_id to compute ±window neighbors cleanly
            m_params: list[Any] = [str(chat_id)]
            m_where = "chat_id = ?"
            if before_id is not None:
                m_where += " AND id < ?"
                m_params.append(int(before_id))
            all_msgs = conn.execute(
                f"SELECT id, role, text, ts FROM messages WHERE {m_where} ORDER BY id ASC",
                tuple(m_params),
            ).fetchall()

        if not all_msgs:
            return [], top_score

        id_to_idx = {int(row["id"]): i for i, row in enumerate(all_msgs)}
        ranges: list[tuple[int, int]] = []
        n = len(all_msgs)
        for _score, mid in top_hits:
            idx = id_to_idx.get(mid)
            if idx is None:
                continue
            lo = max(0, idx - int(window))
            hi = min(n - 1, idx + int(window))
            ranges.append((lo, hi))

        if not ranges:
            return [], top_score

        # Merge overlapping/adjacent ranges and return in chronological order
        ranges.sort()
        merged: list[list[int]] = [[ranges[0][0], ranges[0][1]]]
        for lo, hi in ranges[1:]:
            if lo <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], hi)
            else:
                merged.append([lo, hi])

        windows: list[list[dict[str, Any]]] = []
        for lo, hi in merged:
            windows.append([dict(all_msgs[i]) for i in range(lo, hi + 1)])
        return windows, top_score

    def get_recent_messages(self, chat_id: str, limit: int = 30) -> list[dict[str, Any]]:
        clean_chat = str(chat_id).strip()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, role, text, ts FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
                (clean_chat, max(1, min(int(limit), 200))),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def get_messages_between(
        self,
        chat_id: str,
        after_id: int,
        before_id: int,
        limit: int = 60,
    ) -> list[dict[str, Any]]:
        clean_chat = str(chat_id).strip()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, role, text, ts FROM messages
                WHERE chat_id = ? AND id > ? AND id < ?
                ORDER BY id ASC LIMIT ?
                """,
                (clean_chat, int(after_id), int(before_id), max(1, min(int(limit), 200))),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_conversation_summary(self, chat_id: str) -> tuple[str, int]:
        clean_chat = str(chat_id).strip()
        txt = self.get_kv(f"conv_summary:{clean_chat}", "")
        raw_id = self.get_kv(f"conv_summary_last_id:{clean_chat}", "0")
        try:
            last_id = int(raw_id)
        except ValueError:
            last_id = 0
        return txt, last_id

    def set_conversation_summary(self, chat_id: str, summary: str, last_id: int) -> None:
        clean_chat = str(chat_id).strip()
        self.set_kv(f"conv_summary:{clean_chat}", str(summary or "").strip()[:1200])
        self.set_kv(f"conv_summary_last_id:{clean_chat}", str(int(last_id)))

    def clear_history(self, chat_id: str) -> int:
        clean_chat = str(chat_id).strip()
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM messages WHERE chat_id = ?", (clean_chat,))
            conn.execute(
                "DELETE FROM kv WHERE key IN (?, ?)",
                (f"conv_summary:{clean_chat}", f"conv_summary_last_id:{clean_chat}"),
            )
            return cur.rowcount

    # --- Scoped facts (personal scope=chat_id, shared='household', temporary='short:<chat_id>') ---

    def _prune_short_term(self, conn: sqlite3.Connection, scope: str, now_ts: int) -> None:
        cutoff = now_ts - SHORT_TERM_TTL_SEC
        conn.execute("DELETE FROM facts WHERE scope = ? AND updated_at < ?", (scope, cutoff))
        conn.execute(
            """
            DELETE FROM facts
            WHERE scope = ? AND key NOT IN (
                SELECT key FROM facts WHERE scope = ? ORDER BY updated_at DESC LIMIT ?
            )
            """,
            (scope, scope, SHORT_TERM_MAX_ITEMS),
        )

    def remember_fact(self, scope: str, key: str, value: str, author_chat_id: str = "") -> dict[str, Any]:
        clean_scope = str(scope).strip()
        clean_key = key.strip().lower()[:80]
        clean_val = value.strip()[:1000]
        if not clean_scope or not clean_key or not clean_val:
            raise ValueError("scope, key and value must be non-empty")
        now = int(time.time())
        author = str(author_chat_id or clean_scope).strip()
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO facts(scope, key, value, author_chat_id, updated_at) VALUES (?, ?, ?, ?, ?)",
                (clean_scope, clean_key, clean_val, author, now),
            )
            if clean_scope.startswith(SHORT_TERM_PREFIX):
                self._prune_short_term(conn, clean_scope, now)
        return {"ok": True, "scope": clean_scope, "key": clean_key, "value": clean_val}

    def set_fact(self, scope: str, key: str, value: str, author_chat_id: str = "") -> dict[str, Any]:
        return self.remember_fact(scope, key, value, author_chat_id=author_chat_id)

    def get_fact(self, scope: str, key: str) -> str | None:
        clean_scope = str(scope).strip()
        clean_key = key.strip().lower()[:80]
        if not clean_scope or not clean_key:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT value FROM facts WHERE scope = ? AND key = ?",
                (clean_scope, clean_key),
            ).fetchone()
        return str(row["value"]) if row else None

    def forget_fact(self, scope: str, key: str) -> dict[str, Any]:
        clean_scope = str(scope).strip()
        clean_key = key.strip().lower()[:80]
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM facts WHERE scope = ? AND key = ?", (clean_scope, clean_key))
        return {"ok": True, "scope": clean_scope, "deleted": cur.rowcount > 0, "key": clean_key}

    def list_facts(self, scope: str, limit: int = 80) -> list[dict[str, Any]]:
        clean_scope = str(scope).strip()
        now = int(time.time())
        with self._conn() as conn:
            if clean_scope.startswith(SHORT_TERM_PREFIX):
                self._prune_short_term(conn, clean_scope, now)
            rows = conn.execute(
                "SELECT key, value, author_chat_id, updated_at FROM facts WHERE scope = ? ORDER BY updated_at DESC LIMIT ?",
                (clean_scope, max(1, min(int(limit), 200))),
            ).fetchall()
        return [
            {
                "key": r["key"],
                "value": r["value"],
                "author_chat_id": r["author_chat_id"],
                "updated_at": int(r["updated_at"] or 0),
            }
            for r in rows
        ]

    # --- Shared daily API budget ("Дім") ---

    def increment_daily_calls(self, max_daily_calls: int) -> tuple[bool, int]:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._conn() as conn:
            row = conn.execute("SELECT calls FROM daily_usage WHERE day = ?", (day,)).fetchone()
            current = int(row["calls"]) if row else 0
            if max_daily_calls > 0 and current >= max_daily_calls:
                return False, current
            new_val = current + 1
            conn.execute(
                "INSERT OR REPLACE INTO daily_usage(day, calls) VALUES (?, ?)",
                (day, new_val),
            )
            return True, new_val

    def get_today_calls(self) -> int:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._conn() as conn:
            row = conn.execute("SELECT calls FROM daily_usage WHERE day = ?", (day,)).fetchone()
            return int(row["calls"]) if row else 0

    # --- Users ---

    def upsert_user(self, row: dict[str, Any]) -> None:
        now = int(time.time())
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO users(
                    chat_id, is_admin, status, tg_name, tg_username, display_name,
                    person_entity, timezone, style_instructions, capabilities,
                    denied_entities, denied_areas, home_events, owner_notified,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    is_admin=excluded.is_admin,
                    status=excluded.status,
                    tg_name=excluded.tg_name,
                    tg_username=excluded.tg_username,
                    display_name=excluded.display_name,
                    person_entity=excluded.person_entity,
                    timezone=excluded.timezone,
                    style_instructions=excluded.style_instructions,
                    capabilities=excluded.capabilities,
                    denied_entities=excluded.denied_entities,
                    denied_areas=excluded.denied_areas,
                    home_events=excluded.home_events,
                    owner_notified=excluded.owner_notified,
                    updated_at=excluded.updated_at
                """,
                (
                    str(row["chat_id"]),
                    int(bool(row.get("is_admin", False))),
                    str(row.get("status", "pending")),
                    str(row.get("tg_name") or ""),
                    str(row.get("tg_username") or ""),
                    str(row.get("display_name") or ""),
                    str(row.get("person_entity") or ""),
                    str(row.get("timezone") or "Europe/Kyiv"),
                    str(row.get("style_instructions") or ""),
                    json.dumps(list(row.get("capabilities") or []), ensure_ascii=False),
                    json.dumps(list(row.get("denied_entities") or []), ensure_ascii=False),
                    json.dumps(list(row.get("denied_areas") or []), ensure_ascii=False),
                    int(bool(row.get("home_events", False))),
                    int(bool(row.get("owner_notified", False))),
                    int(row.get("created_at") or now),
                    now,
                ),
            )

    def get_user_row(self, chat_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (str(chat_id).strip(),)).fetchone()
        return dict(row) if row else None

    def list_user_rows(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY is_admin DESC, created_at ASC").fetchall()
        return [dict(r) for r in rows]

    def count_recent_notified_users(self, since_ts: int) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM users WHERE owner_notified = 1 AND status = 'pending' AND created_at >= ?",
                (int(since_ts),),
            ).fetchone()
        return int(row["c"]) if row else 0

    # --- Simple one-time reminders ---

    def create_reminder(
        self,
        target_chat_id: str,
        author_chat_id: str,
        text: str,
        fire_at: int,
        tz_name: str,
        kind: str = "reminder",
        repeat_rule: str = "",
        action_prompt: str = "",
        speak: bool = False,
        expires_at: int | None = None,
    ) -> dict[str, Any]:
        clean_prompt = str(action_prompt or "").strip()[:2000]
        clean_text = (text.strip() or clean_prompt)[:500]
        if not clean_text:
            raise ValueError("Reminder text must be non-empty")
        clean_repeat = str(repeat_rule or "").strip().lower()[:32]
        speak_int = 1 if speak else 0
        exp_val = int(expires_at) if expires_at is not None else None
        now = int(time.time())
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO reminders(
                    target_chat_id, author_chat_id, text, fire_at, timezone,
                    status, kind, repeat_rule, action_prompt, speak, expires_at, run_count,
                    escalation_stage, created_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, 0, 0, ?)
                """,
                (
                    str(target_chat_id),
                    str(author_chat_id),
                    clean_text,
                    int(fire_at),
                    str(tz_name),
                    str(kind or "reminder"),
                    clean_repeat,
                    clean_prompt,
                    speak_int,
                    exp_val,
                    now,
                ),
            )
            rid = int(cur.lastrowid)
        return {
            "id": rid,
            "target_chat_id": str(target_chat_id),
            "author_chat_id": str(author_chat_id),
            "text": clean_text,
            "fire_at": int(fire_at),
            "timezone": str(tz_name),
            "status": "pending",
            "kind": str(kind or "reminder"),
            "repeat_rule": clean_repeat,
            "action_prompt": clean_prompt,
            "speak": speak_int,
            "expires_at": exp_val,
            "run_count": 0,
            "escalation_stage": 0,
            "created_at": now,
        }

    def get_reminder(self, reminder_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM reminders WHERE id = ?", (int(reminder_id),)).fetchone()
        return dict(row) if row else None

    def list_reminders_for_user(self, chat_id: str, include_sent: bool = False) -> list[dict[str, Any]]:
        cid = str(chat_id)
        with self._conn() as conn:
            if include_sent:
                rows = conn.execute(
                    """
                    SELECT * FROM reminders
                    WHERE (target_chat_id = ? OR author_chat_id = ?) AND status != 'cancelled'
                    ORDER BY fire_at ASC LIMIT 50
                    """,
                    (cid, cid),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM reminders
                    WHERE (target_chat_id = ? OR author_chat_id = ?) AND status = 'pending'
                    ORDER BY fire_at ASC LIMIT 50
                    """,
                    (cid, cid),
                ).fetchall()
        return [dict(r) for r in rows]

    def update_reminder_for_user(
        self,
        reminder_id: int,
        actor_chat_id: str,
        text: str | None = None,
        fire_at: int | None = None,
        tz_name: str | None = None,
        repeat_rule: str | None = None,
        action_prompt: str | None = None,
        speak: bool | None = None,
        expires_at: int | None = None,
    ) -> dict[str, Any] | None:
        row = self.get_reminder(reminder_id)
        if not row or row["status"] != "pending":
            return None
        actor = str(actor_chat_id)
        if row["target_chat_id"] != actor and row["author_chat_id"] != actor:
            return None
        new_text = (text.strip()[:500] if text is not None and text.strip() else row["text"])
        new_fire = int(fire_at) if fire_at is not None else int(row["fire_at"])
        new_tz = str(tz_name) if tz_name else str(row["timezone"])
        new_repeat = str(repeat_rule or "").strip().lower()[:32] if repeat_rule is not None else str(row.get("repeat_rule") or "")
        new_prompt = str(action_prompt or "").strip()[:2000] if action_prompt is not None else str(row.get("action_prompt") or "")
        new_speak = (1 if speak else 0) if speak is not None else int(row.get("speak") or 0)
        new_exp = int(expires_at) if expires_at is not None else row.get("expires_at")
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE reminders
                SET text = ?, fire_at = ?, timezone = ?, repeat_rule = ?, action_prompt = ?, speak = ?, expires_at = ?
                WHERE id = ?
                """,
                (new_text, new_fire, new_tz, new_repeat, new_prompt, new_speak, new_exp, int(reminder_id)),
            )
        return self.get_reminder(reminder_id)

    def cancel_reminder_for_user(self, reminder_id: int, actor_chat_id: str) -> bool:
        row = self.get_reminder(reminder_id)
        if not row or row["status"] != "pending":
            return False
        actor = str(actor_chat_id)
        if row["target_chat_id"] != actor and row["author_chat_id"] != actor:
            return False
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE reminders SET status = 'cancelled' WHERE id = ? AND status = 'pending'",
                (int(reminder_id),),
            )
        return cur.rowcount > 0

    def get_due_reminders(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        cutoff = int(time.time()) if now_ts is None else int(now_ts)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM reminders WHERE status = 'pending' AND kind = 'reminder' AND fire_at <= ? ORDER BY fire_at ASC LIMIT 50",
                (cutoff,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_pending_checkins(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM reminders WHERE status = 'pending' AND kind = 'checkin' ORDER BY fire_at ASC LIMIT 50"
            ).fetchall()
        return [dict(r) for r in rows]

    def update_checkin_stage(
        self,
        reminder_id: int,
        escalation_stage: int,
        sent_at: int | None = None,
        escalated_at: int | None = None,
        fire_at: int | None = None,
    ) -> None:
        sets = ["escalation_stage = ?"]
        vals: list[Any] = [int(escalation_stage)]
        if sent_at is not None:
            sets.append("sent_at = ?")
            vals.append(int(sent_at))
        if escalated_at is not None:
            sets.append("escalated_at = ?")
            vals.append(int(escalated_at))
        if fire_at is not None:
            sets.append("fire_at = ?")
            vals.append(int(fire_at))
        vals.append(int(reminder_id))
        with self._conn() as conn:
            conn.execute(f"UPDATE reminders SET {', '.join(sets)} WHERE id = ?", tuple(vals))

    def acknowledge_active_checkins(self, target_chat_id: str, next_fire_fn: Any) -> int:
        """Mark any awaiting daily check-in for this user as acknowledged and reschedule for tomorrow."""
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, fire_at, timezone, repeat_rule FROM reminders
                WHERE target_chat_id = ? AND status = 'pending' AND kind = 'checkin' AND escalation_stage IN (1, 2)
                """,
                (str(target_chat_id),),
            ).fetchall()
            count = 0
            for r in rows:
                if r["repeat_rule"] == "daily":
                    nxt = int(next_fire_fn(int(r["fire_at"]), str(r["timezone"])))
                    conn.execute(
                        "UPDATE reminders SET escalation_stage = 0, escalated_at = NULL, fire_at = ? WHERE id = ?",
                        (nxt, int(r["id"])),
                    )
                else:
                    conn.execute(
                        "UPDATE reminders SET status = 'sent', escalation_stage = 0 WHERE id = ?",
                        (int(r["id"]),),
                    )
                count += 1
            return count

    def mark_reminder_sent(self, reminder_id: int, sent_at: int | None = None) -> None:
        stamp = int(time.time()) if sent_at is None else int(sent_at)
        with self._conn() as conn:
            conn.execute(
                "UPDATE reminders SET status = 'sent', sent_at = ?, run_count = COALESCE(run_count, 0) + 1 WHERE id = ?",
                (stamp, int(reminder_id)),
            )

    def reschedule_reminder(self, reminder_id: int, next_fire_at: int, sent_at: int | None = None) -> None:
        stamp = int(time.time()) if sent_at is None else int(sent_at)
        with self._conn() as conn:
            conn.execute(
                "UPDATE reminders SET fire_at = ?, sent_at = ?, status = 'pending', run_count = COALESCE(run_count, 0) + 1 WHERE id = ?",
                (int(next_fire_at), stamp, int(reminder_id)),
            )

    # --- Shopping list authors ---

    def set_shopping_author(self, item_uid: str, item_summary: str, author_chat_id: str) -> None:
        uid = str(item_uid).strip()
        if not uid:
            return
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO shopping_authors(item_uid, item_summary, author_chat_id, added_at) VALUES (?, ?, ?, ?)",
                (uid, str(item_summary or "").strip()[:160], str(author_chat_id), int(time.time())),
            )

    def get_shopping_authors_map(self) -> dict[str, str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT item_uid, author_chat_id FROM shopping_authors").fetchall()
        return {str(r["item_uid"]): str(r["author_chat_id"]) for r in rows}

    def remove_shopping_author(self, item_uid: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM shopping_authors WHERE item_uid = ?", (str(item_uid),))

    # --- Key-Value metadata (e.g., Telegram update_offset) ---

    def get_kv(self, key: str, default: str = "") -> str:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (str(key),)).fetchone()
        return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES (?, ?)", (str(key), str(value)))

    def record_token_usage(
        self,
        model: str,
        prompt_tokens: int = 0,
        output_tokens: int = 0,
        thought_tokens: int = 0,
        cached_tokens: int = 0,
        chat_id: str = "",
        day: str | None = None,
        category: str = "chat",
    ) -> None:
        d = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        cid = str(chat_id or self.owner_chat_id or HOUSEHOLD_CHAT_ID).strip()[:64]
        m = str(model or "unknown").strip()[:80]
        cat = str(category or "chat").strip().lower()[:32] or "chat"
        p_tok = max(0, int(prompt_tokens))
        o_tok = max(0, int(output_tokens))
        t_tok = max(0, int(thought_tokens))
        c_tok = max(0, int(cached_tokens))
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO token_usage(day, chat_id, model, calls, prompt_tokens, output_tokens, thought_tokens, cached_tokens)
                VALUES (?, ?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(day, chat_id, model) DO UPDATE SET
                    calls = calls + 1,
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    output_tokens = output_tokens + excluded.output_tokens,
                    thought_tokens = thought_tokens + excluded.thought_tokens,
                    cached_tokens = cached_tokens + excluded.cached_tokens
                """,
                (d, cid, m, p_tok, o_tok, t_tok, c_tok),
            )
            conn.execute(
                """
                INSERT INTO token_usage_by_category(day, category, model, calls, prompt_tokens, output_tokens, thought_tokens, cached_tokens)
                VALUES (?, ?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(day, category, model) DO UPDATE SET
                    calls = calls + 1,
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    output_tokens = output_tokens + excluded.output_tokens,
                    thought_tokens = thought_tokens + excluded.thought_tokens,
                    cached_tokens = cached_tokens + excluded.cached_tokens
                """,
                (d, cat, m, p_tok, o_tok, t_tok, c_tok),
            )

    def get_token_usage_summary(self, day: str | None = None, days: int = 7) -> dict[str, Any]:
        target_day = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        month_prefix = f"{target_day[:7]}-01"
        with self._conn() as conn:
            today_rows = conn.execute(
                """
                SELECT model,
                       SUM(calls) AS calls,
                       SUM(prompt_tokens) AS prompt_tokens,
                       SUM(output_tokens) AS output_tokens,
                       SUM(thought_tokens) AS thought_tokens,
                       SUM(cached_tokens) AS cached_tokens
                FROM token_usage WHERE day = ?
                GROUP BY model
                ORDER BY prompt_tokens DESC
                """,
                (target_day,),
            ).fetchall()
            today_by_user = conn.execute(
                """
                SELECT chat_id, model, calls, prompt_tokens, output_tokens, thought_tokens, cached_tokens
                FROM token_usage WHERE day = ?
                ORDER BY chat_id ASC, prompt_tokens DESC
                """,
                (target_day,),
            ).fetchall()
            recent_rows = conn.execute(
                """
                SELECT model,
                       SUM(calls) AS calls,
                       SUM(prompt_tokens) AS prompt_tokens,
                       SUM(output_tokens) AS output_tokens,
                       SUM(thought_tokens) AS thought_tokens,
                       SUM(cached_tokens) AS cached_tokens
                FROM token_usage
                WHERE day >= date(?, ?)
                GROUP BY model
                ORDER BY prompt_tokens DESC
                """,
                (target_day, f"-{max(1, int(days)) - 1} days"),
            ).fetchall()
            month_by_user = conn.execute(
                """
                SELECT chat_id, model,
                       SUM(calls) AS calls,
                       SUM(prompt_tokens) AS prompt_tokens,
                       SUM(output_tokens) AS output_tokens,
                       SUM(thought_tokens) AS thought_tokens,
                       SUM(cached_tokens) AS cached_tokens
                FROM token_usage
                WHERE day >= ? AND day <= ?
                GROUP BY chat_id, model
                ORDER BY chat_id ASC, prompt_tokens DESC
                """,
                (month_prefix, target_day),
            ).fetchall()
            today_by_category = conn.execute(
                """
                SELECT category, model, calls, prompt_tokens, output_tokens, thought_tokens, cached_tokens
                FROM token_usage_by_category WHERE day = ?
                ORDER BY category ASC, prompt_tokens DESC
                """,
                (target_day,),
            ).fetchall()
            month_by_category = conn.execute(
                """
                SELECT category, model,
                       SUM(calls) AS calls,
                       SUM(prompt_tokens) AS prompt_tokens,
                       SUM(output_tokens) AS output_tokens,
                       SUM(thought_tokens) AS thought_tokens,
                       SUM(cached_tokens) AS cached_tokens
                FROM token_usage_by_category
                WHERE day >= ? AND day <= ?
                GROUP BY category, model
                ORDER BY category ASC, prompt_tokens DESC
                """,
                (month_prefix, target_day),
            ).fetchall()
        return {
            "day": target_day,
            "month": target_day[:7],
            "today": [dict(r) for r in today_rows],
            "today_by_user": [dict(r) for r in today_by_user],
            "last_days": [dict(r) for r in recent_rows],
            "month_by_user": [dict(r) for r in month_by_user],
            "today_by_category": [dict(r) for r in today_by_category],
            "month_by_category": [dict(r) for r in month_by_category],
            "days": int(days),
        }

    # --- Care status & alerts (privacy-preserving: metadata only, no message contents) ---

    def get_last_user_message_ts(self, chat_id: str) -> int | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT MAX(ts) AS last_ts FROM messages WHERE chat_id = ? AND role = 'user'",
                (str(chat_id).strip(),),
            ).fetchone()
        return int(row["last_ts"]) if row and row["last_ts"] is not None else None

    def record_care_alert(self, chat_id: str, urgency: str, reason: str, ts: int | None = None) -> None:
        stamp = int(time.time()) if ts is None else int(ts)
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO care_alerts(chat_id, urgency, reason, ts) VALUES (?, ?, ?, ?)",
                (str(chat_id).strip(), str(urgency or "urgent"), str(reason or "").strip()[:500], stamp),
            )

    def list_care_alerts(self, chat_id: str, since_ts: int | None = None, limit: int = 10) -> list[dict[str, Any]]:
        cutoff = 0 if since_ts is None else int(since_ts)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT urgency, reason, ts FROM care_alerts WHERE chat_id = ? AND ts >= ? ORDER BY ts DESC LIMIT ?",
                (str(chat_id).strip(), cutoff, max(1, min(int(limit), 30))),
            ).fetchall()
        return [{"urgency": r["urgency"], "reason": r["reason"], "ts": int(r["ts"])} for r in rows]

    # --- Books (v2.5.0 bedtime book reader) ---

    def add_book(
        self,
        chat_id: str,
        title: str,
        author: str,
        fmt: str,
        text_path: str,
        total_chars: int,
        chapters: list[dict[str, Any]] | None = None,
        preferred_output: str = "speaker",
    ) -> dict[str, Any]:
        now = int(time.time())
        ch_json = json.dumps(chapters or [], ensure_ascii=False)
        out_mode = preferred_output if preferred_output in ("speaker", "telegram") else "speaker"
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO books(chat_id, title, author, fmt, text_path, total_chars, current_offset, prev_offset, chapters_json, preferred_output, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?)
                """,
                (
                    str(chat_id).strip(),
                    str(title or "Книга").strip()[:200],
                    str(author or "").strip()[:200],
                    str(fmt or "txt").strip()[:16],
                    str(text_path),
                    int(total_chars),
                    ch_json,
                    out_mode,
                    now,
                    now,
                ),
            )
            bid = int(cur.lastrowid)
        return self.get_book(bid) or {}

    @staticmethod
    def _row_to_book(row: sqlite3.Row) -> dict[str, Any]:
        try:
            chapters = json.loads(row["chapters_json"] or "[]")
            if not isinstance(chapters, list):
                chapters = []
        except json.JSONDecodeError:
            chapters = []
        return {
            "id": int(row["id"]),
            "chat_id": str(row["chat_id"]),
            "title": str(row["title"]),
            "author": str(row["author"]),
            "fmt": str(row["fmt"]),
            "text_path": str(row["text_path"]),
            "total_chars": int(row["total_chars"]),
            "current_offset": int(row["current_offset"]),
            "prev_offset": int(row["prev_offset"]),
            "chapters": chapters,
            "preferred_output": str(row["preferred_output"]),
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    def _overlay_book_progress(
        self,
        conn: sqlite3.Connection,
        book: dict[str, Any],
        viewer_chat_id: str | None,
    ) -> dict[str, Any]:
        if viewer_chat_id is None:
            return book
        vcid = str(viewer_chat_id).strip()
        pr = conn.execute(
            "SELECT current_offset, prev_offset, preferred_output, updated_at FROM book_progress WHERE book_id = ? AND chat_id = ?",
            (int(book["id"]), vcid),
        ).fetchone()
        out = dict(book)
        if pr:
            out["current_offset"] = int(pr["current_offset"])
            out["prev_offset"] = int(pr["prev_offset"])
            out["preferred_output"] = str(pr["preferred_output"])
            out["progress_updated_at"] = int(pr["updated_at"])
        else:
            out["current_offset"] = 0
            out["prev_offset"] = 0
            out["preferred_output"] = "telegram"
            out["progress_updated_at"] = 0
        out["owner_chat_id"] = book["chat_id"]
        return out

    def get_book(self, book_id: int, viewer_chat_id: str | None = None) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM books WHERE id = ?", (int(book_id),)).fetchone()
            if not row:
                return None
            book = self._row_to_book(row)
            return self._overlay_book_progress(conn, book, viewer_chat_id)

    def list_books(self, chat_id: str | None = None, shared: bool = False) -> list[dict[str, Any]]:
        vcid = str(chat_id).strip() if chat_id is not None else None
        with self._conn() as conn:
            if shared or vcid is None:
                rows = conn.execute("SELECT * FROM books ORDER BY updated_at DESC, id DESC").fetchall()
                books = [self._overlay_book_progress(conn, self._row_to_book(r), vcid) for r in rows]
                if vcid is not None:
                    books.sort(key=lambda b: (int(b.get("progress_updated_at") or 0), int(b["updated_at"]), int(b["id"])), reverse=True)
                return books
            rows = conn.execute(
                "SELECT * FROM books WHERE chat_id = ? ORDER BY updated_at DESC, id DESC",
                (vcid,),
            ).fetchall()
            return [self._overlay_book_progress(conn, self._row_to_book(r), vcid) for r in rows]

    def get_active_book(self, chat_id: str, shared: bool = False) -> dict[str, Any] | None:
        rows = self.list_books(chat_id, shared=shared)
        return rows[0] if rows else None

    def update_book_progress(
        self,
        book_id: int,
        new_offset: int,
        save_prev: bool = False,
        preferred_output: str | None = None,
        viewer_chat_id: str | None = None,
    ) -> dict[str, Any] | None:
        cur = self.get_book(book_id, viewer_chat_id=viewer_chat_id)
        if not cur:
            return None
        vcid = str(viewer_chat_id).strip() if viewer_chat_id is not None else str(cur["chat_id"])
        clamped = max(0, min(int(new_offset), int(cur["total_chars"])))
        prev_off = int(cur["current_offset"]) if save_prev else int(cur["prev_offset"])
        out_mode = cur["preferred_output"]
        if preferred_output in ("speaker", "telegram"):
            out_mode = preferred_output
        now = int(time.time())
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO book_progress(book_id, chat_id, current_offset, prev_offset, preferred_output, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(book_id, chat_id) DO UPDATE SET
                    current_offset = excluded.current_offset,
                    prev_offset = excluded.prev_offset,
                    preferred_output = excluded.preferred_output,
                    updated_at = excluded.updated_at
                """,
                (int(book_id), vcid, clamped, prev_off, out_mode, now),
            )
            if vcid == str(cur.get("owner_chat_id") or cur["chat_id"]):
                conn.execute(
                    "UPDATE books SET current_offset = ?, prev_offset = ?, preferred_output = ?, updated_at = ? WHERE id = ?",
                    (clamped, prev_off, out_mode, now, int(book_id)),
                )
        return self.get_book(book_id, viewer_chat_id=vcid)

    def delete_book(self, book_id: int, chat_id: str | None = None) -> dict[str, Any] | None:
        book = self.get_book(book_id)
        if not book:
            return None
        if chat_id is not None and str(book["chat_id"]) != str(chat_id):
            return None
        with self._conn() as conn:
            conn.execute("DELETE FROM book_progress WHERE book_id = ?", (int(book_id),))
            conn.execute("DELETE FROM books WHERE id = ?", (int(book_id),))
        return book

    # --- Household polls (v3.0.0) ---

    def create_poll(
        self,
        author_chat_id: str,
        question: str,
        options: list[str],
        target_chat_ids: list[str],
    ) -> dict[str, Any]:
        clean_q = str(question or "").strip()[:300]
        if not clean_q:
            raise ValueError("Poll question cannot be empty")
        clean_opts = [str(o).strip()[:80] for o in (options or []) if str(o).strip()][:8]
        clean_targets = [str(t).strip() for t in (target_chat_ids or []) if str(t).strip()]
        now = int(time.time())
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO household_polls(author_chat_id, question, options_json, target_chat_ids_json, status, created_at)
                VALUES (?, ?, ?, ?, 'open', ?)
                """,
                (
                    str(author_chat_id).strip(),
                    clean_q,
                    json.dumps(clean_opts, ensure_ascii=False),
                    json.dumps(clean_targets, ensure_ascii=False),
                    now,
                ),
            )
            pid = int(cur.lastrowid)
        return self.get_poll(pid) or {}

    def get_poll(self, poll_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM household_polls WHERE id = ?", (int(poll_id),)).fetchone()
            if not row:
                return None
            vrows = conn.execute(
                "SELECT chat_id, option_idx, answer_text, voted_at FROM household_poll_votes WHERE poll_id = ? ORDER BY voted_at ASC",
                (int(poll_id),),
            ).fetchall()
        try:
            opts = json.loads(row["options_json"] or "[]")
        except json.JSONDecodeError:
            opts = []
        try:
            targets = json.loads(row["target_chat_ids_json"] or "[]")
        except json.JSONDecodeError:
            targets = []
        return {
            "id": int(row["id"]),
            "author_chat_id": str(row["author_chat_id"]),
            "question": str(row["question"]),
            "options": list(opts) if isinstance(opts, list) else [],
            "target_chat_ids": list(targets) if isinstance(targets, list) else [],
            "status": str(row["status"]),
            "created_at": int(row["created_at"]),
            "closed_at": int(row["closed_at"]) if row["closed_at"] is not None else None,
            "votes": [
                {
                    "chat_id": str(v["chat_id"]),
                    "option_idx": int(v["option_idx"]) if v["option_idx"] is not None else None,
                    "answer_text": str(v["answer_text"]),
                    "voted_at": int(v["voted_at"]),
                }
                for v in vrows
            ],
        }

    def record_poll_vote(
        self,
        poll_id: int,
        chat_id: str,
        option_idx: int | None = None,
        answer_text: str = "",
    ) -> dict[str, Any] | None:
        poll = self.get_poll(poll_id)
        if not poll:
            return None
        if poll["status"] != "open":
            return None
        cid = str(chat_id).strip()
        targets = set(poll["target_chat_ids"])
        if targets and cid not in targets:
            return None
        now = int(time.time())
        opt_i = int(option_idx) if option_idx is not None else None
        ans = str(answer_text or "").strip()[:300]
        if opt_i is not None and 0 <= opt_i < len(poll["options"]) and not ans:
            ans = poll["options"][opt_i]
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO household_poll_votes(poll_id, chat_id, option_idx, answer_text, voted_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(poll_id, chat_id) DO UPDATE SET
                    option_idx = excluded.option_idx,
                    answer_text = excluded.answer_text,
                    voted_at = excluded.voted_at
                """,
                (int(poll_id), cid, opt_i, ans, now),
            )
            # Auto-close when all targeted residents have voted
            voted_rows = conn.execute(
                "SELECT chat_id FROM household_poll_votes WHERE poll_id = ?",
                (int(poll_id),),
            ).fetchall()
            voted_set = {str(r["chat_id"]) for r in voted_rows}
            if targets and targets.issubset(voted_set) and poll["status"] == "open":
                conn.execute(
                    "UPDATE household_polls SET status = 'closed', closed_at = ? WHERE id = ?",
                    (now, int(poll_id)),
                )
        return self.get_poll(poll_id)

    def list_recent_polls(self, limit: int = 5) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id FROM household_polls ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 20)),),
            ).fetchall()
        out = []
        for r in rows:
            p = self.get_poll(int(r["id"]))
            if p:
                out.append(p)
        return out

    # --- Study mode (v2.6.0: courses + Leitner spaced-repetition cards) ---

    @staticmethod
    def _row_to_course(row: sqlite3.Row, due_count: int = 0, total_cards: int = 0) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "chat_id": str(row["chat_id"]),
            "title": str(row["title"]),
            "kind": str(row["kind"]),
            "level": str(row["level"]),
            "goal": str(row["goal"]),
            "current_topic": str(row["current_topic"]),
            "pace": str(row["pace"]),
            "streak_days": int(row["streak_days"]),
            "last_studied_day": str(row["last_studied_day"]),
            "due_cards": int(due_count),
            "total_cards": int(total_cards),
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    @staticmethod
    def _row_to_card(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "course_id": int(row["course_id"]),
            "chat_id": str(row["chat_id"]),
            "prompt": str(row["prompt"]),
            "answer": str(row["answer"]),
            "note": str(row["note"]),
            "box": int(row["box"]),
            "next_review_ts": int(row["next_review_ts"]),
            "reps": int(row["reps"]),
            "lapses": int(row["lapses"]),
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    def list_study_courses(self, chat_id: str, now_ts: int | None = None) -> list[dict[str, Any]]:
        now = int(time.time()) if now_ts is None else int(now_ts)
        cid = str(chat_id).strip()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM study_courses WHERE chat_id = ? ORDER BY updated_at DESC, id DESC",
                (cid,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                course_id = int(r["id"])
                counts = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN next_review_ts <= ? THEN 1 ELSE 0 END) AS due
                    FROM study_cards
                    WHERE chat_id = ? AND course_id = ?
                    """,
                    (now, cid, course_id),
                ).fetchone()
                total = int(counts["total"] or 0) if counts else 0
                due = int(counts["due"] or 0) if counts else 0
                out.append(self._row_to_course(r, due_count=due, total_cards=total))
            return out

    def get_study_course(self, course_id: int, chat_id: str | None = None) -> dict[str, Any] | None:
        with self._conn() as conn:
            if chat_id is None:
                row = conn.execute("SELECT * FROM study_courses WHERE id = ?", (int(course_id),)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM study_courses WHERE id = ? AND chat_id = ?",
                    (int(course_id), str(chat_id).strip()),
                ).fetchone()
        return self._row_to_course(row) if row else None

    def upsert_study_course(
        self,
        chat_id: str,
        title: str,
        kind: str = "language",
        level: str = "",
        goal: str = "",
        current_topic: str = "",
        pace: str = "standard",
    ) -> dict[str, Any]:
        cid = str(chat_id).strip()
        clean_title = str(title or "").strip()[:120]
        if not clean_title:
            raise ValueError("Course title cannot be empty")
        clean_kind = kind if kind in ("language", "concept") else "language"
        clean_pace = pace if pace in ("blitz", "standard", "deep") else "standard"
        now = int(time.time())
        with self._conn() as conn:
            existing_rows = conn.execute(
                "SELECT * FROM study_courses WHERE chat_id = ?",
                (cid,),
            ).fetchall()
            existing = next((r for r in existing_rows if str(r["title"]).casefold() == clean_title.casefold()), None)
            if existing:
                eid = int(existing["id"])
                conn.execute(
                    """
                    UPDATE study_courses
                    SET kind = ?, level = ?, goal = ?, current_topic = ?, pace = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        clean_kind or str(existing["kind"]),
                        str(level or existing["level"]).strip()[:80],
                        str(goal or existing["goal"]).strip()[:240],
                        str(current_topic or existing["current_topic"]).strip()[:200],
                        clean_pace or str(existing["pace"]),
                        now,
                        eid,
                    ),
                )
                row = conn.execute("SELECT * FROM study_courses WHERE id = ?", (eid,)).fetchone()
                return self._row_to_course(row) if row else {}
            cur = conn.execute(
                """
                INSERT INTO study_courses(chat_id, title, kind, level, goal, current_topic, pace, streak_days, last_studied_day, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?)
                """,
                (
                    cid,
                    clean_title,
                    clean_kind,
                    str(level or "").strip()[:80],
                    str(goal or "").strip()[:240],
                    str(current_topic or "").strip()[:200],
                    clean_pace,
                    now,
                    now,
                ),
            )
            new_id = int(cur.lastrowid)
        return self.get_study_course(new_id, cid) or {}

    def delete_study_course(self, course_id: int, chat_id: str) -> dict[str, Any] | None:
        course = self.get_study_course(course_id, chat_id)
        if not course:
            return None
        with self._conn() as conn:
            conn.execute("DELETE FROM study_cards WHERE course_id = ? AND chat_id = ?", (int(course_id), str(chat_id).strip()))
            conn.execute("DELETE FROM study_courses WHERE id = ? AND chat_id = ?", (int(course_id), str(chat_id).strip()))
        return course

    def add_study_card(
        self,
        chat_id: str,
        course_id: int,
        prompt: str,
        answer: str,
        note: str = "",
        due_now: bool = True,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        cid = str(chat_id).strip()
        course = self.get_study_course(course_id, cid)
        if not course:
            raise ValueError(f"Study course #{course_id} not found")
        clean_prompt = str(prompt or "").strip()[:400]
        clean_answer = str(answer or "").strip()[:600]
        if not clean_prompt or not clean_answer:
            raise ValueError("Both prompt and answer are required")
        now = int(time.time()) if now_ts is None else int(now_ts)
        next_ts = now if due_now else now + 86400
        with self._conn() as conn:
            existing_rows = conn.execute(
                "SELECT * FROM study_cards WHERE chat_id = ? AND course_id = ?",
                (cid, int(course_id)),
            ).fetchall()
            existing = next((r for r in existing_rows if str(r["prompt"]).casefold() == clean_prompt.casefold()), None)
            if existing:
                card_id = int(existing["id"])
                conn.execute(
                    "UPDATE study_cards SET answer = ?, note = ?, next_review_ts = ?, updated_at = ? WHERE id = ?",
                    (clean_answer, str(note or existing["note"]).strip()[:400], next_ts, now, card_id),
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO study_cards(course_id, chat_id, prompt, answer, note, box, next_review_ts, reps, lapses, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 0, ?, 0, 0, ?, ?)
                    """,
                    (int(course_id), cid, clean_prompt, clean_answer, str(note or "").strip()[:400], next_ts, now, now),
                )
                card_id = int(cur.lastrowid)
            conn.execute("UPDATE study_courses SET updated_at = ? WHERE id = ?", (now, int(course_id)))
            row = conn.execute("SELECT * FROM study_cards WHERE id = ?", (card_id,)).fetchone()
        return self._row_to_card(row) if row else {}

    def get_due_study_cards(
        self,
        chat_id: str,
        course_id: int | None = None,
        limit: int = 5,
        now_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        now = int(time.time()) if now_ts is None else int(now_ts)
        lim = max(1, min(int(limit), 20))
        cid = str(chat_id).strip()
        with self._conn() as conn:
            if course_id is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM study_cards
                    WHERE chat_id = ? AND course_id = ? AND next_review_ts <= ?
                    ORDER BY next_review_ts ASC, box ASC, id ASC
                    LIMIT ?
                    """,
                    (cid, int(course_id), now, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM study_cards
                    WHERE chat_id = ? AND next_review_ts <= ?
                    ORDER BY next_review_ts ASC, box ASC, id ASC
                    LIMIT ?
                    """,
                    (cid, now, lim),
                ).fetchall()
        return [self._row_to_card(r) for r in rows]

    def review_study_card(
        self,
        chat_id: str,
        card_id: int,
        rating: str,
        local_day: str = "",
        yesterday_day: str = "",
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        cid = str(chat_id).strip()
        r_clean = str(rating or "good").strip().lower()
        if r_clean not in ("again", "hard", "good", "easy"):
            raise ValueError("rating must be one of: again, hard, good, easy")
        now = int(time.time()) if now_ts is None else int(now_ts)
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM study_cards WHERE id = ? AND chat_id = ?",
                (int(card_id), cid),
            ).fetchone()
            if not row:
                raise ValueError(f"Study card #{card_id} not found")
            box = int(row["box"])
            reps = int(row["reps"]) + 1
            lapses = int(row["lapses"])
            if r_clean == "again":
                new_box = 0
                lapses += 1
            elif r_clean == "hard":
                new_box = max(0, box)
            elif r_clean == "good":
                new_box = min(len(STUDY_INTERVAL_DAYS) - 1, box + 1)
            else:  # easy
                new_box = min(len(STUDY_INTERVAL_DAYS) - 1, box + 2)
            interval_days = STUDY_INTERVAL_DAYS[new_box]
            next_ts = now + interval_days * 86400
            conn.execute(
                """
                UPDATE study_cards
                SET box = ?, next_review_ts = ?, reps = ?, lapses = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_box, next_ts, reps, lapses, now, int(card_id)),
            )

            course_id = int(row["course_id"])
            if local_day:
                crow = conn.execute("SELECT streak_days, last_studied_day FROM study_courses WHERE id = ?", (course_id,)).fetchone()
                if crow:
                    last_day = str(crow["last_studied_day"] or "")
                    streak = int(crow["streak_days"] or 0)
                    if last_day == local_day:
                        new_streak = streak
                    elif yesterday_day and last_day == yesterday_day:
                        new_streak = streak + 1
                    else:
                        new_streak = 1
                    conn.execute(
                        "UPDATE study_courses SET streak_days = ?, last_studied_day = ?, updated_at = ? WHERE id = ?",
                        (new_streak, local_day, now, course_id),
                    )
            else:
                conn.execute("UPDATE study_courses SET updated_at = ? WHERE id = ?", (now, course_id))
            updated = conn.execute("SELECT * FROM study_cards WHERE id = ?", (int(card_id),)).fetchone()
        res = self._row_to_card(updated) if updated else {}
        res["interval_days"] = interval_days
        return res

    # --- Voice ID profiles (compact L2-normalized embeddings, no raw audio) ---

    def upsert_voice_profile(
        self,
        chat_id: str,
        embedding: list[float],
        samples_count: int = 1,
        model_name: str = "",
    ) -> dict[str, Any]:
        cid = str(chat_id).strip()
        if not cid or not embedding:
            raise ValueError("chat_id and embedding required")
        now = int(time.time())
        emb_json = json.dumps([round(float(x), 6) for x in embedding])
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO voice_profiles(chat_id, embedding_json, samples_count, model_name, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    embedding_json = excluded.embedding_json,
                    samples_count = excluded.samples_count,
                    model_name = excluded.model_name,
                    updated_at = excluded.updated_at
                """,
                (cid, emb_json, int(samples_count), str(model_name or ""), now),
            )
        return {
            "chat_id": cid,
            "samples_count": int(samples_count),
            "model_name": str(model_name or ""),
            "updated_at": now,
        }

    def get_voice_profile(self, chat_id: str) -> dict[str, Any] | None:
        cid = str(chat_id).strip()
        if not cid:
            return None
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM voice_profiles WHERE chat_id = ?", (cid,)).fetchone()
        if not row:
            return None
        try:
            emb = json.loads(str(row["embedding_json"]))
        except Exception:
            emb = []
        return {
            "chat_id": str(row["chat_id"]),
            "embedding": emb if isinstance(emb, list) else [],
            "samples_count": int(row["samples_count"] or 0),
            "model_name": str(row["model_name"] or ""),
            "updated_at": int(row["updated_at"] or 0),
        }

    def list_voice_profiles(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM voice_profiles ORDER BY updated_at DESC").fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                emb = json.loads(str(row["embedding_json"]))
            except Exception:
                emb = []
            out.append({
                "chat_id": str(row["chat_id"]),
                "embedding": emb if isinstance(emb, list) else [],
                "samples_count": int(row["samples_count"] or 0),
                "model_name": str(row["model_name"] or ""),
                "updated_at": int(row["updated_at"] or 0),
            })
        return out

    def delete_voice_profile(self, chat_id: str) -> bool:
        cid = str(chat_id).strip()
        if not cid:
            return False
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM voice_profiles WHERE chat_id = ?", (cid,))
            return cur.rowcount > 0
