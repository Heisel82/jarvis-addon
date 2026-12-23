"""Gesprächsagent: schickt den erkannten Text an das Jarvis-Add-on und gibt dessen Antwort zurück."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Literal

import aiohttp

from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    ADRESSDATEI,
    DOMAIN,
    NAME,
    SATZ_NICHT_ERREICHBAR,
    SATZ_ZU_LANGSAM,
    STANDARD_ADRESSE,
    ZEIT_GESAMT,
    ZEIT_VERBINDEN,
)

_LOGGER = logging.getLogger(__name__)


def _adresse_lesen() -> str:
    """Adresse des Add-ons aus der Datei lesen, die das Add-on daneben gelegt hat (läuft im Executor)."""
    try:
        daten = json.loads((Path(__file__).parent / ADRESSDATEI).read_text(encoding="utf-8"))
        return str(daten["url"]).rstrip("/")
    except (OSError, ValueError, KeyError, TypeError):
        return STANDARD_ADRESSE


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    url = await hass.async_add_executor_job(_adresse_lesen)
    async_add_entities([JarvisAgent(entry, url)])


class JarvisAgent(conversation.ConversationEntity):
    """Jarvis als Gesprächspartner für den Sprachassistenten."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, entry: ConfigEntry, url: str) -> None:
        self._url = url
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=NAME, entry_type=DeviceEntryType.SERVICE
        )

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        return MATCH_ALL

    async def _fragen(self, text: str, cid: str, sprache: str) -> tuple[str, bool]:
        sitzung = async_get_clientsession(self.hass)
        async with sitzung.post(
            f"{self._url}/gespraech",
            json={"text": text, "conversation_id": cid, "sprache": sprache},
            timeout=aiohttp.ClientTimeout(total=ZEIT_GESAMT, sock_connect=ZEIT_VERBINDEN),
        ) as antwort:
            antwort.raise_for_status()
            daten = await antwort.json()
        return str(daten.get("antwort") or "Erledigt."), bool(daten.get("weiter_zuhoeren"))

    async def _antwort_holen(self, text: str, cid: str, sprache: str) -> tuple[str, bool]:
        try:
            try:
                return await self._fragen(text, cid, sprache)
            except aiohttp.ClientConnectorError:
                # Nur hier ist sicher, dass die Frage NICHT ankam. Vielleicht heißt das Add-on
                # inzwischen anders (neu installiert): Adresse neu lesen, einmal wiederholen.
                neu = await self.hass.async_add_executor_job(_adresse_lesen)
                if neu == self._url:
                    raise
                self._url = neu
                return await self._fragen(text, cid, sprache)
        except aiohttp.ClientConnectionError as fehler:  # auch „keine Verbindung in 5 s“
            _LOGGER.warning("Jarvis-Add-on nicht erreichbar (%s): %s", self._url, fehler)
            return SATZ_NICHT_ERREICHBAR, False
        except TimeoutError:
            _LOGGER.warning("Jarvis-Add-on hat nach %s s nicht geantwortet", ZEIT_GESAMT)
            return SATZ_ZU_LANGSAM, False
        except Exception as fehler:  # noqa: BLE001 - es muss immer ein gesprochener Satz herauskommen
            _LOGGER.warning("Fehler beim Gespräch mit dem Jarvis-Add-on: %s", fehler)
            return SATZ_NICHT_ERREICHBAR, False

    async def _async_handle_message(
        self, user_input: conversation.ConversationInput, chat_log: conversation.ChatLog
    ) -> conversation.ConversationResult:
        cid = chat_log.conversation_id
        satz, weiter = await self._antwort_holen(user_input.text, cid, user_input.language)

        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent(agent_id=user_input.agent_id, content=satz)
        )
        antwort = intent.IntentResponse(language=user_input.language)
        antwort.async_set_speech(satz)
        return conversation.ConversationResult(
            response=antwort, conversation_id=cid, continue_conversation=weiter
        )
