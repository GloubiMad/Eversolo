"""Number platform for Eversolo audio sliders."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .audio import EversoloAudioSettingEntity, async_add_audio_entities
from .coordinator import EversoloDataUpdateCoordinator


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: ConfigEntry[EversoloDataUpdateCoordinator],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Eversolo numbers."""
    async_add_audio_entities(entry, async_add_entities, "number", EversoloAudioNumber)


class EversoloAudioNumber(EversoloAudioSettingEntity, NumberEntity):
    """Move a device audio slider."""

    @property
    def native_min_value(self) -> float:
        """Return the lowest value the device labels."""
        return self._setting.get("min", 0.0)

    @property
    def native_max_value(self) -> float:
        """Return the highest value."""
        setting = self._setting
        if not setting:
            return 100.0
        return self.coordinator.client.allowed_maximum(setting)

    @property
    def native_step(self) -> float:
        """Return the value of one slider position."""
        return self._setting.get("scale", 1.0)

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the displayed unit."""
        return self._setting.get("unit")

    @property
    def native_value(self) -> float | None:
        """Return the current position in the displayed unit."""
        setting = self._setting
        if not setting:
            return None
        return round(setting["offset"] + setting["current"] * setting["scale"], 2)

    async def async_set_native_value(self, value: float) -> None:
        """Send the new value and read it back."""
        await self._async_send(
            self.coordinator.client.async_set_audio_number(self._setting, value)
        )
