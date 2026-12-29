"""Lightweight HTTP TTS server for Lumen's optional local audiobook narrator ("Диктор").

Runs on a GPU PC (e.g. RTX 3060/4070) using Oriado08/ukrainian-f5-tts-multi (F5-TTS v1).

Endpoints:
  GET  /health -> {"ok": true, "engine": "f5-tts-uk", "voice": "<default>"}
  POST /tts    -> JSON {"text": "...", "voice": "mykyta"} -> raw 24kHz mono WAV bytes

Usage:
  python tools/local_tts_server.py --model-dir <path_to_model> --host 0.0.0.0 --port 8020 --voice mykyta
"""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import soundfile as sf


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+")


def _split_for_natural_pauses(text: str, max_chars: int = 240) -> list[tuple[str, float]]:
    """Split text into sentence-sized pieces paired with trailing pause in seconds."""
    pieces: list[tuple[str, float]] = []
    paragraphs = [p.strip() for p in re.split(r"\n+", text.strip()) if p.strip()]
    for pi, para in enumerate(paragraphs):
        sents = [s.strip() for s in _SENTENCE_SPLIT_RE.split(para) if s.strip()]
        buf = ""
        for si, s in enumerate(sents):
            is_last_in_para = (si == len(sents) - 1)
            if not buf:
                buf = s
            elif len(buf) + 1 + len(s) <= max_chars:
                buf = f"{buf} {s}"
            else:
                pieces.append((buf, 0.45))
                buf = s
            if is_last_in_para and buf:
                pause = 0.70 if pi < len(paragraphs) - 1 else 0.0
                pieces.append((buf, pause))
                buf = ""
        if buf:
            pause = 0.70 if pi < len(paragraphs) - 1 else 0.0
            pieces.append((buf, pause))
    return pieces


def _synthesize_with_pauses(tts, text: str, voice: str) -> tuple[np.ndarray, int]:
    pieces = _split_for_natural_pauses(text)
    if not pieces:
        return np.zeros(0, dtype=np.float32), 24000
    parts: list[np.ndarray] = []
    out_sr = 24000
    for chunk_text, pause_sec in pieces:
        wav, sr = tts.say(chunk_text, voice=voice)
        out_sr = int(sr or out_sr)
        arr = np.asarray(wav, dtype=np.float32).squeeze()
        if arr.size > 0:
            fade = min(int(out_sr * 0.015), arr.size // 4)
            if fade > 0:
                arr = arr.copy()
                arr[:fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)
                arr[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
            parts.append(arr)
            if pause_sec > 0:
                parts.append(np.zeros(int(out_sr * pause_sec), dtype=np.float32))
    if not parts:
        return np.zeros(0, dtype=np.float32), out_sr
    return np.concatenate(parts), out_sr


def make_handler(tts, default_voice: str, lock: threading.Lock):
    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, obj: dict, status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/health"):
                self._send_json({"ok": True, "engine": "f5-tts-uk", "voice": default_voice})
                return
            self._send_json({"ok": False, "error": "not_found"}, status=404)

        def do_POST(self):  # noqa: N802
            if not self.path.startswith("/tts"):
                self._send_json({"ok": False, "error": "not_found"}, status=404)
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception as exc:
                self._send_json({"ok": False, "error": f"bad_json: {exc}"}, status=400)
                return
            text = str(payload.get("text") or "").strip()
            voice = str(payload.get("voice") or default_voice).strip() or default_voice
            if not text:
                self._send_json({"ok": False, "error": "empty_text"}, status=400)
                return
            t0 = time.monotonic()
            try:
                with lock:
                    arr, sr = _synthesize_with_pauses(tts, text, voice=voice)
                buf = io.BytesIO()
                sf.write(buf, arr, int(sr), format="WAV", subtype="PCM_16")
                out = buf.getvalue()
                dur = len(arr) / float(sr or 24000)
                print(
                    f"LOCAL_TTS voice={voice} chars={len(text)} audio={dur:.1f}s took={time.monotonic()-t0:.2f}s",
                    flush=True,
                )
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("X-Sample-Rate", str(int(sr)))
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
            except Exception as exc:
                print(f"LOCAL_TTS err={exc}", flush=True)
                self._send_json({"ok": False, "error": str(exc)}, status=500)

        def log_message(self, format, *args):  # noqa: A002
            return

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8020)
    parser.add_argument("--voice", default="mykyta")
    parser.add_argument("--device", default="cuda")
    args = parser.parse_args()

    sys.path.insert(0, args.model_dir)
    from tts import UkrainianTTS  # type: ignore

    print(f"LOCAL_TTS loading model from {args.model_dir} on {args.device}...", flush=True)
    t0 = time.monotonic()
    tts = UkrainianTTS(args.model_dir, device=args.device)
    print(f"LOCAL_TTS ready in {time.monotonic()-t0:.1f}s at http://{args.host}:{args.port} (voice={args.voice})", flush=True)

    srv = ThreadingHTTPServer((args.host, args.port), make_handler(tts, args.voice, threading.Lock()))
    srv.serve_forever()


if __name__ == "__main__":
    main()
