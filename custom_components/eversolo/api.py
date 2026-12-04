"""Asynchronous client for the local Eversolo/Zidoo HTTP API."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import json
import re
import socket
from typing import Any

import aiohttp
from yarl import URL

from .const import (
    LOGGER,
    VOLUME_UNITS_PER_DB,
    XLR_BOOT_VOLUME_DB,
    XLR_MAX_VOLUME_DB,
    XLR_UNLOCKED_VOLUME_DB,
)

API_TIMEOUT = aiohttp.ClientTimeout(total=5)
MAX_CONCURRENT_REQUESTS = 2
FAVORITES_APP_PACKAGE = "com.eversolo.mycollection.app"
# Firmware generations serve the music-library endpoints under either prefix.
LIBRARY_PREFIXES = ("/ZidooMusicControl/v2", "/MusicControl/v2")
FAVORITES_COUNT = 200
SOURCE_FAVORITES_COUNT = 100
APP_FRIENDLY_NAMES = {
    "com.amazon.mp3": "Amazon Music",
    "com.apple.android.music": "Apple Music",
    "com.aspiro.tidal": "TIDAL",
    "com.audials": "Audials Play",
    "com.bbc.sounds": "BBC Sounds",
    "com.earthflare.anddroid.radioparadisewidget": "Radio Paradise",
    "com.eversolo.mycollection.app": "My Favorites",
    "com.prestomusic.app": "Presto Music",
    "com.qobuz.music": "Qobuz",
    "com.rhapsody.napster": "Napster",
    "com.spotify.music": "Spotify",
    "com.tunein.player": "TuneIn Radio",
    "tunein.player": "TuneIn Radio",
    "com.yuriy.openradio": "Open Radio",
    "deezer.android.app": "Deezer",
    "net.programmierecke.radiodroid2": "RadioDroid 2",
}
MUSIC_APP_HINTS = (
    "amazon music",
    "apple music",
    "calm radio",
    "deezer",
    "favorite",
    "highresaudio",
    "idagio",
    "kkbox",
    "music",
    "presto",
    "qobuz",
    "radio paradise",
    "soundcloud",
    "sony",
    "spotify",
    "tidal",
    "tunein",
)


# Sources whose live audio block is authoritative: Bluetooth (4), Spotify
# Connect (6), DLNA (7) and streaming apps such as Deezer (8). On these the
# firmware leaves `playingMusic` on whatever the internal player played last.
LIVE_PLAY_TYPES = (4, 6, 7, 8)
SETTINGS_ROOT = "/SystemSettings/"
# The tree the device describes: Audio, Playback, Display and General menus.
SETTINGS_TREE = "/SystemSettings/getSystemSettings"
# Menus the tree leaves out.
EXTRA_MENUS = (("Subwoofer", "/SystemSettings/audioSettings/getSubOutputOption"),)
# Already exposed by other entities, or not a setting.
SKIPPED_TAGS = frozenset(
    {"ScreenBrightness", "KnobBrightness", "VUMode", "SpPlayMode", "About"}
)
MAX_MENU_DEPTH = 3
# Volume step assumed while the device setting is unknown: the largest, 3 dB.
DEFAULT_STEP_UNITS = 6
# Query templates the device advertises for its sliders.
SLIDER_QUERY = "index="
TYPED_SLIDER_QUERY = "index=%s&type=%s"
DELAY_QUERY = "unit=%s&mainDistance=%s&subDistance=%s&type=%s"
# Sliders sharing one typed command, with the `type` value measured on a DMP-A6.
TYPED_SLIDERS = (
    ("pcmObj", 0, "pcm", "PCM", None),
    ("dsdObj", 1, "dsd", "DSD", None),
    ("crossoverObj", 0, "", "", "Hz"),
)
# The device advertises no bounds for the speaker distances.
MAX_DISTANCE_CM = 1500


class EversoloApiClientError(Exception):
    """Base exception for Eversolo API failures."""


class EversoloVolumeBlockedError(EversoloApiClientError):
    """Raised when a command would go past the allowed volume."""


class EversoloApiClientCommunicationError(EversoloApiClientError):
    """Raised when the device cannot be reached."""


class EversoloApiClientAuthenticationError(EversoloApiClientError):
    """Raised when the device rejects authentication."""


class EversoloApiClientResponseError(EversoloApiClientError):
    """Raised when the device returns an invalid response."""


class EversoloApiClientUnsupportedError(EversoloApiClientError):
    """Raised when a model or firmware does not support an endpoint."""


def _decibels(title: str) -> float | None:
    """Return the level a label such as "-35 dB" names."""
    match = re.match(r"\s*(-?\d+(?:\.\d+)?)\s*dB", title)
    return float(match.group(1)) if match else None


class EversoloApiClient:
    """Communicate with an Eversolo device over its local HTTP API."""

    def __init__(
        self,
        host: str,
        port: int,
        session: aiohttp.ClientSession,
    ) -> None:
        """Initialize the client."""
        self._host = host
        self._port = port
        self._session = session
        self._request_semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        self._library_prefix: str | None = None
        # Raised only by the double confirmation, and never persisted.
        self.volume_unlocked = False

    @property
    def host(self) -> str:
        """Return the configured host."""
        return self._host

    @property
    def port(self) -> int:
        """Return the configured port."""
        return self._port

    @property
    def library_prefix(self) -> str | None:
        """Return the music-library prefix this firmware answered on."""
        return self._library_prefix

    def _url(self, path: str) -> URL:
        """Build a safe local API URL, including IPv6 hosts."""
        return URL.build(scheme="http", host=self._host, port=self._port).with_path(
            path
        )

    async def async_get_music_control_state(self) -> dict[str, Any]:
        """Return the complete real-time playback state."""
        return await self._request_json("/ZidooMusicControl/v2/getState")

    async def async_get_settings_data(
        self, previous_data: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Fetch slower-changing settings without failing the real-time poll."""
        previous = dict(previous_data or {})
        fetchers: dict[str, Callable[[], Awaitable[Any]]] = {
            "display_brightness": self.async_get_display_brightness,
            "input_output_state": self.async_get_input_output_state,
            "knob_brightness": self.async_get_knob_brightness,
            "vu_mode_state": self.async_get_vu_mode_state,
            "spectrum_mode_state": self.async_get_spectrum_state,
            "power_options": self.async_get_power_options,
            "streaming_apps": self.async_get_streaming_apps,
            "favorites": self.async_get_source_favorites,
            "song_lists": self.async_get_song_lists,
            "play_queue": self.async_get_play_queue,
            "audio_settings": self.async_get_audio_settings,
        }

        results = await asyncio.gather(
            *(fetcher() for fetcher in fetchers.values()),
            return_exceptions=True,
        )
        updated = previous
        for (key, _fetcher), result in zip(fetchers.items(), results, strict=True):
            if isinstance(result, EversoloApiClientUnsupportedError):
                LOGGER.debug("Endpoint for %s is not supported", key)
                updated.pop(key, None)
            elif isinstance(result, EversoloApiClientError):
                LOGGER.debug("Could not refresh %s: %s", key, result)
            elif isinstance(result, Exception):
                LOGGER.exception(
                    "Unexpected error while refreshing %s", key, exc_info=result
                )
            else:
                updated[key] = result

        try:
            if await self.async_has_knob_color():
                updated["knob_color_state"] = await self.async_get_knob_color_state()
            else:
                updated.pop("knob_color_state", None)
        except EversoloApiClientError as err:
            LOGGER.debug("Could not refresh knob color support: %s", err)

        updated["is_display_on"] = self.extract_is_screen_on(
            updated.get("power_options", {})
        )
        return updated

    @staticmethod
    def transform_sources(
        input_output_state: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Normalize inputs while preserving the device-provided tag and index."""
        return [
            {
                "index": int(source.get("index", index)),
                "title": str(
                    source.get("name") or source.get("title") or source.get("tag")
                ),
                "tag": str(source.get("tag", "")),
            }
            for index, source in enumerate(input_output_state.get("inputData") or [])
            if isinstance(source, Mapping) and source.get("tag")
        ]

    @staticmethod
    def transform_outputs(
        input_output_state: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Normalize enabled outputs without renumbering their device index."""
        return [
            {
                "index": int(output.get("index", index)),
                "title": str(
                    output.get("name") or output.get("title") or output.get("tag")
                ),
                "tag": str(output.get("tag", "")),
            }
            for index, output in enumerate(input_output_state.get("outputData") or [])
            if isinstance(output, Mapping)
            and output.get("tag")
            and bool(output.get("enable", True))
        ]

    @staticmethod
    def transform_selectable_sources(
        input_output_state: Mapping[str, Any],
        favorites: list[dict[str, Any]],
        song_lists: list[dict[str, Any]],
        streaming_apps: list[dict[str, Any]],
        play_queue: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Return everything the media player can switch to by name.

        Dashboards and scripts address Eversolo stations and favorites through
        `media_player.select_source`, the way the Sonos and HEOS integrations
        let you select their favorites, so hardware inputs, the play queue,
        device favorites, local playlists, and installed music apps share one
        list. An input keeps the name when another entry repeats it.

        The queue matters most on the internet-radio source: the firmware
        exposes no favorites endpoint for stations, but it does list them in
        the queue, each with a title and a stream URL.
        """
        sources: list[dict[str, Any]] = [
            {"kind": "input", "name": str(item["title"]), "item": item}
            for item in input_output_state.get("transformed_sources") or []
        ]
        sources.extend(
            {"kind": "queue", "name": name, "index": index, "item": entry}
            for index, entry in enumerate(play_queue or [])
            if (name := EversoloApiClient.library_item_name(entry))
        )
        sources.extend(
            {"kind": "favorite", "name": name, "item": favorite}
            for favorite in favorites
            if (name := EversoloApiClient.library_item_name(favorite))
        )
        sources.extend(
            {"kind": "playlist", "name": name, "item": playlist}
            for playlist in song_lists
            if (name := EversoloApiClient.library_item_name(playlist))
        )
        sources.extend(
            {"kind": "app", "name": str(app["label"]), "item": app}
            for app in streaming_apps
            if app.get("label") and app.get("packageName")
        )
        unique: dict[str, dict[str, Any]] = {}
        for source in sources:
            key = source["name"].casefold()
            if key not in unique:
                unique[key] = source
                continue
            # The internet-radio queue can hold one station twice, at
            # different bitrates; the first keeps the plain name so existing
            # dashboards still match, and the others are qualified.
            distinct = EversoloApiClient._distinct_name(
                source["name"], source["item"], unique
            )
            if distinct:
                unique[distinct.casefold()] = {**source, "name": distinct}
        return list(unique.values())

    @staticmethod
    def _distinct_name(
        name: str, item: Mapping[str, Any], taken: Mapping[str, Any]
    ) -> str | None:
        """Qualify a repeated name with its bitrate, else with a counter."""
        candidates = []
        bitrate = item.get("bitrate")
        if isinstance(bitrate, (int, float)) and bitrate > 0:
            candidates.append(f"{name} ({int(bitrate) // 1000} kbps)")
        candidates.extend(f"{name} ({position})" for position in range(2, 10))
        return next(
            (
                candidate
                for candidate in candidates
                if candidate.casefold() not in taken
            ),
            None,
        )

    @staticmethod
    def match_source(
        sources: list[dict[str, Any]], requested: str
    ) -> dict[str, Any] | None:
        """Match a requested source name tolerantly, then fall back to tags."""
        wanted = requested.strip().casefold()
        for source in sources:
            if source["name"] == requested:
                return source
        for source in sources:
            if source["name"].strip().casefold() == wanted:
                return source
        return next(
            (
                source
                for source in sources
                if source["kind"] == "input"
                and str(source["item"].get("tag")).casefold() == wanted
            ),
            None,
        )

    @staticmethod
    def library_item_name(item: Mapping[str, Any]) -> str | None:
        """Return the plain name a dashboard would use for a library item.

        Playlists arrive wrapped, as {"count": 0, "obj": {"name": ...}}, so the
        wrapper is unwrapped before looking for a name.
        """
        nested = item.get("obj")
        if isinstance(nested, Mapping):
            item = {**nested, **{k: v for k, v in item.items() if k != "obj"}}
        for key in ("title", "name", "songName", "musicName"):
            value = item.get(key)
            if value:
                return str(value)
        return None

    @staticmethod
    def library_item_id(item: Mapping[str, Any]) -> Any:
        """Return a library item's identifier, wrapped or not."""
        nested = item.get("obj") if isinstance(item.get("obj"), Mapping) else {}
        for source in (item, nested):
            for key in ("id", "songListId"):
                value = source.get(key)
                if value is not None:
                    return value
        return None

    async def async_get_input_output_state(self) -> dict[str, Any]:
        """Return inputs, outputs, and the current selections."""
        result = await self._request_json("/ZidooMusicControl/v2/getInputAndOutputList")
        result["transformed_sources"] = self.transform_sources(result)
        result["transformed_outputs"] = self.transform_outputs(result)
        return result

    @staticmethod
    def has_live_metadata(playback: Mapping[str, Any]) -> bool:
        """Return whether the live audio block names what is playing."""
        info = playback.get("everSoloPlayInfo") or {}
        audio = info.get("everSoloPlayAudioInfo") or {}
        return playback.get("playType") in LIVE_PLAY_TYPES and bool(
            audio.get("songName")
        )

    @property
    def allowed_volume_db(self) -> float:
        """Return the highest volume currently allowed on the analog outputs."""
        return XLR_UNLOCKED_VOLUME_DB if self.volume_unlocked else XLR_MAX_VOLUME_DB

    def volume_cap(self, playback: Mapping[str, Any]) -> int | None:
        """Return the highest raw volume allowed on the active output, if any."""
        volume = playback.get("volumeData") or {}
        maximum = volume.get("maxVolume")
        if not str(volume.get("volumeTag", "")).startswith("XLR") or not isinstance(
            maximum, int
        ):
            return None
        return max(0, maximum + round(self.allowed_volume_db * VOLUME_UNITS_PER_DB))

    @staticmethod
    def volume_step_units(settings: Mapping[str, Mapping[str, Any]]) -> int:
        """Return how many raw units one volume key press moves."""
        for setting in settings.values():
            if str(setting.get("set_path", "")).endswith("/setStupVolume"):
                for option in setting.get("options") or []:
                    decibels = _decibels(option["title"])
                    if option["index"] == setting.get("current") and decibels:
                        return round(abs(decibels) * VOLUME_UNITS_PER_DB)
        return DEFAULT_STEP_UNITS

    @staticmethod
    def _setting_command(
        url: Any, verb: str, template: str = ""
    ) -> tuple[str, dict[str, str]] | None:
        """Return a device-advertised settings command, only if it is expected.

        The paths come from the device, so nothing outside the settings, with
        another verb, an unexpected query or a factory reset is ever requested.
        `template` is "" for a read, "index=" or "switch=" for a write that
        may carry fixed parameters first, or a full query template.
        """
        if not isinstance(url, str):
            return None
        path, _, query = url.partition("?")
        if (
            not path.startswith(SETTINGS_ROOT)
            or ".." in path
            or "reset" in path.casefold()
            or not path.rsplit("/", 1)[-1].startswith(verb)
        ):
            return None
        fixed: dict[str, str] = {}
        if template in ("index=", "switch="):
            *pairs, last = query.split("&")
            if last != template:
                return None
            for pair in pairs:
                name, _, value = pair.partition("=")
                if not name or not value or "%" in value:
                    return None
                fixed[name] = value
        elif query != template:
            return None
        return path, fixed

    @staticmethod
    def _select_setting(
        title: str,
        response: Mapping[str, Any],
        set_path: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Normalize a device option list, keeping every title distinct."""
        options: list[dict[str, Any]] = []
        titles: set[str] = set()
        for option in response.get("data") or []:
            if not (
                isinstance(option, Mapping)
                and isinstance(option.get("index"), int)
                and option.get("title")
            ):
                continue
            name = str(option["title"])
            if name in titles:
                name = f"{name} ({option['index']})"
            titles.add(name)
            options.append({"index": option["index"], "title": name})
        if not options:
            return None
        return {
            "kind": "select",
            "title": title,
            "set_path": set_path,
            "params": dict(params),
            "options": options,
            "current": response.get("currentIndex"),
        }

    @staticmethod
    def _slider_setting(
        title: str,
        slider: Mapping[str, Any],
        set_path: str,
        params: Mapping[str, Any],
        unit: str | None,
    ) -> dict[str, Any] | None:
        """Normalize a device slider.

        The command takes the slider position (0..maxProgress), while the
        device labels both ends in the displayed unit.
        """
        ends = [
            re.match(r"\s*(-?\d+(?:\.\d+)?)", str(slider.get(key)))
            for key in ("startTitle", "endTitle")
        ]
        position = slider.get("currentProgress")
        positions = slider.get("maxProgress")
        if not all(ends) or not isinstance(position, int) or not positions:
            return None
        low, high = (float(end.group(1)) for end in ends if end)
        return {
            "kind": "number",
            "title": title,
            "set_path": set_path,
            "params": dict(params),
            "param": "index",
            "current": position,
            "min": low,
            "max": high,
            "offset": low,
            "scale": (high - low) / positions,
            "unit": unit,
        }

    @classmethod
    def _slider_settings(cls, item: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        """Return the sliders one menu item holds, keyed by key suffix."""
        title = str(item.get("title") or item["tag"])
        url = item.get("url")
        found: dict[str, dict[str, Any]] = {}
        if command := cls._setting_command(url, "set", SLIDER_QUERY):
            path, fixed = command
            label = str(item.get("currentTitle") or item.get("startTitle") or "")
            unit = next((u for u in ("dB", "ms", "Hz") if label.endswith(u)), None)
            if setting := cls._slider_setting(title, item, path, fixed, unit):
                found[""] = setting
        elif command := cls._setting_command(url, "set", TYPED_SLIDER_QUERY):
            for field, kind, suffix, label, unit in TYPED_SLIDERS:
                if not isinstance(slider := item.get(field), Mapping):
                    continue
                if setting := cls._slider_setting(
                    f"{title} {label}".strip(),
                    slider,
                    command[0],
                    {"type": kind},
                    unit,
                ):
                    found[suffix] = setting
        elif command := cls._setting_command(url, "set", DELAY_QUERY):
            names = ("unit", "mainDistance", "subDistance")
            params = {name: item.get(name) for name in names}
            # Only unit 0, centimetres, has been observed.
            if params["unit"] != 0 or not all(
                isinstance(value, int) for value in params.values()
            ):
                return found
            for suffix, param, text in (
                ("main", "mainDistance", "mainDelayStr"),
                ("sub", "subDistance", "subDelayStr"),
            ):
                speaker = re.split("[:：]", str(item.get(text) or param))[0]
                found[suffix] = {
                    "kind": "number",
                    "title": f"{title} - {speaker}",
                    "set_path": command[0],
                    "params": {**params, "type": 0},
                    "param": param,
                    "current": params[param],
                    "min": 0.0,
                    "max": float(MAX_DISTANCE_CM),
                    "offset": 0.0,
                    "scale": 1.0,
                    "unit": "cm",
                }
        return found

    @staticmethod
    def _volume_guard(setting: Mapping[str, Any]) -> str | None:
        """Return which volume protection applies to a setting, if any.

        Matched on the command rather than the title or tag, for the analog
        outputs only: they may feed a power amplifier.
        """
        command = str(setting.get("set_path", "")).rsplit("/", 1)[-1].casefold()
        if "passthrough" in command:
            return "passthrough"
        if "maxvolumelimit" in command and "digital" not in str(
            setting.get("params", {}).get("tag", "")
        ):
            return "limit"
        if command == "setanalogbootvolume":
            return "boot"
        return None

    async def _async_read_menu(self, path: str) -> dict[str, Any] | None:
        """Read a menu or an option list, or nothing when the model lacks it."""
        try:
            return await self._request_json(path)
        except (
            EversoloApiClientResponseError,
            EversoloApiClientUnsupportedError,
        ) as err:
            LOGGER.debug("No settings at %s: %s", path, err)
            return None

    async def _async_add_menu_item(
        self,
        settings: dict[str, dict[str, Any]],
        item: Any,
        parent: str | None,
        visited: set[str],
        depth: int,
    ) -> None:
        """Turn one menu item into settings, walking into its submenu."""
        if not isinstance(item, Mapping) or not item.get("tag"):
            return
        tag = str(item["tag"]).removeprefix("SettingsItem").removeprefix("Tag")
        if tag in SKIPPED_TAGS:
            return
        title = str(item.get("title") or tag)
        url = item.get("url")
        found: dict[str, dict[str, Any]] = {}

        if command := self._setting_command(url, "set", "switch="):
            if isinstance(item.get("switchStatus"), bool):
                found[""] = {
                    "kind": "switch",
                    "title": title,
                    "set_path": command[0],
                    "params": command[1],
                    "current": item["switchStatus"],
                }
        elif sliders := self._slider_settings(item):
            found = sliders
        elif command := self._setting_command(url, "get"):
            if command[0] in visited or depth >= MAX_MENU_DEPTH:
                return
            visited.add(command[0])
            response = await self._async_read_menu(command[0])
            if response is None:
                return
            if isinstance(response.get("items"), list):
                for child in response["items"]:
                    await self._async_add_menu_item(
                        settings, child, title, visited, depth + 1
                    )
                return
            if setter := self._setting_command(response.get("url"), "set", "index="):
                if setting := self._select_setting(title, response, *setter):
                    found[""] = setting

        for suffix, setting in found.items():
            leaf = setting["set_path"].rsplit("/", 1)[-1]
            key = "_".join(filter(None, (tag, leaf, suffix)))
            name = setting["title"]
            if parent:
                name = f"{parent} - {name}"
            if any(other["name"] == name for other in settings.values()):
                name = f"{name} ({tag})"
            setting = {**setting, "name": name}
            setting["guard"] = self._volume_guard(setting)
            settings[key] = setting

    async def async_get_audio_settings(self) -> dict[str, dict[str, Any]]:
        """Return every setting the device describes about itself."""
        tree = await self._request_json(SETTINGS_TREE)
        settings: dict[str, dict[str, Any]] = {}
        visited: set[str] = set()
        for section in tree.get("settings") or []:
            for item in section.get("items") or []:
                await self._async_add_menu_item(settings, item, None, visited, 0)
        for parent, path in EXTRA_MENUS:
            if path in visited:
                continue
            visited.add(path)
            response = await self._async_read_menu(path) or {}
            for item in response.get("items") or []:
                await self._async_add_menu_item(settings, item, parent, visited, 1)
        return settings

    def allowed_options(self, setting: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Return the list entries that may be chosen."""
        options = list(setting.get("options") or [])
        if setting.get("guard") != "boot":
            return options
        # A start-up volume must stay safe after the volume is locked again.
        # Entries without a level, such as "Default", are unknown and refused.
        return [
            option
            for option in options
            if (level := _decibels(option["title"])) is not None
            and level <= XLR_BOOT_VOLUME_DB
        ]

    def allowed_maximum(self, setting: Mapping[str, Any]) -> float:
        """Return the highest value a slider may take."""
        if setting.get("guard") == "limit":
            return min(setting["max"], self.allowed_volume_db)
        return setting["max"]

    async def async_set_audio_option(
        self, setting: Mapping[str, Any], index: int
    ) -> None:
        """Choose an entry of a device option list."""
        if index not in [option["index"] for option in self.allowed_options(setting)]:
            raise EversoloVolumeBlockedError(
                f"Option {index} of {setting.get('title')} is not allowed"
            )
        await self._request_bytes(
            setting["set_path"], {**setting.get("params", {}), "index": index}
        )

    async def async_set_audio_number(
        self, setting: Mapping[str, Any], value: float
    ) -> None:
        """Move a slider to a value given in its displayed unit."""
        value = max(setting["min"], min(self.allowed_maximum(setting), value))
        raw = round((value - setting["offset"]) / setting["scale"])
        await self._request_bytes(
            setting["set_path"], {**setting["params"], setting["param"]: raw}
        )

    async def async_set_audio_switch(
        self, setting: Mapping[str, Any], enabled: bool
    ) -> None:
        """Turn a device switch on or off."""
        if enabled and setting.get("guard") == "passthrough":
            raise EversoloVolumeBlockedError(
                "Volume passthrough outputs at full level and is blocked"
            )
        # The DMP-A6 answers 805 to "true"/"false" and accepts only 1/0.
        await self._request_bytes(
            setting["set_path"],
            {**setting.get("params", {}), "switch": int(enabled)},
        )

    async def async_enforce_volume_settings(
        self, settings: Mapping[str, Mapping[str, Any]]
    ) -> bool:
        """Undo volume settings raised past what is allowed, say from the screen.

        Return whether anything was changed.
        """
        changed = False
        for setting in settings.values():
            guard = setting.get("guard")
            if guard == "passthrough" and setting.get("current"):
                LOGGER.warning("Turning Eversolo volume passthrough off")
                await self.async_set_audio_switch(setting, False)
            elif guard == "limit" and (
                setting["offset"] + setting["current"] * setting["scale"]
                > self.allowed_volume_db
            ):
                LOGGER.warning(
                    "Lowering the Eversolo volume limit to %s dB",
                    self.allowed_volume_db,
                )
                await self.async_set_audio_number(setting, self.allowed_volume_db)
            elif (
                guard == "boot"
                and (
                    level := next(
                        (
                            _decibels(option["title"])
                            for option in setting["options"]
                            if option["index"] == setting.get("current")
                        ),
                        None,
                    )
                )
                is not None
                and level > XLR_BOOT_VOLUME_DB
            ):
                safest = max(
                    self.allowed_options(setting),
                    key=lambda option: _decibels(option["title"]),
                    default=None,
                )
                if safest is None:
                    continue
                LOGGER.warning(
                    "Lowering the Eversolo start-up volume to %s", safest["title"]
                )
                await self.async_set_audio_option(setting, safest["index"])
            else:
                continue
            changed = True
        return changed

    async def async_get_vu_mode_state(self) -> dict[str, Any]:
        """Return the available VU display modes."""
        return await self._request_json("/SystemSettings/displaySettings/getVUModeList")

    async def async_get_spectrum_state(self) -> dict[str, Any]:
        """Return the available spectrum display modes."""
        return await self._request_json(
            "/SystemSettings/displaySettings/getSpPlayModeList"
        )

    async def async_get_power_options(self) -> dict[str, Any]:
        """Return power actions supported by the device."""
        return await self._request_json("/ZidooMusicControl/v2/getPowerOption")

    @staticmethod
    def extract_is_screen_on(power_options: Mapping[str, Any]) -> bool | None:
        """Infer screen state from the action exposed by current firmware."""
        screen_option = next(
            (
                item
                for item in power_options.get("data") or []
                if isinstance(item, Mapping) and item.get("tag") == "screen"
            ),
            None,
        )
        if not screen_option:
            return None

        for key in ("isOn", "isOpen", "enabled", "checked"):
            if key in screen_option:
                return bool(screen_option[key])

        action_name = str(screen_option.get("name", "")).casefold()
        turn_off_labels = (
            "screen off",
            "turn off screen",
            "bildschirm aus",
            "éteindre l'écran",
            "ecran éteint",
            "tela desligada",
            "关闭屏幕",
            "關閉螢幕",
            "画面をオフ",
        )
        if any(label in action_name for label in turn_off_labels):
            return True
        return None

    async def async_get_display_brightness(self) -> int | None:
        """Return display brightness in Home Assistant's 0..255 range."""
        result = await self._request_json(
            "/SystemSettings/displaySettings/getScreenBrightness"
        )
        value = result.get("currentValue")
        return None if value is None else round(int(value) * (255 / 115))

    async def async_set_display_brightness(self, value: int) -> None:
        """Set display brightness from Home Assistant's 0..255 range."""
        brightness = round(max(0, min(255, value)) * (115 / 255))
        await self._request_bytes(
            "/SystemSettings/displaySettings/setScreenBrightness",
            {"index": brightness},
        )

    async def async_get_knob_brightness(self) -> int | None:
        """Return knob brightness in the 0..255 range."""
        result = await self._request_json(
            "/SystemSettings/displaySettings/getKnobBrightness"
        )
        value = result.get("currentValue")
        return None if value is None else max(0, min(255, int(value)))

    async def async_set_knob_brightness(self, value: int) -> None:
        """Set knob brightness."""
        await self._request_bytes(
            "/SystemSettings/displaySettings/setKnobBrightness",
            {"index": max(0, min(255, value))},
        )

    async def async_trigger_reboot(self) -> None:
        """Reboot the device."""
        await self.async_set_power_option("reboot")

    async def async_trigger_power_off(self) -> None:
        """Power off the device."""
        await self.async_set_power_option("poweroff")

    async def async_trigger_standby(self) -> None:
        """Put the device in standby."""
        await self.async_set_power_option("standby")

    async def async_set_power_option(self, tag: str) -> None:
        """Run a device power action by tag."""
        await self._request_bytes("/ZidooMusicControl/v2/setPowerOption", {"tag": tag})

    async def async_trigger_toggle_screen(self) -> None:
        """Toggle the screen."""
        await self.async_set_power_option("screen")

    async def async_trigger_turn_screen_on(self) -> None:
        """Turn the screen on."""
        await self.async_send_key("Key.Screen.ON")

    async def async_trigger_turn_screen_off(self) -> None:
        """Turn the screen off."""
        await self.async_send_key("Key.Screen.OFF")

    async def async_send_key(self, key: str) -> None:
        """Send a documented remote-control key."""
        await self._request_bytes(
            "/ZidooControlCenter/RemoteControl/sendkey", {"key": key}
        )

    async def async_trigger_cycle_screen_mode(
        self, should_show_spectrum: bool = False
    ) -> None:
        """Cycle the front-panel visualization mode."""
        await self._request_bytes(
            "/ZidooMusicControl/v2/changVUDisplay",
            {"openType": int(should_show_spectrum)},
        )

    async def async_select_vu_mode_option(self, index: int, _tag: str) -> None:
        """Select a VU meter style."""
        await self._request_bytes(
            "/SystemSettings/displaySettings/setVUMode", {"index": index}
        )

    async def async_select_spectrum_mode_option(self, index: int, _tag: str) -> None:
        """Select a spectrum style."""
        await self._request_bytes(
            "/SystemSettings/displaySettings/setSpPlayModeList", {"index": index}
        )

    async def async_has_knob_color(self) -> bool:
        """Return whether knob color control is advertised by the device."""
        try:
            result = await self._request_json(
                "/SystemSettings/displaySettings/getKnobSettingOption"
            )
        except EversoloApiClientUnsupportedError:
            return False
        return any(
            isinstance(item, Mapping)
            and item.get("tag") == "SettingsItemTagKnobLightColorList"
            for item in result.get("items") or []
        )

    async def async_get_knob_color_state(self) -> dict[str, Any]:
        """Return knob colors and the current selection."""
        result = await self._request_json(
            "/SystemSettings/displaySettings/getKnobLightColorList"
        )
        if "data" not in result and isinstance(result.get("items"), list):
            result["data"] = result["items"]
        return result

    async def async_select_knob_color_option(self, index: int, _tag: str) -> None:
        """Select the knob light color."""
        await self._request_bytes(
            "/SystemSettings/displaySettings/setKnobLightColor", {"index": index}
        )

    async def async_set_mute(self, mute: bool) -> None:
        """Set mute state."""
        await self._request_bytes(
            "/ZidooMusicControl/v2/setMuteVolume", {"isMute": int(mute)}
        )

    async def async_mute(self) -> None:
        """Mute output."""
        await self.async_set_mute(True)

    async def async_unmute(self) -> None:
        """Unmute output."""
        await self.async_set_mute(False)

    async def async_volume_down(self) -> None:
        """Decrease volume by one hardware step."""
        await self.async_send_key("Key.VolumeDown")

    async def async_volume_up(self) -> None:
        """Increase volume by one hardware step."""
        await self.async_send_key("Key.VolumeUp")

    async def async_toggle_play_pause(self) -> None:
        """Toggle play/pause."""
        await self._request_bytes("/ZidooMusicControl/v2/playOrPause")

    async def async_previous_title(self) -> None:
        """Play the previous queue item."""
        await self._request_bytes("/ZidooMusicControl/v2/playLast")

    async def async_next_title(self) -> None:
        """Play the next queue item."""
        await self._request_bytes("/ZidooMusicControl/v2/playNext")

    async def async_seek_time(self, time_ms: int) -> None:
        """Seek to a position in milliseconds."""
        await self._request_bytes(
            "/ZidooMusicControl/v2/seekTo", {"time": max(0, time_ms)}
        )

    async def async_set_volume(self, volume: int) -> None:
        """Set the device volume."""
        await self._request_bytes(
            "/ZidooMusicControl/v2/setDevicesVolume", {"volume": max(0, volume)}
        )

    async def async_set_input(self, index: int, tag: str) -> None:
        """Set an input using values returned by the device."""
        await self._request_bytes(
            "/ZidooMusicControl/v2/setInputList", {"tag": tag, "index": index}
        )

    async def async_set_output(self, index: int, tag: str) -> None:
        """Set an output using values returned by the device."""
        await self._request_bytes(
            "/ZidooMusicControl/v2/setOutInputList", {"tag": tag, "index": index}
        )

    async def async_set_loop_mode(self, mode: int) -> None:
        """Set repeat/shuffle mode."""
        # Any other parameter name is accepted but sets the mode to 0.
        await self._request_bytes("/ZidooMusicControl/v2/setLoopMode", {"loop": mode})

    async def async_get_device_model(self) -> dict[str, Any]:
        """Fetch device identity and feature flags across firmware variants."""
        last_error: EversoloApiClientError | None = None
        for path in (
            "/ZidooControlCenter/connect",
            "/ZidooControlCenter/getModel",
            "/ControlCenter/getModel",
        ):
            try:
                return await self._request_json(path)
            except (
                EversoloApiClientResponseError,
                EversoloApiClientUnsupportedError,
            ) as err:
                last_error = err
        raise last_error or EversoloApiClientResponseError(
            "No device information endpoint succeeded"
        )

    async def async_get_play_queue(self) -> list[dict[str, Any]]:
        """Return the current play queue."""
        return await self._request_library_items("getPlayQueue")

    async def async_play_queue_item(self, index: int) -> None:
        """Play a queue item by index."""
        await self._request_library_bytes("playQueueMusic", {"index": index})

    async def async_get_favorites(
        self, count: int = FAVORITES_COUNT
    ) -> list[dict[str, Any]]:
        """Return the device favorites exposed by the music library."""
        return await self._request_library_items(
            "getFavorites",
            {"start": 0, "count": count, "sort": 0},
        )

    async def async_get_source_favorites(self) -> list[dict[str, Any]]:
        """Return the favorites slice that is cheap enough to poll."""
        return await self.async_get_favorites(SOURCE_FAVORITES_COUNT)

    async def async_get_song_lists(self) -> list[dict[str, Any]]:
        """Return local playlists."""
        return await self._request_library_items("getSongLists")

    async def async_get_song_list_musics(
        self, playlist_id: str | int
    ) -> list[dict[str, Any]]:
        """Return tracks in a local playlist."""
        return await self._request_library_items(
            "getSongListMusics",
            {"id": playlist_id, "start": 0, "count": 500, "sort": 0},
        )

    async def async_search_music(self, query: str) -> list[dict[str, Any]]:
        """Search the local music library."""
        return await self._request_library_items(
            "searchMusicV2",
            {"key": query, "start": 0, "count": 100},
        )

    async def async_get_streaming_apps(self) -> list[dict[str, Any]]:
        """Return installed music applications across firmware generations."""
        results = await asyncio.gather(
            self._request_items(
                "/ZidooMusicControl/v2/getStreamMediaAppList",
                {"start": 0, "count": 100, "showMusicApp": "true", "sort": 4},
            ),
            self._request_items("/ControlCenter/Apps/getApps"),
            self._request_items("/ZidooControlCenter/Apps/getApps"),
            return_exceptions=True,
        )
        normalized: dict[str, dict[str, Any]] = {}
        errors: list[EversoloApiClientError] = []
        for source_index, result in enumerate(results):
            if isinstance(result, EversoloApiClientError):
                errors.append(result)
                continue
            if isinstance(result, Exception):
                raise result
            for app in result:
                package_name = str(
                    app.get("packageName")
                    or app.get("package")
                    or app.get("package_name")
                    or ""
                )
                label = str(
                    app.get("label")
                    or app.get("title")
                    or app.get("appName")
                    or app.get("name")
                    or package_name
                )
                if not package_name or not label or app.get("isCanOpen") is False:
                    continue
                searchable = f"{label} {package_name}".casefold()
                is_streaming_result = source_index == 0
                is_favorites = package_name == FAVORITES_APP_PACKAGE
                is_music_app = package_name.casefold() in APP_FRIENDLY_NAMES or any(
                    hint in searchable for hint in MUSIC_APP_HINTS
                )
                if not (is_streaming_result or is_favorites or is_music_app):
                    continue
                label = self._friendly_app_label(label, package_name)
                normalized[package_name] = {
                    **normalized.get(package_name, {}),
                    **app,
                    "label": label,
                    "packageName": package_name,
                    "isFavorites": is_favorites,
                }

        if not normalized and len(errors) == len(results):
            raise errors[0]
        return sorted(
            normalized.values(),
            key=lambda app: (
                not bool(app.get("isFavorites")),
                str(app["label"]).casefold(),
            ),
        )

    @staticmethod
    def _friendly_app_label(label: str, package_name: str) -> str:
        """Replace raw Android package identifiers with readable app names."""
        mapped = APP_FRIENDLY_NAMES.get(package_name.casefold())
        if mapped:
            return mapped
        if label.casefold() != package_name.casefold() and "." not in label:
            return label
        useful_parts = [
            part
            for part in package_name.split(".")
            if part.casefold()
            not in {"android", "app", "application", "com", "music", "net"}
        ]
        return (
            (useful_parts[-1] if useful_parts else package_name)
            .replace("_", " ")
            .title()
        )

    async def async_open_app(self, package_name: str) -> None:
        """Open an installed application on the Eversolo display."""
        last_error: EversoloApiClientError | None = None
        opened = False
        for path in (
            "/ZidooControlCenter/Apps/openApp",
            "/ControlCenter/Apps/openApp",
        ):
            try:
                await self._request_bytes(path, {"packageName": package_name})
                opened = True
            except EversoloApiClientError as err:
                last_error = err
        if opened:
            return
        raise last_error or EversoloApiClientResponseError(
            "No application-launch endpoint succeeded"
        )

    async def async_play_library_item(
        self,
        item: Mapping[str, Any],
        *,
        context_id: str | int | None = None,
        track_index: int = 0,
    ) -> None:
        """Play a local-library item using identifiers returned by the device."""
        music_id = item.get("musicId", item.get("id"))
        if music_id is None:
            raise EversoloApiClientResponseError("Library item has no music identifier")
        item_type = int(item.get("musicType", item.get("type", 1)))
        await self._request_library_bytes(
            "playMusic",
            {
                "type": int(item.get("type", item_type)),
                "id": context_id if context_id is not None else music_id,
                "musicId": music_id,
                "musicType": item_type,
                "trackIndex": track_index,
                "sort": 0,
            },
        )

    def create_image_url_by_song_id(self, song_id: str | int) -> str:
        """Create a local album-art URL for an internal-library track."""
        return str(
            self._url("/ZidooMusicControl/v2/getImage").with_query(
                {"id": song_id, "target": 16}
            )
        )

    def create_image_url_by_path(self, path: str) -> str:
        """Create a local image URL from a device-provided path."""
        base = URL.build(scheme="http", host=self._host, port=self._port)
        return str(base.join(URL(path)))

    async def async_get_app_icon(
        self, package_name: str
    ) -> tuple[bytes | None, str | None]:
        """Fetch an installed application's icon across firmware variants."""
        last_error: EversoloApiClientError | None = None
        for path in (
            "/ControlCenter/Apps/getAppIcon",
            "/ZidooControlCenter/Apps/getAppIcon",
        ):
            try:
                return await self._request_raw(
                    self._url(path), {"packageName": package_name}
                )
            except EversoloApiClientError as err:
                last_error = err
        raise last_error or EversoloApiClientResponseError(
            "No application-icon endpoint succeeded"
        )

    async def async_get_image(self, url: str) -> tuple[bytes | None, str | None]:
        """Fetch a device-hosted image for Home Assistant's artwork proxy."""
        parsed = URL(url)
        expected = URL.build(scheme="http", host=self._host, port=self._port)
        if parsed.host != expected.host or parsed.port != expected.port:
            raise EversoloApiClientResponseError("Refusing to fetch a non-device URL")
        data, content_type = await self._request_raw(parsed)
        return data, content_type

    @staticmethod
    def _extract_items(
        response: Mapping[str, Any] | list[Any],
    ) -> list[dict[str, Any]]:
        """Extract collection items from firmware-specific response wrappers."""
        if isinstance(response, list):
            return [dict(item) for item in response if isinstance(item, Mapping)]
        for key in (
            "array",
            "items",
            "musics",
            "apps",
            "appList",
            "appData",
            "data",
            "list",
            "result",
        ):
            value = response.get(key)
            if isinstance(value, list):
                return [dict(item) for item in value if isinstance(item, Mapping)]
            if isinstance(value, Mapping):
                nested = EversoloApiClient._extract_items(value)
                if nested:
                    return nested
        return []

    async def _request_items(
        self, path: str, params: Mapping[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Return collection items from an object wrapper or a root JSON array."""
        return self._extract_items(await self._request_json_value(path, params))

    async def _request_library_items(
        self, endpoint: str, params: Mapping[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Return library items from whichever music prefix this firmware serves."""
        return self._extract_items(
            await self._request_library(self._request_json_value, endpoint, params)
        )

    async def _request_library_bytes(
        self, endpoint: str, params: Mapping[str, Any] | None = None
    ) -> bytes:
        """Run a library command on whichever music prefix this firmware serves."""
        return await self._request_library(self._request_bytes, endpoint, params)

    async def _request_library[T](
        self,
        request: Callable[[str, Mapping[str, Any] | None], Awaitable[T]],
        endpoint: str,
        params: Mapping[str, Any] | None,
    ) -> T:
        """Call a music-library endpoint, remembering the prefix that answers."""
        prefixes = (self._library_prefix,) if self._library_prefix else LIBRARY_PREFIXES
        last_error: EversoloApiClientError | None = None
        for prefix in prefixes:
            try:
                result = await request(f"{prefix}/{endpoint}", params)
            except EversoloApiClientUnsupportedError as err:
                last_error = err
                continue
            self._library_prefix = prefix
            return result
        raise last_error or EversoloApiClientUnsupportedError(
            f"No music-library endpoint answered for {endpoint}"
        )

    async def _request_json(
        self, path: str, params: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run a GET request and validate its JSON object response."""
        decoded = await self._request_json_value(path, params)
        if not isinstance(decoded, dict):
            raise EversoloApiClientResponseError(
                f"Device returned a non-object response for {path}"
            )
        return decoded

    async def _request_json_value(
        self, path: str, params: Mapping[str, Any] | None = None
    ) -> dict[str, Any] | list[Any]:
        """Run a GET request and accept firmware JSON objects or arrays."""
        raw, _content_type = await self._request_raw(self._url(path), params)
        try:
            decoded = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            raise EversoloApiClientResponseError(
                f"Device returned invalid JSON for {path}"
            ) from err
        if not isinstance(decoded, (dict, list)):
            raise EversoloApiClientResponseError(
                f"Device returned an unsupported JSON response for {path}"
            )
        if isinstance(decoded, dict):
            self._raise_for_device_status(decoded)
        return decoded

    async def _request_bytes(
        self, path: str, params: Mapping[str, Any] | None = None
    ) -> bytes:
        """Run a GET command and return its raw response."""
        raw, content_type = await self._request_raw(self._url(path), params)
        if (content_type and "json" in content_type) or raw.lstrip().startswith(b"{"):
            try:
                decoded = json.loads(raw)
            except UnicodeDecodeError:
                return raw
            except json.JSONDecodeError:
                return raw
            if isinstance(decoded, dict):
                self._raise_for_device_status(decoded)
        return raw

    async def _request_raw(
        self, url: URL, params: Mapping[str, Any] | None = None
    ) -> tuple[bytes, str | None]:
        """Run a bounded, timed local HTTP GET request."""
        try:
            async with (
                self._request_semaphore,
                self._session.get(url, params=params, timeout=API_TIMEOUT) as response,
            ):
                if response.status in (401, 403):
                    raise EversoloApiClientAuthenticationError(
                        "Device rejected authentication"
                    )
                if response.status in (404, 405, 501):
                    raise EversoloApiClientUnsupportedError(
                        f"Endpoint {url.path} is unsupported by this firmware "
                        f"(HTTP {response.status})"
                    )
                response.raise_for_status()
                return await response.read(), response.content_type
        except EversoloApiClientError:
            raise
        except TimeoutError as err:
            raise EversoloApiClientCommunicationError(
                f"Timed out contacting {self._host}:{self._port}"
            ) from err
        except (aiohttp.ClientError, socket.gaierror) as err:
            raise EversoloApiClientCommunicationError(
                f"Could not contact {self._host}:{self._port}"
            ) from err

    @staticmethod
    def _raise_for_device_status(response: Mapping[str, Any]) -> None:
        """Map firmware status codes to stable integration exceptions."""
        status = response.get("status")
        if status in (None, 200, "200"):
            return
        message = str(response.get("msg") or response.get("message") or "")
        try:
            code = int(status)
        except (TypeError, ValueError) as err:
            raise EversoloApiClientResponseError(
                f"Unexpected device status {status!r}"
            ) from err
        if code in (405, 804):
            raise EversoloApiClientUnsupportedError(
                f"Endpoint unsupported by this model or firmware ({code}): {message}"
            )
        if code in (401, 403):
            raise EversoloApiClientAuthenticationError(
                message or "Authentication failed"
            )
        raise EversoloApiClientResponseError(
            f"Device returned status {code}: {message or 'unknown error'}"
        )
