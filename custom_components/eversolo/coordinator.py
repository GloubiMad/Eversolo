"""Data coordinator for Eversolo devices."""

from __future__ import annotations

from datetime import timedelta
from functools import partial
import time
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_URL
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from wakeonlan import send_magic_packet
from yarl import URL

from .api import (
    EversoloApiClient,
    EversoloApiClientAuthenticationError,
    EversoloApiClientCommunicationError,
    EversoloApiClientError,
)
from .const import (
    CONF_ABLE_REMOTE_BOOT,
    CONF_ABLE_REMOTE_REBOOT,
    CONF_ABLE_REMOTE_SHUTDOWN,
    CONF_ABLE_REMOTE_SLEEP,
    CONF_FIRMWARE,
    CONF_MODEL,
    CONF_NET_MAC,
    CONF_POWER_BEHAVIOR,
    DEFAULT_POWER_BEHAVIOR,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    LOGGER,
    POWER_DOWN_SETTLE,
    SETTINGS_UPDATE_INTERVAL,
    TOLERATED_FAILED_POLLS,
    UNLOCK_CONFIRM_TIMEOUT,
    XLR_MAX_VOLUME_DB,
    XLR_UNLOCKED_VOLUME_DB,
    WOL_PORTS,
)
from .dlna import RENDERER_SEARCH_TARGETS

DLNA_DMR_DOMAIN = "dlna_dmr"

# Title and message of the notification, by Home Assistant language.
UNLOCK_NOTICE = {
    "en": (
        "Eversolo: volume above {normal:g} dB",
        "The volume stays at {normal:g} dB. To allow up to {higher:g} dB, press "
        "confirmation 1 then confirmation 2 on the device page, each within "
        "{seconds} seconds.",
    ),
    "fr": (
        "Eversolo : volume au-dessus de {normal:g} dB",
        "Le volume reste à {normal:g} dB. Pour autoriser jusqu’à {higher:g} dB, "
        "appuyez sur Confirmation 1 puis Confirmation 2 sur la page de "
        "l’appareil, en moins de {seconds} secondes à chaque fois.",
    ),
}


class EversoloDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinate real-time state and slower-changing device settings."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: EversoloApiClient,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        self.client = client
        self.device_info: dict[str, Any] = self._device_info_from_entry(config_entry)
        self._settings_data: dict[str, Any] = {}
        self._settings_refresh_at = 0.0
        self._failed_polls = 0
        self._power_down_at: float | None = None
        self.last_realtime_update = None
        # 0: nothing asked, 1 and 2: waiting for that confirmation.
        self.unlock_step = 0
        self._cancel_unlock_timeout = None
        super().__init__(
            hass=hass,
            logger=LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_UPDATE_INTERVAL),
        )
        self.data = {}

    @staticmethod
    def _device_info_from_entry(entry: ConfigEntry) -> dict[str, Any]:
        """Build the persisted identity fallback for an offline device."""
        return {
            "model": entry.data.get(CONF_MODEL),
            "firmware": entry.data.get(CONF_FIRMWARE),
            "net_mac": entry.data.get(CONF_NET_MAC),
            "ableRemoteBoot": entry.data.get(CONF_ABLE_REMOTE_BOOT, False),
            "ableRemoteSleep": entry.data.get(CONF_ABLE_REMOTE_SLEEP, False),
            "ableRemoteShutdown": entry.data.get(CONF_ABLE_REMOTE_SHUTDOWN, True),
            "ableRemoteReboot": entry.data.get(CONF_ABLE_REMOTE_REBOOT, True),
        }

    async def _async_setup(self) -> None:
        """Load device identity once, outside the two-second polling loop."""
        try:
            self.device_info = await self.client.async_get_device_model()
        except EversoloApiClientAuthenticationError as err:
            raise ConfigEntryAuthFailed from err
        except EversoloApiClientError as err:
            if not self.device_info.get(CONF_NET_MAC):
                raise UpdateFailed(
                    f"Could not identify Eversolo device: {err}"
                ) from err
            LOGGER.debug("Using persisted device identity while offline: %s", err)
            return

        persistent = {
            **self.config_entry.data,
            CONF_MODEL: self.device_info.get("model"),
            CONF_FIRMWARE: self.device_info.get("firmware"),
            CONF_NET_MAC: self.device_info.get("net_mac"),
            CONF_ABLE_REMOTE_BOOT: bool(self.device_info.get("ableRemoteBoot", False)),
            CONF_ABLE_REMOTE_SLEEP: bool(
                self.device_info.get("ableRemoteSleep", False)
            ),
            CONF_ABLE_REMOTE_SHUTDOWN: bool(
                self.device_info.get("ableRemoteShutdown", True)
            ),
            CONF_ABLE_REMOTE_REBOOT: bool(
                self.device_info.get("ableRemoteReboot", True)
            ),
        }
        persistent = {
            key: value for key, value in persistent.items() if value is not None
        }
        if persistent != dict(self.config_entry.data):
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data=persistent,
                title=self._device_title,
                unique_id=(
                    format_mac(mac)
                    if self.config_entry.unique_id is None
                    and (mac := self.device_info.get("net_mac"))
                    else self.config_entry.unique_id
                ),
            )

    @property
    def _device_title(self) -> str:
        """Return a friendly config-entry title."""
        model = self.device_info.get("model")
        return f"Eversolo {model}" if model else "Eversolo"

    @property
    def can_wake(self) -> bool:
        """Return whether Wake-on-LAN can be offered."""
        return bool(
            self.device_info.get("ableRemoteBoot") and self.device_info.get("net_mac")
        )

    @property
    def can_standby(self) -> bool:
        """Return whether standby is advertised or discovered."""
        if self.device_info.get("ableRemoteSleep"):
            return True
        options = self._settings_data.get("power_options", {}).get("data") or []
        return any(
            isinstance(option, dict) and option.get("tag") == "standby"
            for option in options
        )

    @property
    def _tolerated_failed_polls(self) -> int:
        """Return how many missed polls to ride out before reporting a loss.

        None of them while the device is shutting down on request: there a
        missed poll is the expected answer, and riding it out would leave the
        player reporting the state it had before the power button was pressed.
        A poll that still succeeds inside that window only means the device
        has not gone yet, so asking it to wake is what ends the window.
        """
        if self._power_down_at is None:
            return TOLERATED_FAILED_POLLS
        if time.monotonic() - self._power_down_at <= POWER_DOWN_SETTLE:
            return 0
        self._power_down_at = None
        return TOLERATED_FAILED_POLLS

    async def _async_update_data(self) -> dict[str, Any]:
        """Refresh playback state quickly and settings only when due."""
        try:
            playback = await self.client.async_get_music_control_state()
        except EversoloApiClientAuthenticationError as err:
            raise ConfigEntryAuthFailed from err
        except EversoloApiClientCommunicationError as err:
            self._failed_polls += 1
            if self.data and self._failed_polls <= self._tolerated_failed_polls:
                LOGGER.debug(
                    "Keeping the last Eversolo state after %s failed poll(s): %s",
                    self._failed_polls,
                    err,
                )
                return self.data
            raise UpdateFailed(str(err)) from err
        except EversoloApiClientError as err:
            raise UpdateFailed(f"Invalid Eversolo response: {err}") from err

        self._failed_polls = 0
        await self._async_enforce_volume_cap(playback)
        now = time.monotonic()
        if now >= self._settings_refresh_at:
            self._settings_data = await self.client.async_get_settings_data(
                self._settings_data
            )
            self._settings_refresh_at = now + SETTINGS_UPDATE_INTERVAL
            await self._async_enforce_volume_settings()

        self.last_realtime_update = dt_util.utcnow()
        return {"music_control_state": playback, **self._settings_data}

    async def _async_enforce_volume_cap(self, playback: dict[str, Any]) -> None:
        """Bring the volume back down when it was raised past the cap elsewhere.

        The knob, the remote and the Eversolo app do not go through Home
        Assistant, so this only acts after the next poll.
        """
        cap = self.client.volume_cap(playback)
        volume = playback.get("volumeData") or {}
        current = volume.get("currenttVolume")
        if cap is None or not isinstance(current, int) or current <= cap:
            return
        LOGGER.warning(
            "Eversolo volume %s is above the XLR limit, lowering it to %s",
            current,
            cap,
        )
        try:
            await self.client.async_set_volume(cap)
        except EversoloApiClientError as err:
            LOGGER.error("Could not lower the Eversolo volume: %s", err)
            return
        playback["volumeData"] = {**volume, "currenttVolume": cap}

    async def _async_enforce_volume_settings(self) -> None:
        """Keep the device's own volume settings within what is allowed."""
        settings = self._settings_data.get("audio_settings") or {}
        try:
            changed = await self.client.async_enforce_volume_settings(settings)
        except EversoloApiClientError as err:
            LOGGER.error("Could not protect the Eversolo volume settings: %s", err)
            return
        if changed:
            # Read the corrected values on the next poll.
            self._settings_refresh_at = 0

    @callback
    def _set_unlock_step(self, step: int) -> None:
        """Move the confirmation sequence, restarting its time limit."""
        if self._cancel_unlock_timeout:
            self._cancel_unlock_timeout()
            self._cancel_unlock_timeout = None
        self.unlock_step = step
        if not step:
            persistent_notification.async_dismiss(self.hass, self._notice_id)
        if step:

            @callback
            def expire(_now) -> None:
                self._cancel_unlock_timeout = None
                self._set_unlock_step(0)

            self._cancel_unlock_timeout = async_call_later(
                self.hass, UNLOCK_CONFIRM_TIMEOUT, expire
            )
        self.async_update_listeners()

    @property
    def _notice_id(self) -> str:
        """Return the identifier of the confirmation notification."""
        return f"{DOMAIN}_{self.config_entry.entry_id}_volume_unlock"

    @callback
    def async_request_higher_volume(self) -> None:
        """Start the request when more volume was asked for, and say how."""
        if self.client.volume_unlocked:
            return
        if self.unlock_step == 0:
            self._set_unlock_step(1)
        language = self.hass.config.language.split("-")[0]
        title, message = UNLOCK_NOTICE.get(language, UNLOCK_NOTICE["en"])
        values = {
            "normal": XLR_MAX_VOLUME_DB,
            "higher": XLR_UNLOCKED_VOLUME_DB,
            "seconds": UNLOCK_CONFIRM_TIMEOUT,
        }
        persistent_notification.async_create(
            self.hass,
            message.format(**values),
            title.format(**values),
            self._notice_id,
        )

    @callback
    def cancel_unlock_request(self) -> None:
        """Forget a pending request."""
        self._set_unlock_step(0)

    async def async_advance_unlock(self, step: int) -> None:
        """Request the higher volume (step 0), then confirm it twice (1, 2)."""
        if self.client.volume_unlocked or step != self.unlock_step:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="unlock_out_of_order"
            )
        if step < 2:
            self._set_unlock_step(step + 1)
            return
        self._set_unlock_step(0)
        self.client.volume_unlocked = True
        try:
            await self._async_write_volume_limit(XLR_UNLOCKED_VOLUME_DB)
        except EversoloApiClientError, HomeAssistantError:
            self.client.volume_unlocked = False
            raise
        LOGGER.warning("Eversolo volume unlocked up to %s dB", XLR_UNLOCKED_VOLUME_DB)
        await self.async_refresh_settings()

    async def async_lock_volume(self) -> None:
        """Return to the normal limit and bring the volume back under it."""
        self.client.volume_unlocked = False
        self._set_unlock_step(0)
        # Volume first: it matters even if the limit cannot be written.
        playback = await self.client.async_get_music_control_state()
        await self._async_enforce_volume_cap(playback)
        await self._async_write_volume_limit(XLR_MAX_VOLUME_DB)
        await self.async_refresh_settings()

    async def _async_write_volume_limit(self, decibels: float) -> None:
        """Set the device's own analog volume limit."""
        settings = await self.client.async_get_audio_settings()
        limit = next(
            (item for item in settings.values() if item.get("guard") == "limit"),
            None,
        )
        if limit is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="volume_limit_missing"
            )
        await self.client.async_set_audio_number(limit, decibels)

    async def async_refresh_settings(self) -> None:
        """Force settings to refresh after a command changes them."""
        self._settings_refresh_at = 0
        await self.async_request_refresh()

    async def async_send_wol(self) -> None:
        """Send the magic packet on Eversolo's documented and legacy ports."""
        net_mac = self.device_info.get("net_mac")
        if not net_mac:
            LOGGER.warning("No wired MAC address is available for Wake-on-LAN")
            return
        self._power_down_at = None
        for port in WOL_PORTS:
            await self.hass.async_add_executor_job(
                partial(send_magic_packet, net_mac, port=port)
            )

    async def async_power_off(self) -> None:
        """Apply the configured power-off behavior."""
        behavior = self.config_entry.options.get(
            CONF_POWER_BEHAVIOR, DEFAULT_POWER_BEHAVIOR
        )
        if behavior == "standby" and self.can_standby:
            await self.client.async_trigger_standby()
        else:
            await self.client.async_trigger_power_off()
        self._power_down_at = time.monotonic()
        await self.async_request_refresh()

    async def async_dlna_locations(self) -> list[str]:
        """Return the DLNA description URLs Home Assistant knows for this device.

        The SSDP cache comes first: Home Assistant refreshes it whenever the
        device announces itself, so it follows the renderer when its port
        changes. The URL stored by Home Assistant's dlna_dmr integration is
        the fallback, for when the cache has not heard from the device yet.
        """
        # Imported here: the module needs async-upnp-client, which Home
        # Assistant installs for ssdp, a declared dependency, before this runs.
        from homeassistant.components import ssdp

        candidates: list[str | None] = []
        for target in RENDERER_SEARCH_TARGETS:
            candidates.extend(
                info.ssdp_location
                for info in await ssdp.async_get_discovery_info_by_st(self.hass, target)
            )
        candidates.extend(
            entry.data.get(CONF_URL)
            for entry in self.hass.config_entries.async_entries(DLNA_DMR_DOMAIN)
        )
        locations: list[str] = []
        for location in candidates:
            if (
                location
                and location not in locations
                and URL(location).host == self.client.host
            ):
                locations.append(location)
        return locations

    @property
    def diagnostics_summary(self) -> dict[str, Any]:
        """Return non-sensitive coordinator state for diagnostics."""
        return {
            "host": self.config_entry.data.get(CONF_HOST),
            "port": self.config_entry.data.get(CONF_PORT),
            "last_update_success": self.last_update_success,
            "device_info": self.device_info,
            "available_data": sorted(self.data),
            "library_prefix": self.client.library_prefix,
        }
