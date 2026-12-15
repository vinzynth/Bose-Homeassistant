"""Base entity for Bose integration."""

from typing import Any, cast

from propcache.api import cached_property
from pybose.BoseSpeaker import BoseSpeaker

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, SIGNAL_CONNECTION_STATE_CHANGED


def is_speaker_connected(speaker: Any) -> bool:
    """Return False when the speaker WebSocket is known to be disconnected."""
    if speaker is None:
        return False
    is_connected = getattr(speaker, "is_connected", None)
    if callable(is_connected) and not is_connected():
        return False
    # If pybose's receiver task exited without clearing _connected and no
    # reconnect is currently in flight, treat the socket as disconnected.
    receiver_task = getattr(speaker, "_receiver_task", None)
    connecting = getattr(speaker, "_connecting", None)
    if (
        receiver_task is not None
        and callable(getattr(receiver_task, "done", None))
        and receiver_task.done()
        and (
            connecting is None
            or (callable(getattr(connecting, "done", None)) and connecting.done())
        )
    ):
        return False
    return True


class BoseBaseEntity(Entity):
    """Base entity for Bose integration."""

    _cf_unique_id: str | None = None

    def __init__(self, speaker: BoseSpeaker) -> None:
        """Initialize the entity."""
        self.speaker = speaker

        self._attr_has_entity_name = True

    def _get_config_entry_id(self) -> str | None:
        """Return the owning config entry id, if attached to this entity."""
        entry = getattr(self, "config_entry", None) or getattr(
            self, "_config_entry", None
        )
        return getattr(entry, "entry_id", None)

    @callback
    def _handle_connection_state_changed(self) -> None:
        """Push updated availability when the speaker WebSocket state changes."""
        self._safe_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Receive the speaker's notifications while the entity is in Home Assistant.

        Disabled entities are never added, and writing their state from a
        notification raised inside pybose's receiver loop, which then stopped
        all updates (issue #128).
        """
        await super().async_added_to_hass()
        handler = getattr(self, "_parse_message", None)
        if handler is not None:
            speaker = self.speaker
            receiver_id = speaker.attach_receiver(handler)
            self.async_on_remove(lambda: speaker.detach_receiver(receiver_id))

        entry_id = self._get_config_entry_id()
        if (
            getattr(self, "hass", None) is not None
            and hasattr(self.hass, "data")
            and entry_id is not None
        ):
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    SIGNAL_CONNECTION_STATE_CHANGED.format(entry_id),
                    self._handle_connection_state_changed,
                )
            )

    def _get_base_device_id(self) -> str:
        """Return a stable device identifier, falling back to config_entry guid."""
        device_id = self.speaker.get_device_id()
        if device_id:
            return cast(str, device_id)
        entry = getattr(self, "config_entry", None) or getattr(
            self, "_config_entry", None
        )
        if entry is not None and entry.data.get("guid"):
            return cast(str, entry.data["guid"])
        return cast(str, device_id)

    def _is_speaker_connected(self) -> bool:
        """Return False when the speaker WebSocket is known to be disconnected."""
        speaker = getattr(self, "speaker", None)
        if speaker is None:
            return True
        return is_speaker_connected(speaker)

    @property
    def available(self) -> bool:
        """Return True while the entity is available and the speaker is connected."""
        return super().available and self._is_speaker_connected()

    def _safe_write_ha_state(self) -> None:
        """Write state only when the entity is registered in Home Assistant."""
        if getattr(self, "hass", None) is not None and getattr(self, "entity_id", None):
            self.async_write_ha_state()

    @cached_property
    def device_info(self) -> DeviceInfo:
        """Return the device info of the entity."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._get_base_device_id())},
        )

    @cached_property
    def unique_id(self) -> str:
        """Return a unique ID for this entity."""
        base_id = self._get_base_device_id()

        if (
            hasattr(self, "_cf_unique_id")
            and self._cf_unique_id is not None
            and self._cf_unique_id.strip()
        ):
            name_part = self._cf_unique_id.strip()
        elif (
            hasattr(self, "_attr_translation_key")
            and self._attr_translation_key is not None
            and self._attr_translation_key.strip()
        ):
            name_part = self._attr_translation_key.strip()
        elif (
            hasattr(self, "_attr_name")
            and self._attr_name is not None
            and self._attr_name.strip()
        ):
            name_part = self._attr_name.strip()
        else:
            name_part = "error"

        if not name_part:
            return base_id
        name_part = name_part.lower().replace(" ", "_")
        return f"{base_id}_{name_part}"
