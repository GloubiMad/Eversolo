"""Switch platform for Eversolo audio settings."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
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
    """Set up Eversolo switches."""
    async_add_audio_entities(entry, async_add_entities, "switch", EversoloAudioSwitch)


class EversoloAudioSwitch(EversoloAudioSettingEntity, SwitchEntity):
    """Turn a device audio option on or off."""

    @property
    def is_on(self) -> bool | None:
        """Return the state the device reports."""
        return self._setting.get("current")

    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Turn the option on."""
        await self._async_set(True)

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Turn the option off."""
        await self._async_set(False)

    async def _async_set(self, enabled: bool) -> None:
        """Send the new state and read it back."""
        await self.coordinator.client.async_set_audio_switch(
            self._setting["set_path"], enabled
        )
        await self.coordinator.async_refresh_settings()
