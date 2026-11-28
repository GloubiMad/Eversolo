"""Shared base for the settings a device describes about itself."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import EversoloApiClientError
from .coordinator import EversoloDataUpdateCoordinator
from .entity import EversoloEntity

def audio_settings_of_kind(
    coordinator: EversoloDataUpdateCoordinator, kind: str
) -> list[str]:
    """Return the keys of the discovered settings of one kind."""
    settings = coordinator.data.get("audio_settings") or {}
    return [key for key, setting in settings.items() if setting.get("kind") == kind]


def async_add_audio_entities(
    entry: ConfigEntry[EversoloDataUpdateCoordinator],
    async_add_entities: AddConfigEntryEntitiesCallback,
    kind: str,
    factory: Callable[[EversoloDataUpdateCoordinator, str], Entity],
) -> None:
    """Add the settings of one kind, including any the device reveals later.

    Some only exist while another is on, such as the bypasses that appear when
    the subwoofer output is enabled.
    """
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def add_new() -> None:
        new = [
            key
            for key in audio_settings_of_kind(coordinator, kind)
            if key not in known
        ]
        if new:
            known.update(new)
            async_add_entities(factory(coordinator, key) for key in new)

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))


class EversoloAudioSettingEntity(EversoloEntity):
    """Represent one device-described setting.

    Disabled by default: each one changes how the device behaves, so the user
    enables the ones they want to control.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: EversoloDataUpdateCoordinator, key: str) -> None:
        """Name the entity with the title the device gives the setting."""
        super().__init__(coordinator)
        self._setting_key = key
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_audio_{key}"
        self._attr_name = str(self._setting.get("name") or key)

    @property
    def _setting(self) -> dict[str, Any]:
        """Return the last read state of this setting."""
        settings = self.coordinator.data.get("audio_settings") or {}
        return settings.get(self._setting_key) or {}

    async def _async_send(self, command: Coroutine[Any, Any, None]) -> None:
        """Run a write, show why it failed, and read the setting back."""
        try:
            await command
        except EversoloApiClientError as err:
            raise HomeAssistantError(f"{self._attr_name}: {err}") from err
        await self.coordinator.async_refresh_settings()

    @property
    def available(self) -> bool:
        """Return whether the device still offers this setting."""
        return super().available and bool(self._setting)
