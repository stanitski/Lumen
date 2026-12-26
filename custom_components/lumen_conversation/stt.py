"""Speech-to-text entity backed by local_lumen (/stt via Gemini)."""
from __future__ import annotations

import io
import logging
import wave
from collections.abc import AsyncIterable
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from homeassistant.components.stt import (
    AudioBitRates,
    AudioChannels,
    AudioCodecs,
    AudioFormats,
    AudioSampleRates,
    SpeechMetadata,
    SpeechResult,
    SpeechResultState,
    SpeechToTextEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_STT_URL, CONF_URL, DEFAULT_STT_URL, DEFAULT_URL

_LOGGER = logging.getLogger(__name__)

_SUPPORTED_LANGUAGES = [
    "uk",
    "uk-UA",
    "en",
    "en-US",
    "en-GB",
    "de",
    "de-DE",
    "pl",
    "pl-PL",
    "fr",
    "fr-FR",
    "es",
    "es-ES",
    "it",
    "it-IT",
    "ru",
    "ru-RU",
]


def _derive_stt_url(entry: ConfigEntry) -> str:
    explicit = str(entry.data.get(CONF_STT_URL) or "").strip()
    if explicit:
        return explicit
    conv_url = str(entry.data.get(CONF_URL) or DEFAULT_URL).strip()
    try:
        parts = urlsplit(conv_url)
        if parts.scheme and parts.netloc:
            return urlunsplit((parts.scheme, parts.netloc, "/stt", "", ""))
    except Exception:
        pass
    return DEFAULT_STT_URL


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([LumenSttEntity(hass, config_entry)])


class LumenSttEntity(SpeechToTextEntity):
    """Lumen STT entity forwarding audio to the local_lumen /stt endpoint."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_stt"
        self._attr_device_info = {
            "identifiers": {("lumen_conversation", entry.entry_id)},
            "name": "Lumen",
            "manufacturer": "Local",
            "model": "Lumen Household AI",
        }

    @property
    def supported_languages(self) -> list[str]:
        return _SUPPORTED_LANGUAGES

    @property
    def supported_formats(self) -> list[AudioFormats]:
        return [AudioFormats.WAV]

    @property
    def supported_codecs(self) -> list[AudioCodecs]:
        return [AudioCodecs.PCM]

    @property
    def supported_bit_rates(self) -> list[AudioBitRates]:
        return [AudioBitRates.BITRATE_16]

    @property
    def supported_sample_rates(self) -> list[AudioSampleRates]:
        return [AudioSampleRates.SAMPLERATE_16000]

    @property
    def supported_channels(self) -> list[AudioChannels]:
        return [AudioChannels.CHANNEL_MONO]

    async def async_process_audio_stream(
        self,
        metadata: SpeechMetadata,
        stream: AsyncIterable[bytes],
    ) -> SpeechResult:
        chunks: list[bytes] = []
        async for chunk in stream:
            if chunk:
                chunks.append(chunk)
        audio_data = b"".join(chunks)
        if not audio_data:
            return SpeechResult("", SpeechResultState.ERROR)

        if audio_data[:4] == b"RIFF":
            wav_bytes = audio_data
        else:
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(int(metadata.sample_rate) or 16000)
                wf.writeframes(audio_data)
            wav_bytes = buf.getvalue()

        stt_url = _derive_stt_url(self.entry)
        params = {"language": str(metadata.language or "")}
        session = async_get_clientsession(self.hass)

        try:
            async with session.post(
                stt_url,
                params=params,
                data=wav_bytes,
                headers={"Content-Type": "audio/wav"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status == 200 and data.get("ok"):
                    text = str(data.get("text") or "").strip()
                    if text:
                        return SpeechResult(text, SpeechResultState.SUCCESS)
                    return SpeechResult("", SpeechResultState.ERROR)
                _LOGGER.warning("Lumen STT HTTP %s: %s", resp.status, data)
                return SpeechResult("", SpeechResultState.ERROR)
        except Exception as exc:
            _LOGGER.warning("Lumen STT request failed: %s", exc)
            return SpeechResult("", SpeechResultState.ERROR)
