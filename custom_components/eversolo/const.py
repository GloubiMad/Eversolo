"""Constants for eversolo."""

from logging import Logger, getLogger

LOGGER: Logger = getLogger(__package__)

NAME = "Eversolo"
DOMAIN = "eversolo"
ATTRIBUTION = ""

DEFAULT_PORT = 9529
DEFAULT_UPDATE_INTERVAL = 2
SETTINGS_UPDATE_INTERVAL = 30
# A streamer busy decoding can miss a two-second poll; keep the last state for
# a few of them instead of flapping the entities and logging an error.
TOLERATED_FAILED_POLLS = 3
# Once a power-down was asked for, a missed poll is the device leaving rather
# than a glitch to ride out, for as long as it takes to shut down.
POWER_DOWN_SETTLE = 60

DEFAULT_POWER_BEHAVIOR = "poweroff"
POWER_BEHAVIOR_STANDBY = "standby"
POWER_BEHAVIORS = (DEFAULT_POWER_BEHAVIOR, POWER_BEHAVIOR_STANDBY)
CONF_POWER_BEHAVIOR = "power_behavior"

WOL_PORTS = (9517, 9)

# Highest volume allowed while the XLR output is in use: it may feed a power
# amplifier with no volume control of its own.
XLR_MAX_VOLUME_DB = -30.0
# Highest start-up volume: stays below the normal cap.
XLR_BOOT_VOLUME_DB = -35.0
# Reached only after a double confirmation, and never exceeded.
XLR_UNLOCKED_VOLUME_DB = -25.0
# Each confirmation must follow the previous step within this many seconds.
UNLOCK_CONFIRM_TIMEOUT = 30
# One raw volume unit is 0.5 dB and `maxVolume` is 0 dB (110 reads -45.0 dB).
VOLUME_UNITS_PER_DB = 2

CONF_NET_MAC = "net_mac"
CONF_MODEL = "model"
CONF_FIRMWARE = "firmware"
CONF_ABLE_REMOTE_BOOT = "able_remote_boot"
CONF_ABLE_REMOTE_SLEEP = "able_remote_sleep"
CONF_ABLE_REMOTE_SHUTDOWN = "able_remote_shutdown"
CONF_ABLE_REMOTE_REBOOT = "able_remote_reboot"
