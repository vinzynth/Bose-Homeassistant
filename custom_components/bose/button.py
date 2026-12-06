"""Support for Bose power button."""

from pybose.BoseResponse import Preset
from pybose.BoseSpeaker import BoseSpeaker

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import _LOGGER, DOMAIN
from .entity import BoseBaseEntity


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Bose buttons."""
    speaker: BoseSpeaker = hass.data[DOMAIN][config_entry.entry_id]["speaker"]

    try:
        product_settings = await speaker.get_product_settings()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Could not read product settings for presets", exc_info=True)
        product_settings = {}

    raw_presets = ((product_settings or {}).get("presets") or {}).get("presets")
    presets = raw_presets if isinstance(raw_presets, dict) else {}

    entities: list[BoseBaseEntity] = [
        BosePresetbutton(speaker, config_entry, preset, presetNum)
        for presetNum, preset in presets.items()
        if preset is not None
    ]

    # Add Bluetooth pairing button if Bluetooth is supported
    if speaker.has_capability("/bluetooth/sink/pairable"):
        entities.append(BoseBluetoothPairButton(speaker, config_entry))

    # Add button entity with device info
    async_add_entities(
        entities,
        update_before_add=False,
    )

    def parse_message(data):
        resource = (data.get("header") or {}).get("resource")
        body = data.get("body") or {}
        if resource == "/system/productSettings":
            raw = (body.get("presets") or {}).get("presets")
            presets_map = raw if isinstance(raw, dict) else {}

            processed_presets = []
            for entity in entities:
                # Only BosePresetbutton instances implement update_preset
                if isinstance(entity, BosePresetbutton):
                    entity.update_preset(presets_map.get(entity.preset_num))
                    processed_presets.append(entity.preset_num)

            for presetNum, preset in presets_map.items():
                if presetNum not in processed_presets and preset is not None:
                    entity = BosePresetbutton(speaker, config_entry, preset, presetNum)
                    entities.append(entity)
                    async_add_entities(
                        [entity],
                        update_before_add=False,
                    )

    receiver_id = speaker.attach_receiver(parse_message)
    config_entry.async_on_unload(lambda: speaker.detach_receiver(receiver_id))


class BosePresetbutton(BoseBaseEntity, ButtonEntity):
    """Generic accessory button for Bose speakers."""

    def __init__(
        self,
        speaker: BoseSpeaker,
        config_entry,
        preset: Preset,
        presetNum: str,
    ) -> None:
        """Initialize the button."""

        BoseBaseEntity.__init__(self, speaker)
        self._speaker = speaker
        self._cf_unique_id = f"preset_{presetNum}"
        self._attr_name = f"Preset {presetNum}"
        self._preset = preset
        self.preset_num = presetNum
        self.config_entry = config_entry
        self._attr_icon = "mdi:folder-play"
        self.update_preset(preset)

    def update_preset(self, preset: Preset | None) -> None:
        """Update the preset."""
        self._preset = preset
        if not preset:
            self._attr_available = False
            self._attr_name = f"Preset {self.preset_num}"
            self._attr_entity_picture = None
            self._safe_write_ha_state()
            return

        actions = preset.get("actions") or []
        content_item = (
            (actions[0].get("payload") or {}).get("contentItem") or {}
            if actions and isinstance(actions[0], dict)
            else {}
        )
        self._attr_available = True
        self._attr_name = content_item.get("name") or f"Preset {self.preset_num}"
        image_url = content_item.get("imageUrl")
        self.entity_picture = image_url
        self._attr_entity_picture = image_url
        if getattr(self, "hass", None) and getattr(self, "entity_id", None):
            er.async_get(self.hass).async_update_entity(self.entity_id)
            self.async_write_ha_state()

    async def async_press(self, **kwargs) -> None:
        """Press the button."""
        if not self._preset:
            _LOGGER.warning("Preset %s is not configured", self.preset_num)
            return
        _LOGGER.info("Pressing button %s", self._attr_name)
        await self._speaker.request_playback_preset(
            self._preset,
            self.config_entry.data["bose_person_id"],
        )

    async def async_update(self) -> None:
        """Update the button state."""
        _LOGGER.info("Updating button %s", self._attr_name)


class BoseBluetoothPairButton(BoseBaseEntity, ButtonEntity):
    """Button to enable Bluetooth pairing mode on Bose speakers."""

    def __init__(
        self,
        speaker: BoseSpeaker,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize the Bluetooth pairing button."""
        BoseBaseEntity.__init__(self, speaker)
        self._speaker = speaker
        self.config_entry = config_entry
        self._attr_translation_key = "bluetooth_pairing"
        self._attr_icon = "mdi:bluetooth"
        self._attr_entity_category = EntityCategory.CONFIG

    async def async_press(self, **kwargs) -> None:
        """Press the button to enable Bluetooth pairing."""
        _LOGGER.info("Enabling Bluetooth pairing mode")
        try:
            await self._speaker.set_bluetooth_sink_pairable()
        except (ConnectionError, TimeoutError) as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="bluetooth_pairing_failed",
                translation_placeholders={"error": str(err)},
            ) from err
