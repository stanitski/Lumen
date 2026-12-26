"""Lightweight offline Speaker Identification (Voice ID) using sherpa-onnx.

Stores only compact float32 voice embeddings in SQLite (no raw recordings kept).
Lazily downloads the ~28 MB CAM++ ONNX model to /data/voice_models when enabled.
"""
from __future__ import annotations

import asyncio
import math
import os
import struct
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp

DEFAULT_MODEL_NAME = "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
DEFAULT_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-recongition-models/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
)
DEFAULT_MODEL_DIR = "/data/voice_models"
SAMPLE_RATE = 16000
MIN_AUDIO_SEC = 0.6
MAX_AUDIO_SEC = 3.5


@dataclass
class VoiceMatch:
    chat_id: str = ""
    score: float = 0.0
    matched: bool = False
    duration_sec: float = 0.0
    scores: dict[str, float] = field(default_factory=dict)
    error: str = ""


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return float(dot / (math.sqrt(na) * math.sqrt(nb)))


def normalize_embedding(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 0.0:
        return vec
    return [float(x / norm) for x in vec]


def average_embeddings(vectors: list[list[float]]) -> list[float]:
    valid = [v for v in vectors if v]
    if not valid:
        return []
    dim = len(valid[0])
    filtered = [v for v in valid if len(v) == dim]
    if not filtered:
        return []
    acc = [0.0] * dim
    for v in filtered:
        nv = normalize_embedding(v)
        for i, x in enumerate(nv):
            acc[i] += x
    return normalize_embedding([x / len(filtered) for x in acc])


def decode_audio_to_f32_pcm(audio_bytes: bytes, input_ext: str = "") -> tuple[list[float], float]:
    """Decode any audio container (WAV/OGG/OPUS/MP3) to 16kHz mono float32 samples via ffmpeg."""
    if not audio_bytes:
        return [], 0.0
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-i",
        "pipe:0",
        "-t",
        str(MAX_AUDIO_SEC),
        "-f",
        "f32le",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "pipe:1",
    ]
    res = subprocess.run(cmd, input=audio_bytes, capture_output=True, timeout=15)
    if res.returncode != 0 or not res.stdout:
        raise RuntimeError(f"ffmpeg decode failed: {res.stderr.decode('utf-8', 'ignore')[:200]}")
    n_samples = len(res.stdout) // 4
    if n_samples <= 0:
        return [], 0.0
    samples = list(struct.unpack(f"<{n_samples}f", res.stdout[: n_samples * 4]))
    return samples, n_samples / float(SAMPLE_RATE)


class VoiceIdEngine:
    """Lazy-loading sherpa-onnx speaker embedding extractor."""

    def __init__(
        self,
        model_dir: str = DEFAULT_MODEL_DIR,
        model_url: str = DEFAULT_MODEL_URL,
        model_name: str = DEFAULT_MODEL_NAME,
        num_threads: int = 4,
    ) -> None:
        self.model_dir = Path(model_dir)
        self.model_url = model_url
        self.model_path = self.model_dir / model_name
        self.num_threads = max(1, int(num_threads))
        self._extractor: Any = None
        self._lock = asyncio.Lock()

    async def ensure_ready(self) -> bool:
        if self._extractor is not None:
            return True
        async with self._lock:
            if self._extractor is not None:
                return True
            if not self.model_path.exists():
                self.model_dir.mkdir(parents=True, exist_ok=True)
                tmp_path = self.model_path.with_suffix(".part")
                print(f"LUMEN_VOICE_ID downloading model url={self.model_url}", flush=True)
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        self.model_url, timeout=aiohttp.ClientTimeout(total=180)
                    ) as resp:
                        if resp.status != 200:
                            raise RuntimeError(f"model download HTTP {resp.status}")
                        data = await resp.read()
                tmp_path.write_bytes(data)
                os.replace(tmp_path, self.model_path)
                print(f"LUMEN_VOICE_ID model_ready bytes={len(data)} path={self.model_path}", flush=True)

            def _init() -> Any:
                import sherpa_onnx  # type: ignore

                cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=str(self.model_path),
                    num_threads=self.num_threads,
                    debug=False,
                    provider="cpu",
                )
                return sherpa_onnx.SpeakerEmbeddingExtractor(cfg)

            self._extractor = await asyncio.to_thread(_init)
            print(f"LUMEN_VOICE_ID initialized model={self.model_path.name}", flush=True)
            return True

    async def extract_embedding(self, audio_bytes: bytes) -> tuple[list[float], float]:
        await self.ensure_ready()

        def _compute() -> tuple[list[float], float]:
            import numpy as np  # type: ignore

            samples, dur = decode_audio_to_f32_pcm(audio_bytes)
            if dur < MIN_AUDIO_SEC:
                return [], dur
            stream = self._extractor.create_stream()
            arr = np.asarray(samples, dtype=np.float32)
            stream.accept_waveform(SAMPLE_RATE, arr)
            stream.input_finished()
            if not self._extractor.is_ready(stream):
                return [], dur
            emb = self._extractor.compute(stream)
            return normalize_embedding([float(x) for x in emb]), dur

        return await asyncio.to_thread(_compute)

    async def identify(
        self,
        audio_bytes: bytes,
        profiles: list[dict[str, Any]],
        threshold: float = 0.60,
    ) -> VoiceMatch:
        if not profiles:
            return VoiceMatch(error="no_profiles")
        try:
            emb, dur = await self.extract_embedding(audio_bytes)
        except Exception as exc:
            return VoiceMatch(error=str(exc))
        if not emb:
            return VoiceMatch(duration_sec=dur, error="audio_too_short")
        scores: dict[str, float] = {}
        best_cid = ""
        best_score = -1.0
        for prof in profiles:
            cid = str(prof.get("chat_id") or "").strip()
            ref = prof.get("embedding") or []
            if not cid or not isinstance(ref, list):
                continue
            sc = cosine_similarity(emb, ref)
            scores[cid] = round(sc, 4)
            if sc > best_score:
                best_score = sc
                best_cid = cid
        if not best_cid:
            return VoiceMatch(duration_sec=dur, error="no_valid_profiles")
        matched = best_score >= float(threshold)
        return VoiceMatch(
            chat_id=best_cid if matched else "",
            score=round(best_score, 4),
            matched=matched,
            duration_sec=round(dur, 2),
            scores=scores,
        )
