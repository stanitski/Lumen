#!/usr/bin/env python3
"""Standalone one-off script to backfill message_embeddings for an existing Lumen SQLite DB.

Kept intentionally outside lumen/app/ so the production add-on stays lean.
New messages are indexed automatically by Lumen itself.

Usage:
    python tools/reindex_archive.py --db /path/to/lumen.sqlite --api-key $GEMINI_API_KEY
    python tools/reindex_archive.py --db /path/to/lumen.sqlite --api-key $GEMINI_API_KEY --dry-run
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request

import numpy as np

EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIM = 768
TRIVIAL_RE = re.compile(
    r"^(ок|окей|ok|okay|дякую|дяка|спасибі|привіт|вітаю|так|ні|добре|ага|угу|супер|круто|зрозуміло|папа|добраніч|\+|👍|👌|😊|❤️|🙏)+[\s!.?)]*$",
    re.IGNORECASE,
)


def should_index(text: str) -> bool:
    clean = str(text or "").strip()
    return len(clean) >= 15 and not bool(TRIVIAL_RE.match(clean))


def embed_one(api_key: str, text: str) -> bytes:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{EMBEDDING_MODEL}:embedContent?key={api_key}"
    body = {
        "model": f"models/{EMBEDDING_MODEL}",
        "content": {"parts": [{"text": text[:4000]}]},
        "taskType": "RETRIEVAL_DOCUMENT",
        "outputDimensionality": EMBEDDING_DIM,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    values = ((data.get("embedding") or {}).get("values")) or []
    if not values:
        raise RuntimeError("Empty embedding vector")
    return np.asarray(values, dtype=np.float32).tobytes()


def main() -> int:
    ap = argparse.ArgumentParser(description="Backfill message_embeddings in Lumen SQLite DB")
    ap.add_argument("--db", required=True, help="Path to lumen.sqlite")
    ap.add_argument("--api-key", default="", help="Gemini API key (not needed for --dry-run)")
    ap.add_argument("--delay", type=float, default=0.05, help="Delay between requests in seconds")
    ap.add_argument("--exclude-chat", action="append", default=["household-automation"], help="Chat IDs to skip")
    ap.add_argument("--dry-run", action="store_true", help="Only count messages to index")
    args = ap.parse_args()

    if not args.dry_run and not args.api_key:
        print("Error: --api-key is required unless --dry-run is set", file=sys.stderr)
        return 2

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    excl = tuple(args.exclude_chat)
    placeholders = ",".join("?" for _ in excl) or "''"
    rows = conn.execute(
        f"""
        SELECT m.id, m.chat_id, m.text
        FROM messages m
        LEFT JOIN message_embeddings e ON e.message_id = m.id
        WHERE e.message_id IS NULL
          AND m.chat_id NOT IN ({placeholders})
        ORDER BY m.id ASC
        """,
        excl,
    ).fetchall()

    todo = [r for r in rows if should_index(r["text"])]
    print(f"Found {len(rows)} unindexed messages ({len(todo)} eligible after noise filter).")
    if args.dry_run or not todo:
        return 0

    ok = 0
    err = 0
    for i, r in enumerate(todo, 1):
        try:
            vec = embed_one(args.api_key, r["text"])
            conn.execute(
                """
                INSERT OR REPLACE INTO message_embeddings(message_id, chat_id, vec, model, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (int(r["id"]), str(r["chat_id"]), vec, EMBEDDING_MODEL, int(time.time())),
            )
            if i % 25 == 0:
                conn.commit()
                print(f"Progress: {i}/{len(todo)} (ok={ok}, err={err})", flush=True)
            ok += 1
        except (urllib.error.HTTPError, urllib.error.URLError, RuntimeError) as exc:
            err += 1
            print(f"Error msg={r['id']}: {exc}", flush=True)
        if args.delay > 0:
            time.sleep(args.delay)

    conn.commit()
    conn.close()
    print(f"Done: ok={ok}, err={err}, total={len(todo)}")
    return 0 if err == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
