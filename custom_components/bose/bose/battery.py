"""Battery helper mixin for Bose integration.

This module provides a small helper mixin used by battery-related
entities. It intentionally does not inherit from Home Assistant
Entity classes to avoid multiple-inheritance conflicts.
"""

from typing import Any, cast

from pybose.BoseResponse import Battery
from pybose.BoseSpeaker import BoseSpeaker

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from ..const import _LOGGER, DOMAIN
from ..coordinator import BoseCoordinator


def dummy_battery_status() -> Battery:
    """Return dummy battery status. Used for testing."""
    data = {
        "chargeStatus": "CHARGING",
        "chargerConnected": "CONNECTED",
        "minutesToEmpty": 433,
        "minutesToFull": 65535,
        "percent": 42,
        "sufficientChargerConnected": True,
        "temperatureState": "NORMAL",
    }
    return Battery(cast(Any, data))


class BoseBatteryBase:
    """Helper mixin for Bose battery sensors."""

    def __init__(
        self,
        speaker: BoseSpeaker,
        config_entry: ConfigEntry,
        hass: HomeAssistant,
        coordinator: BoseCoordinator,
    ) -> None:
        """Initialize the battery helper on the entity instance."""
        self.speaker = speaker
        self.config_entry = config_entry
        self.coordinator = coordinator
        self._attr_device_info = {
            "identifiers": {(DOMAIN, config_entry.data["guid"])},
        }
        self.hass = hass

    def _parse_message(self, data):
        """Parse real-time messages from the speaker."""
        if (data.get("header") or {}).get("resource") == "/system/battery":
            body = data.get("body")
            if body is not None:
                self._attr_available = True
                self.update_from_battery_status(Battery(body))
                if getattr(self, "hass", None) and getattr(self, "entity_id", None):
                    self.async_write_ha_state()

    def update_from_battery_status(self, battery_status: Battery):
        """Implmented in sensor."""
        raise NotImplementedError(
            "update_from_battery_status not implemented in sensor"
        )

    async def async_update(self) -> None:
        """Fetch the latest battery status.

        This is the standard Entity update hook. Do NOT call
        async_write_ha_state() here: Home Assistant writes the state itself
        after this returns, and calling it manually (e.g. while
        update_before_add is in flight, before the entity_id is assigned)
        raises NoEntitySpecifiedError.
        """
        if not getattr(self, "hass", None):
            return
        is_connected = getattr(self.speaker, "is_connected", None)
        if callable(is_connected) and not is_connected():
            self._attr_available = False
            return
        try:
            battery_data = await self.coordinator.get_battery_status()
            battery_status = Battery(battery_data)
            self._attr_available = True
            self.update_from_battery_status(battery_status)
        except Exception as err:  # noqa: BLE001
            if callable(is_connected) and not is_connected():
                self._attr_available = False
                _LOGGER.debug(
                    "Skipping battery update for offline speaker %s: %s",
                    self.config_entry.data["ip"],
                    err,
                )
                return
            _LOGGER.exception(
                "Error updating battery status for %s", self.config_entry.data["ip"]
            )
