"""Conversation entity forwarding Assist voice/text queries to local_lumen."""
from __future__ import annotations

import logging
from typing import Literal

import aiohttp
from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_SPEAK_VIA_SPEAKER, CONF_URL, DEFAULT_SPEAK_VIA_SPEAKER, DEFAULT_URL

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([LumenConversationEntity(hass, config_entry)])


class LumenConversationEntity(conversation.ConversationEntity):
    """Lumen Conversation Agent backed by the local_lumen add-on."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = {
            "identifiers": {("lumen_conversation", entry.entry_id)},
            "name": "Lumen",
            "manufacturer": "Local",
            "model": "Lumen Household AI",
        }

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        return MATCH_ALL

    async def _async_handle_message(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        url = str(self.entry.data.get(CONF_URL) or DEFAULT_URL).strip()
        speak_via_speaker = bool(self.entry.data.get(CONF_SPEAK_VIA_SPEAKER, DEFAULT_SPEAK_VIA_SPEAKER))
        session = async_get_clientsession(self.hass)

        payload = {
            "text": user_input.text,
            "speak_via_speaker": speak_via_speaker,
            "conversation_id": chat_log.conversation_id,
        }

        speech_text = ""
        display_text = ""
        try:
            async with session.post(
                url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=60),
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status == 200 and data.get("ok"):
                    speech_text = str(data.get("speech") or data.get("text") or "").strip()
                    display_text = str(data.get("text") or speech_text).strip()
                else:
                    display_text = str(data.get("text") or data.get("speech") or f"Lumen HTTP {resp.status}")
                    speech_text = str(data.get("speech") or "Вибач, зараз не зміг відповісти.")
        except Exception as exc:
            _LOGGER.warning("Lumen conversation request failed: %s", exc)
            display_text = f"Не вдалося з'єднатися з Lumen: {exc}"
            speech_text = "Вибач, зараз немає зв'язку з Люменом."

        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent(
                agent_id=self.entity_id,
                content=display_text,
            )
        )

        intent_response = intent.IntentResponse(language=user_input.language)
        # When the home speaker handles audio output, return empty speech so the satellite doesn't speak twice
        # (and Assist UI still shows the full text from chat_log / display_text).
        intent_response.async_set_speech("" if speak_via_speaker else speech_text)
        return conversation.ConversationResult(
            response=intent_response,
            conversation_id=chat_log.conversation_id,
        )
