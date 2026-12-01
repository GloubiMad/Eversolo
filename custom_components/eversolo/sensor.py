"""Sensor platform for Eversolo."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import EversoloDataUpdateCoordinator
from .entity import EversoloEntity


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: ConfigEntry[EversoloDataUpdateCoordinator],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Eversolo sensors."""
    async_add_entities([EversoloBufferMargin(entry.runtime_data)])


class EversoloBufferMargin(EversoloEntity, SensorEntity):
    """How far the playback buffer is ahead of what is playing.

    The firmware often reports a buffer position of 0, whatever is playing: the
    margin is unknown then, rather than a misleading negative number.
    """

    _attr_translation_key = "buffer_margin"
    _attr_icon = "mdi:timer-sand"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: EversoloDataUpdateCoordinator) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_buffer_margin"

    @property
    def _positions(self) -> tuple[int | None, int | None]:
        """Return the playback and buffer positions, in milliseconds."""
        playback = self.coordinator.data.get("music_control_state") or {}
        info = playback.get("everSoloPlayInfo") or {}
        buffered = playback.get("bufferPosition") or info.get("bufferPosition")
        return playback.get("position"), buffered

    @property
    def native_value(self) -> float | None:
        """Return the margin in seconds."""
        position, buffered = self._positions
        if not isinstance(position, int) or not isinstance(buffered, int):
            return None
        if buffered <= 0:
            return None
        return (buffered - position) / 1000

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return both raw positions, in milliseconds."""
        position, buffered = self._positions
        return {"position_ms": position, "buffer_position_ms": buffered or 0}
