"""Tuya Device API"""

from __future__ import annotations
import asyncio
import copy
import errno
import logging
import re
import time
from datetime import timedelta
from typing import Any, NamedTuple


from homeassistant.core import HomeAssistant, CALLBACK_TYPE, callback, State
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ID, CONF_DEVICES, CONF_HOST, CONF_DEVICE_ID
from homeassistant.helpers.event import async_track_time_interval, async_call_later
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
    dispatcher_send,
)

from . import relay_support
from .core.cloud_api import TuyaCloudApi
from .core.pytuya import (
    ContextualLogger,
    HEARTBEAT_INTERVAL,
    TIMEOUT_CONNECT,
    SubdeviceState,
    TuyaListener,
    TuyaProtocol,
    connect as pytuya_connect,
)
from .core.pytuya.parser import DecodeError

from .const import (
    ATTR_UPDATED_AT,
    CONF_GATEWAY_ID,
    CONF_GATEWAYS,
    CONF_LOCAL_KEY,
    CONF_NODE_ID,
    CONF_NO_CLOUD,
    CONF_PROTOCOL_VERSION,
    CONF_TUYA_IP,
    CONF_TUYA_VERSION,
    DATA_DISCOVERY,
    DOMAIN,
    DeviceConfig,
    RESTORE_STATES,
    SUPPORTED_PROTOCOL_VERSIONS,
)

_LOGGER = logging.getLogger(__name__)
DEFAULT_PROTOCOL_VERSION = "3.3"  # as in the form that reconfigures a device
RECONNECT_INTERVAL = timedelta(seconds=5)
RECONNECT_MAX_INTERVAL = timedelta(seconds=60)
RECONNECT_HUB_MAX_INTERVAL = timedelta(seconds=10)
# Seconds to wait between the immediate connect retries of one connect cycle.
CONNECT_RETRY_DELAY = 1.5
# Relay mode: ask for the gateway's key after this many connections in a row whose
# 3.4/3.5 session handshake failed. A hub already serving its maximum number of
# clients fails it too, so one failure is not enough.
HANDSHAKE_FAILURES_BEFORE_REFRESH = 3
# How long a sub-device that does not answer holds back the next one.
SUBDEVICE_CONNECT_STAGGER = 3
# Subdevice: Offline events before disconnecting the device, around 5 minutes
MIN_OFFLINE_EVENTS = 5 * 60 // HEARTBEAT_INTERVAL


def reconnect_delay(
    attempts: int, absent: bool = False, low_power: bool = False, hub: bool = False
):
    """Return the seconds to wait before reconnect attempt number `attempts` + 1.

    Tuya firmwares that accept a single local client need a few seconds to
    release a dropped socket. Hammering them every 5s keeps them refusing us
    (typically a reset right after the session-key handshake), which is what
    users see as a gateway that "needs a power cycle". Back off exponentially,
    capped at one minute. Low-power devices keep the short interval so their
    short wake window isn't missed.

    A hub connection is capped much lower: every child on the hub is down
    while it is, and a hub serves several clients, so it doesn't need the
    time to release a socket. On a Zemismart M1 reached over Wi-Fi, the
    one-minute cap turned each brief link drop into minutes of downtime
    for 53 devices.
    """
    base = RECONNECT_INTERVAL.total_seconds()
    if low_power:
        return base
    factor = 2 ** max(0, min(attempts - 1, 4))  # 1, 2, 4, 8, 16
    if absent:
        factor *= 2
    cap = RECONNECT_HUB_MAX_INTERVAL if hub else RECONNECT_MAX_INTERVAL
    return min(base * factor, cap.total_seconds())


def known_protocol_version(
    hass: HomeAssistant, entry: ConfigEntry, host: str
) -> str | None:
    """The version announced from this address, or stored for a device there."""
    from .core.helpers import find_discovered_by_ip

    discovery = hass.data[DOMAIN].get(DATA_DISCOVERY)
    found = find_discovered_by_ip(discovery.devices, host) if discovery else None
    versions = [
        (found or {}).get(CONF_TUYA_VERSION),
        *(
            device.get(CONF_PROTOCOL_VERSION)
            for device in entry.data[CONF_DEVICES].values()
            if device.get(CONF_HOST) == host
        ),
    ]
    return next(
        (str(v) for v in versions if str(v) in SUPPORTED_PROTOCOL_VERSIONS), None
    )


class HassLocalTuyaData(NamedTuple):
    """LocalTuya data stored in homeassistant data object."""

    # TuyaCloudApi, or the key broker client (same interface) in relay mode.
    cloud_data: TuyaCloudApi
    devices: dict[str, TuyaDevice]
    # Relay mode only: rate-limited gateway key refresh (relay_support).
    relay: Any = None


class TuyaDevice(TuyaListener, ContextualLogger):
    """Cache wrapper for pytuya.TuyaInterface."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry[Any],
        device_config: dict,
        fake_gateway=False,
    ):
        """Initialize the cache."""
        super().__init__()
        self.hass = hass

        self._entry = entry
        self._hass_entry: HassLocalTuyaData = hass.data[DOMAIN][entry.entry_id]
        self._device_config = DeviceConfig(device_config.copy())
        self.id = self._device_config.id
        self.local_key = self._device_config.local_key

        self._status = {}
        self._interface: TuyaProtocol = None

        # For SubDevices
        self.gateway: TuyaDevice = None
        self.sub_devices: dict[str, TuyaDevice] = {}
        self.subdevice_state = None
        self._fake_gateway = fake_gateway
        self._node_id: str = self._device_config.node_id
        self._subdevice_off_count: int = 0
        # What the gateway behind this connection supports; kept across reconnects.
        self._hub_caps: dict = {}

        # last_update_time: Sleep timer, a device that reports the status every x seconds then goes into sleep.
        self._last_update_time = time.monotonic() - 5
        self._pending_status: dict[str, dict[str, Any]] = {}

        self.is_closing = False
        # Relay mode: a failure after a working connection is worth asking about.
        self._connected_since_key_refresh = False
        self._task_connect: asyncio.Task | None = None
        self._task_reconnect: asyncio.Task | None = None
        self._task_shutdown_entities: asyncio.Task | None = None
        self._task_key_refresh: asyncio.Task | None = None
        self._handshake_failures = 0
        self._task_key_check: asyncio.Task | None = None
        self._unsub_refresh: CALLBACK_TYPE | None = None
        self._unsub_new_entity: CALLBACK_TYPE | None = None

        self._entities = []
        # The DPs the device returned to the status query of this connection.
        self._reported_dps: dict = {}

        self._default_reset_dpids: list | None = None
        dev = self._device_config
        if reset_dps := dev.reset_dps:
            # Stored as it was typed once: a mistake must not stop the whole entry.
            parts = [part.strip() for part in re.split("[,，、；;]", reset_dps)]
            self._default_reset_dpids = [
                int(part) for part in parts if re.fullmatch(r"\d{1,9}", part)
            ]

        # This has to be done in case the device type is type_0d
        self.dps_to_request = {}
        for dp in dev.dps_strings:
            self.dps_to_request[dp.split(" ")[0]] = None

        self.set_logger(_LOGGER, dev.id, dev.enable_debug, self.friendly_name)

    @property
    def entry_id(self) -> str:
        """The config entry this device belongs to."""
        return self._entry.entry_id

    @property
    def friendly_name(self):
        """Name string for log prefixes."""
        name = self._device_config.name
        return name if not self._fake_gateway else (name + "/G")

    @property
    def connected(self):
        """Return if connected to device."""
        return self._interface and self._interface.is_connected

    @property
    def is_connecting(self):
        """Return whether device is currently connecting."""
        return self._task_connect is not None

    @property
    def holds_hub_connection(self):
        """Return whether every child of a hub depends on this connection."""
        return bool(self._fake_gateway or self.sub_devices)

    @property
    def is_subdevice(self):
        """Return whether this is a subdevice or not."""
        return self._node_id and not self._fake_gateway

    @property
    def parent_gateway_id(self) -> str | None:
        """Tuya id of the gateway device this one is shown under, if any."""
        return relay_support.parent_gateway_id(self._entry.data, self.id)

    @property
    def is_sleep(self):
        """Return whether the device is sleep or not."""
        if (device_sleep := self._device_config.sleep_time) > 0:
            setattr(self, "low_power", True)
            last_update = time.monotonic() - self._last_update_time
            return last_update < device_sleep

        return False

    @property
    def is_write_only(self):
        """Return if this sub-device is BLE. We uses 0 in manual dps as mark for BLE devices.

        NOTE: this may not be the best way to detect if this device is BLE
        """
        return self.is_subdevice and "0" in self._device_config.manual_dps.split(",")

    def add_entities(self, entities):
        """Set the entities associated with this device."""
        self._entities.extend(entities)

    def reports_dp(self, dp_id: str) -> bool:
        """Return whether the device returned this DP when it connected."""
        return dp_id in self._reported_dps

    def is_dp_pending(self, dp_id: str) -> bool:
        """Return whether a command for this DP waits for the device."""
        return dp_id in map(str, self._pending_status)

    async def async_connect(self, _now=None) -> None:
        """Connect to device if not already connected."""
        if self.is_closing or self.is_connecting:
            return

        if self.connected:
            return self._dispatch_status()

        self._task_connect = asyncio.create_task(self._make_connection())
        if not self.is_sleep:
            await self._task_connect

    async def _connect_subdevices(self):
        """Gateway: connect to sub-devices one by one.

        A sub-device that answers is finished before the next one starts. One
        that does not (switched off at the wall) takes 25s to give up, and in
        relay mode may then wait for the key service: it only holds the next one
        back for SUBDEVICE_CONNECT_STAGGER seconds.
        """
        if not self.sub_devices:
            return

        interface = self._interface
        connecting: list[asyncio.Task] = []
        for subdevice in list(self.sub_devices.values()):
            if not self.connected or self.is_closing:
                break
            connecting.append(asyncio.create_task(subdevice.async_connect()))
            await asyncio.wait(connecting[-1:], timeout=SUBDEVICE_CONNECT_STAGGER)

        for result in await asyncio.gather(*connecting, return_exceptions=True):
            if isinstance(result, Exception):
                self.warning(f"Failed to connect a sub-device: {result}")

        # Every sub-device has been asked by now.
        if (
            self._interface is interface
            and getattr(interface, "key_in_doubt", False) is True
        ):
            self._start_key_check(interface)

        await self._ask_refused_subdevices_plainly(interface)

    async def _ask_refused_subdevices_plainly(self, interface):
        """Last resort for a 3.3 hub that gave no sub-device's state by DP id.

        No query starts while a sub-device is still connecting, so none is held up
        and what the others got by DP id is known. One query at a time, once per
        sub-device, only those the hub refused (see TuyaProtocol.may_ask_plainly).
        If one stays unanswered, the connection drops meanwhile, or nobody has a
        state, the hub is not asked this way again until the entry is reloaded.
        """
        caps = self._hub_caps
        if caps.get("plain_query") is False:
            return
        found = False
        for cid, subdevice in list(self.sub_devices.items()):
            # async_connect() does not wait for a sub-device with a sleep time.
            while connecting := [
                task
                for kid in self.sub_devices.values()
                if (task := kid._task_connect) and not task.done()
            ]:
                await asyncio.wait(connecting)
            if self._interface is not interface or self.is_closing:
                return
            if (
                subdevice._interface is not interface
                or subdevice.is_write_only
                or getattr(interface, "may_ask_plainly", lambda _: None)(cid)
                is not True
            ):
                continue
            caps["plain_query"] = False  # stays, unless this is answered
            try:
                status = await interface.plain_status(cid)
            except Exception as ex:  # pylint: disable=broad-except
                self.debug(f"No answer to a plain sub-device query: {ex}")
                return
            if status:
                found = True
                if subdevice._interface is interface and not subdevice.is_closing:
                    subdevice.status_updated(status)
            if found:
                caps.pop("plain_query")

    def _start_key_check(self, interface):
        """Relay mode: ask for the gateway's key while the stored one is in doubt."""
        if not relay_support.is_relay_entry(self._entry.data) or self.is_closing:
            return
        if self._task_key_check is None or self._task_key_check.done():
            self._task_key_check = asyncio.create_task(self._check_hub_key(interface))

    async def _check_hub_key(self, interface):
        """A 3.1-3.3 gateway that was paired again still accepts the connection.

        It may even keep answering heartbeats, so nothing fails in a way that
        would ask for the new key, and the entities go on showing their last
        state. Ask while this connection lasts; the refresher rations the calls.
        """
        self.warning(
            "Nothing from this gateway is readable with the stored local key "
            "(was it paired again?); asking the key service"
        )
        while (
            not self.is_closing
            and self._interface is interface
            and interface.key_in_doubt is True
        ):
            await self._update_local_key()
            await asyncio.sleep(relay_support.REFRESH_INTERVAL_OK)

    async def _make_connection(self):
        """Subscribe localtuya entity events."""
        for entity in self._entities:
            entity.note_state_before_connect()

        if self.is_sleep and not self._status:
            self.status_updated(RESTORE_STATES)

        name, host = self._device_config.name, self._device_config.host
        retry = 0
        max_retries = 3
        update_localkey = False
        # The socket this attempt opened; a disconnect clears self._interface.
        own_interface = None

        self.debug(f"Trying to connect to: {host}...", force=True)
        # Connect to the device, interface should be connected for next steps.
        while retry < max_retries and not self.is_closing:
            retry += 1
            try:
                if retry > 1 and not self.is_subdevice:
                    # Give the device time to release the previous socket
                    # before opening a new one.
                    await asyncio.sleep(CONNECT_RETRY_DELAY * (retry - 1))
                if self.is_subdevice:
                    gateway = self._get_gateway()
                    if not gateway:
                        update_localkey = True
                        break
                    if not gateway.connected and gateway.is_connecting:
                        return await self.abort_connect()
                    self._interface = gateway._interface
                    if not self._interface:
                        break
                    if self._device_config.enable_debug:
                        self._interface.enable_debug(True, gateway.friendly_name)
                else:
                    self._interface = await pytuya_connect(
                        self._device_config.host,
                        self._device_config.id,
                        self.local_key,
                        self._protocol_version(),
                        self._device_config.enable_debug,
                        self,
                    )
                    own_interface = self._interface
                    self._interface.enable_debug(
                        self._device_config.enable_debug, self.friendly_name
                    )
                # Not a write-only one (an IR sender): it has no state to ask for.
                # The hub holder borrows a child's config, so it registers none.
                if (
                    self.is_subdevice
                    and not self.is_write_only
                    and self._queries_by_dp_id()
                ):
                    self._interface.add_dps_to_request(
                        self.dps_to_request, self._node_id
                    )
                else:
                    self._interface.add_dps_to_request(self.dps_to_request)
                break  # Succeed break while loop
            except asyncio.CancelledError:
                await self.abort_connect()
                self._task_connect = None
                return
            except OSError as e:
                await self.abort_connect()
                if (
                    e.errno == errno.EHOSTUNREACH
                    and not self._status
                    and not self.is_sleep
                    and not self.holds_hub_connection
                ):
                    self.warning(f"Connection failed: {e}")
                    break
                # A hub holder keeps retrying within this cycle: over Wi-Fi the
                # first attempt after a drop often fails ARP and the next works.
            except Exception as ex:  # pylint: disable=broad-except
                await self.abort_connect()
                if not self.is_sleep:
                    self.warning(f"Failed to connect to {host}: {str(ex)}")
                if "key" in str(ex):
                    update_localkey = True
                    break

        # Get device status and configure DPS.
        if self.connected and not self.is_closing:
            try:
                # If reset dpids set - then assume reset is needed before status.
                reset_dpids = self._default_reset_dpids
                if (reset_dpids is not None) and (len(reset_dpids) > 0):
                    self.debug(f"Resetting cmd for DP IDs: {reset_dpids}")
                    # Assume we want to request status updated for the same set of DP_IDs as the reset ones.
                    self._interface.set_updatedps_list(reset_dpids)

                    # Reset the interface
                    await self._interface.reset(reset_dpids, cid=self._node_id)

                if self._fake_gateway:
                    # A gateway has no DPs of its own. Its first beat is the
                    # handshake that matters (3.4+ negotiates the session key
                    # here); where the hub answers the sub-device query, it also
                    # primes every sub-device's ONLINE/OFFLINE state right away.
                    try:
                        await self._interface.gateway_beat(self._hub_caps)
                    except Exception as ex:  # pylint: disable=broad-except
                        self.debug(f"Gateway handshake beat: {ex}")

                if self.is_write_only:
                    # An IR blaster or BLE light never answers a status query.
                    # Asking anyway holds the gateway's shared request slot
                    # for the full reply timeout on every (re)connect, which
                    # stalls every other child on the hub in the meantime.
                    self.debug("Write-only sub-device: skipping status query")
                else:
                    self.debug("Retrieving initial state")
                    status = await self._interface.status(cid=self._node_id)
                    if status is None:
                        raise Exception("Failed to retrieve status")

                    self._reported_dps = status
                    self.status_updated(status)
            except (UnicodeDecodeError, DecodeError) as e:
                self.exception(f"Handshake with {host} failed: due to {type(e)}: {e}")
                await self.abort_connect()
                update_localkey = True
            except asyncio.CancelledError as e:
                await self.abort_connect()
                self._task_connect = None
            except Exception as e:
                if self._fake_gateway and self.connected:
                    # The TCP session (and session key) with the gateway is up;
                    # the sub-device we borrowed as "gateway" just has nothing
                    # to report right now (asleep, not yet reported since the
                    # gateway booted, or a gateway that never answers child
                    # DP queries). Keep the connection: every other sub-device
                    # depends on it.
                    self.debug(f"Gateway handshake without status: {e}", force=True)
                else:
                    e = "Sub device is not connected" if self.is_subdevice else e
                    self.warning(f"Handshake with {host} failed due to: {e}")
                    await self.abort_connect()
                    if self.is_subdevice or "key" in str(e):
                        # TODO: Add exceptions for pytuya.
                        update_localkey = True
            except:
                if self._fake_gateway:
                    self.warning(f"Failed to use {name} as gateway.")
                    await self.abort_connect()
                    update_localkey = True

        # Connect and configure the entities, at this point the device should be ready to get commands.
        if self.connected and not self.is_closing:
            self.debug(f"Success: connected to: {host}", force=True)
            if getattr(self._interface, "key_in_doubt", False) is not True:
                self._connected_since_key_refresh = True
            self._handshake_failures = 0
            # Attempt to restore status for all entities that need to first set
            # the DPS value before the device will respond with status.
            for entity in self._entities:
                await entity.restore_state_when_connected()

            if self._unsub_new_entity is None:

                def _new_entity_handler(entity_id):
                    self.debug(f"New entity {entity_id} was added to {host}")
                    self._dispatch_status()

                signal = f"localtuya_entity_{self._device_config.id}"
                self._unsub_new_entity = async_dispatcher_connect(
                    self.hass, signal, _new_entity_handler
                )

            if (scan_inv := int(self._device_config.scan_interval)) > 0:
                self._unsub_refresh = async_track_time_interval(
                    self.hass, self._async_refresh, timedelta(seconds=scan_inv)
                )

            self._task_connect = None
            # Ensure the connected sub-device is in its gateway's sub_devices
            # and reset offline/absent counters
            if self.gateway:
                self.gateway.sub_devices[self._node_id] = self
            if self.is_subdevice:
                self.subdevice_state_updated(SubdeviceState.ONLINE)

            if "0" in self._device_config.manual_dps.split(","):
                # A write-only device never reports, so nothing else marks its
                # entities available again after a disconnect set them
                # unavailable: dispatch the state it had (restored on the
                # first connect).
                if not self._status:
                    self.status_updated(RESTORE_STATES)
                else:
                    self._dispatch_status()

            if self._pending_status:
                await self.set_status()

            if self.sub_devices:
                asyncio.create_task(self._connect_subdevices())

            self._interface.keep_alive(len(self.sub_devices) > 0, self._hub_caps)

            # A gateway that sent nothing at all will be dropped by the heartbeat
            # before its sub-devices give up, so it is checked right away.
            if (
                self.holds_hub_connection
                and getattr(self._interface, "heard", True) is False
                and self._interface.key_in_doubt is True
            ):
                self._start_key_check(self._interface)

        # If not connected try to handle the errors.
        if not self.connected and not self.is_closing:
            if getattr(own_interface, "handshake_failed", False) is True:
                self._note_handshake_failure(own_interface)
            if update_localkey:
                # Check if the cloud device info has changed!
                await self._update_local_key()
            if self._task_reconnect is None:
                self._task_reconnect = asyncio.create_task(self._async_reconnect())

        self._task_connect = None

    def _protocol_version(self) -> float:
        """The version to connect with.

        Earlier releases could store "auto". Looked up at every attempt: the
        device may announce itself only after Home Assistant started.
        """
        version = self._device_config.protocol_version
        if version == "auto":
            host = self._device_config.host
            version = known_protocol_version(self.hass, self._entry, host)
        return float(version or DEFAULT_PROTOCOL_VERSION)

    def _queries_by_dp_id(self) -> bool:
        """Whether this entry may ask sub-devices by DP id (relay mode)."""
        cloud = self._hass_entry.cloud_data
        return getattr(cloud, "queries_by_dp_id", False) is True

    def _note_handshake_failure(self, interface):
        """Relay mode: a 3.4/3.5 handshake that keeps failing may mean a new key.

        The question runs as its own task: a device that hangs up during the
        handshake cancels the connect task it was asked from. The refresher
        rations it, so asking on every later failure costs the broker nothing.
        """
        if not relay_support.is_relay_entry(self._entry.data):
            return
        self._handshake_failures += 1
        if self._handshake_failures < HANDSHAKE_FAILURES_BEFORE_REFRESH:
            return
        if self._task_key_refresh is None or self._task_key_refresh.done():
            self._task_key_refresh = asyncio.create_task(
                self._update_local_key(interface)
            )

    async def abort_connect(self):
        """Abort the connect process to the interface[device]"""
        if self.is_subdevice:
            self._interface = None
            self._task_connect = None

        if self._interface is not None:
            await self._interface.close()
            self._interface = None

    async def check_connection(self):
        """Ensure that the device is not still connecting; if it is, wait for it."""
        if not self.connected and self._task_connect:
            await self._task_connect
        if not self.connected and self.gateway and self.gateway._task_connect:
            await self.gateway._task_connect
        if not self.connected:
            self.error(f"Not connected to device {self._device_config.name}")

    async def close(self):
        """Close connection and stop re-connect loop."""
        if self.is_closing:
            return

        self.is_closing = True

        tasks = [
            self._task_shutdown_entities,
            self._task_reconnect,
            self._task_connect,
            self._task_key_refresh,
            self._task_key_check,
        ]
        pending_tasks = [task for task in tasks if task and task.cancel()]
        await asyncio.gather(*pending_tasks, return_exceptions=True)

        # Close subdevices first, to prevent them try to reconnect
        # after gateway disconnected.
        for subdevice in self.sub_devices.values():
            await subdevice.close()

        if self._unsub_new_entity:
            self._unsub_new_entity()
            self._unsub_new_entity = None

        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None

        await self.abort_connect()

        if self.gateway:
            self.gateway.filter_subdevices()
        self.debug("Closed connection", force=True)

    async def set_status(self):
        """Send self._pending_status payload to device."""
        await self.check_connection()
        if self._interface and self._pending_status:
            payload, self._pending_status = self._pending_status.copy(), {}
            try:
                await self._interface.set_dps(payload, cid=self._node_id)
                # bluetooth devices usually does not send updated status payload.
                # NOTE: This will override the status if the BLE device fails to receive the signal.
                if self.is_write_only:
                    self.status_updated(payload)
            except (TimeoutError, Exception) as ex:
                self.debug(f"Failed to set values {payload} --> {ex}", force=True)
        elif not self.connected:
            self.error(f"Device is not connected.")

    async def set_dp(self, state, dp_index):
        """Change value of a DP of the Tuya device."""
        if self._interface is not None:
            self._pending_status.update({dp_index: state})
            await asyncio.sleep(0.001)
            await self.set_status()
        else:
            if self.is_sleep:
                return self._pending_status.update({str(dp_index): state})

    async def set_dps(self, states):
        """Change value of a DPs of the Tuya device."""
        if self._interface is not None:
            self._pending_status.update(states)
            await asyncio.sleep(0.001)
            await self.set_status()
        else:
            if self.is_sleep:
                return self._pending_status.update(states)

    async def _async_refresh(self, _now):
        if self.connected:
            self.debug("Refreshing dps for device")
            # This a workaround for >= 3.4 devices, since there is an issue on waiting for the correct seqno
            try:
                await self._interface.update_dps(cid=self._node_id)
            except TimeoutError:
                pass

    async def _async_reconnect(self):
        """Task: continuously attempt to reconnect to the device."""
        attempts = 0
        while True:
            try:
                # for sub-devices, if it is reported as offline then no need for reconnect.
                if (
                    self.is_subdevice
                    and self._subdevice_off_count >= MIN_OFFLINE_EVENTS
                ):
                    await asyncio.sleep(1)
                    continue

                # for sub-devices, if the gateway isn't connected then no need for reconnect.
                if self.gateway and (
                    not self.gateway.connected or self.gateway.is_connecting
                ):
                    await asyncio.sleep(3)
                    continue

                if not self._task_connect:
                    await self.async_connect()
                if self._task_connect:
                    await self._task_connect

                if self.connected:
                    if not self.is_sleep and attempts > 0:
                        self.info(f"Reconnect succeeded on attempt: {attempts}")
                    break

                if self.is_closing:
                    break

                attempts += 1
                delay = reconnect_delay(
                    attempts,
                    absent=self.subdevice_state == SubdeviceState.ABSENT,
                    low_power=self._device_config.sleep_time > 0,
                    hub=self.holds_hub_connection,
                )
                self.debug(
                    f"Reconnect attempt {attempts} failed, retry in {delay:.0f}s"
                )
                await asyncio.sleep(delay)
            except asyncio.CancelledError as e:
                self.debug(f"Reconnect task has been canceled: {e}", force=True)
                break

        self._task_reconnect = None

    async def _shutdown_entities(self, exc=""):
        """Shutdown device entities"""
        # Delay shutdown.
        if not self.is_closing:
            try:
                await asyncio.sleep(TIMEOUT_CONNECT + self._device_config.sleep_time)
            except asyncio.CancelledError as e:
                self.debug(f"Shutdown entities task has been canceled: {e}", force=True)
                return

            if self.connected or self.is_sleep:
                self._task_shutdown_entities = None
                return

        signal = f"localtuya_{self._device_config.id}"
        dispatcher_send(self.hass, signal, None)

        if self.is_closing:
            return

        if self.is_subdevice:
            self.info(f"Sub-device disconnected due to: {exc}")
        elif hasattr(self, "low_power"):
            m, s = divmod((int(time.monotonic() - self._last_update_time)), 60)
            h, m = divmod(m, 60)
            self.info(f"The device is still out of reach since: {h}h:{m}m:{s}s")
        else:
            self.info(f"Disconnected due to: {exc}")

        self._task_shutdown_entities = None

    def _gateway_proves_key(self) -> bool:
        """Whether the gateway's open connection already proves this sub-device's key."""
        gateway = self.gateway if self.is_subdevice else None
        return (
            gateway is not None
            and gateway.local_key == self.local_key
            and getattr(gateway._interface, "key_proven", False) is True
        )

    def _gateway_uses_another_key(self, interface=None) -> bool:
        """Whether the gateway itself showed that this local key is not its own.

        `interface` is the connection that just failed; else the open one.
        """
        if interface is None:
            gateway = self.gateway if self.is_subdevice else self
            if gateway is None or gateway.local_key != self.local_key:
                return False
            interface = gateway._interface
        return getattr(interface, "other_key_seen", False) is True

    async def _update_local_key_relay(self, interface=None):
        """Ask the key broker for this device's gateway key and store a changed one.

        A re-paired gateway gets a new local key; its children are still
        configured with the old one. The refresh is shared by all children of
        the gateway (relay_support.RelayKeyRefresher) and the new key is
        written to all of them in one update, so the entry reloads once.

        A 3.4/3.5 gateway gets here after its session handshake has failed
        several times (_note_handshake_failure).
        """
        if self._gateway_proves_key():
            # Switched off or out of range: a new key is not the cure.
            return self.debug("No answer, but the gateway accepts the local-key")

        gateways = {g[CONF_GATEWAY_ID] for g in self._entry.data.get(CONF_GATEWAYS, [])}
        gw_id = self._device_config.device_config.get(CONF_GATEWAY_ID)
        if gw_id not in gateways and self.id in gateways:
            gw_id = self.id
        refresher = self._hass_entry.relay
        if gw_id not in gateways or refresher is None:
            return self.info("Ensure that localkey hasn't changed and it's correct")

        self.info("Trying to update local-key...")
        was_working = self._connected_since_key_refresh
        self._connected_since_key_refresh = False
        new_key = await refresher.refresh(
            gw_id,
            self.local_key,
            was_working,
            other_key_seen=self._gateway_uses_another_key(interface),
        )
        if not new_key or new_key == self.local_key:
            return

        new_data = copy.deepcopy(dict(self._entry.data))
        members = relay_support.children_membership(refresher.api, gw_id)
        changed = False
        for dev_id, dev in new_data[CONF_DEVICES].items():
            if dev.get(CONF_GATEWAY_ID) != gw_id and dev_id != gw_id:
                continue
            if dev.get(CONF_LOCAL_KEY) != new_key:
                dev[CONF_LOCAL_KEY] = new_key
                changed = True
            if (node := members.get(dev_id)) and dev.get(CONF_NODE_ID) != node:
                dev[CONF_NODE_ID] = node
                changed = True

        self.local_key = new_key
        if not changed:
            return
        new_data[ATTR_UPDATED_AT] = str(int(time.time() * 1000))
        self.hass.config_entries.async_update_entry(self._entry, data=new_data)
        self.info("Local-key has been updated")

    async def _update_local_key(self, interface=None):
        """Retrieve updated local_key from Cloud API and update the config_entry."""
        if relay_support.is_relay_entry(self._entry.data):
            return await self._update_local_key_relay(interface)
        if self._entry.data.get(CONF_NO_CLOUD, True):
            return self.info("Ensure that localkey hasn't changed and it's correct")

        self.info(f"Trying to update local-key...")
        dev_id = self._device_config.id
        cloud_api = self._hass_entry.cloud_data
        await cloud_api.async_get_devices_list(force_update=True)

        cloud_devs = cloud_api.device_list
        if dev_id in cloud_devs:
            cloud_localkey = cloud_devs[dev_id].get(CONF_LOCAL_KEY)
            if not cloud_localkey or self.local_key == cloud_localkey:
                return

            new_data = self._entry.data.copy()
            self.local_key = cloud_localkey

            if self._node_id:
                from .core.helpers import get_gateway_by_deviceid

                # Update Node ID.
                if new_node_id := cloud_devs[dev_id].get(CONF_NODE_ID):
                    new_data[CONF_DEVICES][dev_id][CONF_NODE_ID] = new_node_id

                # Update Gateway ID and IP
                if new_gw := get_gateway_by_deviceid(dev_id, cloud_devs):
                    self.info(f"Gateway ID has been updated to: {new_gw.id}")
                    new_data[CONF_DEVICES][dev_id][CONF_GATEWAY_ID] = new_gw.id

                    discovery = self.hass.data[DOMAIN].get(DATA_DISCOVERY)
                    if discovery and (local_gw := discovery.devices.get(new_gw.id)):
                        new_ip = local_gw.get(CONF_TUYA_IP, self._device_config.host)
                        new_data[CONF_DEVICES][dev_id][CONF_HOST] = new_ip
                        self.info(f"IP has been updated to: {new_ip}")

            new_data[CONF_DEVICES][dev_id][CONF_LOCAL_KEY] = self.local_key
            new_data[ATTR_UPDATED_AT] = str(int(time.time() * 1000))
            self.hass.config_entries.async_update_entry(self._entry, data=new_data)
            self.info(f"Local-key has been updated")

    def filter_subdevices(self):
        """Remove closed subdevices that are closed."""
        self.sub_devices = {
            k: v for k, v in self.sub_devices.items() if not v.is_closing
        }

    def _dispatch_status(self):
        signal = f"localtuya_{self._device_config.id}"
        dispatcher_send(self.hass, signal, self._status)

    def _handle_event(self, old_status: dict, new_status: dict):
        """Handle events in HA when devices updated."""

        def fire_event(event, data: dict):
            """Fire events."""
            if f"localtuya_{event}" not in self.hass.bus.async_listeners():
                return
            event_data = {CONF_DEVICE_ID: self.id, **data}
            if len(event_data) > 1:
                self.hass.bus.async_fire(f"localtuya_{event}", event_data)

        event_status_update = "status_update"
        event_device_dp_triggered = "device_dp_triggered"

        if self._interface and old_status and new_status:
            # A massive number of events that can be triggered when some devices update too quickly such as temp sensors,
            # - We want only to update if status changed except for 1 DP trigger, for scene controls.
            if len(self._interface.dispatched_dps) == 1:
                dp, value = next(iter(self._interface.dispatched_dps.items()))
                data = {"dp": dp, "value": value}
                fire_event(event_device_dp_triggered, data)
            if old_status != new_status:
                data = {"old_status": old_status, "new_status": new_status}
                fire_event(event_status_update, data)

    def _get_gateway(self):
        """Return the gateway device of this sub device."""
        if not self._node_id or (gateway := self.gateway) is None:
            return None  # Should never happen

        # Ensure that sub-device still on the same gateway device.
        if gateway.local_key != self.local_key:
            if self.subdevice_state != SubdeviceState.ABSENT:
                self.warning("Sub-device localkey doesn't match the gateway localkey")
                # This will become ONLINE after successful connect
                self.subdevice_state = SubdeviceState.ABSENT
            return None
        else:
            return gateway

    @callback
    def status_updated(self, status: dict):
        """Device updated status."""
        if self._fake_gateway:
            # Fake gateways are only used to pass commands no need to update status.
            return

        self._last_update_time = time.monotonic()
        self._handle_event(self._status, status)
        self._status.update(status)
        self._dispatch_status()

    @callback
    def dps_reported(self, dps: dict):
        """Pass on a report as such: the merged status hides a repeated value."""
        if not self._fake_gateway:  # it borrows a sub-device's id
            signal = f"localtuya_report_{self._device_config.id}"
            async_dispatcher_send(self.hass, signal, dps)

    @callback
    def disconnected(self, exc=""):
        """Device disconnected."""
        if not self._interface:
            return
        self._interface = None

        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None

        for subdevice in self.sub_devices.values():
            subdevice.disconnected("Gateway disconnected")

        if self._task_connect is not None:
            self._task_connect.cancel()
            self._task_connect = None

        # If it disconnects unexpectedly.
        if self.is_closing:
            return

        if self._task_reconnect is None:
            self._task_reconnect = asyncio.create_task(self._async_reconnect())

        if self._task_shutdown_entities is not None:
            self._task_shutdown_entities.cancel()
        self._task_shutdown_entities = asyncio.create_task(
            self._shutdown_entities(exc=exc)
        )

    @callback
    def subdevice_state_updated(self, state: SubdeviceState):
        """Handle the reported states for Sub-Devices."""
        node_id = self._node_id
        old_state = self.subdevice_state
        self.subdevice_state = state

        # This will trigger if state is absent twice.
        if state == SubdeviceState.ABSENT:
            if old_state == state:
                delay = time.monotonic() - self._last_update_time
                if delay >= (HEARTBEAT_INTERVAL * 2):
                    self._subdevice_off_count = 0
                    self.disconnected("Device is absent")
                # Can be >2 subsequent payloads per one request
                elif delay > HEARTBEAT_INTERVAL:
                    self.debug(f"Sub-device is absent for {delay:.03f}s")
            return
        elif old_state == SubdeviceState.ABSENT and not self.connected:
            self.info(f"Sub-device is back {node_id}")

        is_online = state == SubdeviceState.ONLINE
        off_count = self._subdevice_off_count
        self._subdevice_off_count = 0 if is_online else off_count + 1
        # For sub-devices, the last time it is known as not absent
        self._last_update_time = time.monotonic()

        if is_online:
            return self.info(f"Sub-device is online {node_id}") if off_count else None
        else:
            off_count += 1
            if off_count == 1:
                self.warning(f"Sub-device is offline {node_id}")
            elif off_count == MIN_OFFLINE_EVENTS:
                self.disconnected("Device is offline")
