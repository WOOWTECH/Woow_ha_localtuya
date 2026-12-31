# PyTuya Module
# -*- coding: utf-8 -*-
"""
Python module to interface with Tuya WiFi smart devices.

Author: clach04, postlund
Maintained by: rospogrigio, xZetsubou

For more information see https://github.com/clach04/python-tuya

Classes
    TuyaInterface(dev_id, address, local_key=None)
        dev_id (str): Device ID e.g. 01234567891234567890
        address (str): Device Network IP Address e.g. 10.0.1.99
        local_key (str, optional): The encryption key. Defaults to None.

Functions
    json = status()          # returns json payload
    set_version(version)     #  3.1 [default], 3.2, 3.3, 3.4 or 3.5
    detect_available_dps()   # returns a list of available dps provided by the device
    update_dps(dps)          # sends update dps command
    add_dps_to_request(dp_index)  # adds dp_index to the list of dps used by the
                                    # device (to be queried in the payload)
    set_dp(on, dp_index)   # Set value of any dps index.


Credits
  * TuyaAPI https://github.com/codetheweb/tuyapi by codetheweb and blackrozes
    For protocol reverse engineering
  * PyTuya https://github.com/clach04/python-tuya by clach04
    The origin of this python module (now abandoned)
  * Tuya Protocol 3.4 and 3.5 Support by uzlonewolf
    Enhancement to TuyaMessage logic for multi-payload messages and Tuya Protocol 3.4 support
  * TinyTuya https://github.com/jasonacox/tinytuya by jasonacox, uzlonewolf
    Several CLI tools and code for Tuya devices
"""

import os
import asyncio
import errno
import base64
import binascii
import hmac
import json
import logging
import struct
import time
import weakref
from abc import ABC, abstractmethod
from typing import Self
from hashlib import md5, sha256
from .cipher import AESCipher


from . import parser
from .const import (
    CMDType,
    SubdeviceState,
    Affix,
    TuyaHeader,
    TuyaMessage,
    MessagePayload,
    MessagesFormat,
)

version_tuple = (2025, 7, 0)
version = version_string = __version__ = "%d.%d.%d" % version_tuple
__author__ = "rospogrigio, xZetsubou"

_LOGGER = logging.getLogger(__name__)


# TinyTuya Error Response Codes
ERR_JSON = 900
ERR_CONNECT = 901
ERR_TIMEOUT = 902
ERR_RANGE = 903
ERR_PAYLOAD = 904
ERR_OFFLINE = 905
ERR_STATE = 906
ERR_FUNCTION = 907
ERR_DEVTYPE = 908
ERR_CLOUDKEY = 909
ERR_CLOUDRESP = 910
ERR_CLOUDTOKEN = 911
ERR_PARAMS = 912
ERR_CLOUD = 913

error_codes = {
    ERR_JSON: "Invalid JSON Response from Device",
    ERR_CONNECT: "Network Error: Unable to Connect",
    ERR_TIMEOUT: "Timeout Waiting for Device",
    ERR_RANGE: "Specified Value Out of Range",
    ERR_PAYLOAD: "Unexpected Payload from Device",
    ERR_OFFLINE: "Network Error: Device Unreachable",
    ERR_STATE: "Device in Unknown State",
    ERR_FUNCTION: "Function Not Supported by Device",
    ERR_DEVTYPE: "Device22 Detected: Retry Command",
    ERR_CLOUDKEY: "Missing Tuya Cloud Key and Secret",
    ERR_CLOUDRESP: "Invalid JSON Response from Cloud",
    ERR_CLOUDTOKEN: "Unable to Get Cloud Token",
    ERR_PARAMS: "Missing Function Parameters",
    ERR_CLOUD: "Error Response from Tuya Cloud",
    None: "Unknown Error",
}


UPDATE_DPS_LIST = [3.2, 3.3, 3.4, 3.5]  # 3.2 behaves like 3.3 with type_0d

PROTOCOL_VERSION_BYTES_31 = b"3.1"
PROTOCOL_VERSION_BYTES_33 = b"3.3"
PROTOCOL_VERSION_BYTES_34 = b"3.4"
PROTOCOL_VERSION_BYTES_35 = b"3.5"

PROTOCOL_3x_HEADER = 12 * b"\x00"
PROTOCOL_33_HEADER = PROTOCOL_VERSION_BYTES_33 + PROTOCOL_3x_HEADER
PROTOCOL_34_HEADER = PROTOCOL_VERSION_BYTES_34 + PROTOCOL_3x_HEADER
PROTOCOL_35_HEADER = PROTOCOL_VERSION_BYTES_35 + PROTOCOL_3x_HEADER


NO_PROTOCOL_HEADER_CMDS = [
    CMDType.DP_QUERY,
    CMDType.DP_QUERY_NEW,
    CMDType.UPDATEDPS,
    CMDType.HEART_BEAT,
    CMDType.SESS_KEY_NEG_START,
    CMDType.SESS_KEY_NEG_RESP,
    CMDType.SESS_KEY_NEG_FINISH,
    CMDType.LAN_EXT_STREAM,
]

HEARTBEAT_INTERVAL = 8.3
# 3.2/3.3: how long a reply that was readable with the local key goes on proving it.
KEY_PROOF_AGE = 3600
TIMEOUT_CONNECT = 5
TIMEOUT_REPLY = 5
# A gateway relays to Zigbee/BLE children and answers far slower than a
# Wi-Fi device: measured up to ~20s for a sleepy child on a busy hub.
TIMEOUT_REPLY_SUBDEVICE = 25
# How many unanswered sub-device queries mark a gateway as not supporting it.
SUBDEV_QUERY_PROBES = 2

QUERY_CMDS = (CMDType.DP_QUERY, CMDType.DP_QUERY_NEW)
# Frames that can carry a sub-device's state (and its cid).
STATE_CMDS = (CMDType.STATUS, CMDType.DP_QUERY, CMDType.DP_QUERY_NEW)

# DPS that are known to be safe to use with update_dps (0x12) command
UPDATE_DPS_WHITELIST = [18, 19, 20]  # Socket (Wi-Fi)

# Tuya Device Dictionary - Command and Payload Overrides
# This is intended to match requests.json payload at
# https://github.com/codetheweb/tuyapi :
# 'type_0a' devices require the 0a command for the DP_QUERY request
# 'type_0d' devices require the 0d command for the DP_QUERY request and a list of
#            dps used set to Null in the request payload
# prefix: # Next byte is command byte ("hexByte") some zero padding, then length
# of remaining payload, i.e. command + suffix (unclear if multiple bytes used for
# length, zero padding implies could be more than one byte)

payload_dict = {
    # Default Device
    "type_0a": {
        CMDType.AP_CONFIG: {  # [BETA] Set Control Values on Device
            "command": {"gwId": "", "devId": "", "uid": "", "t": "", "cid": ""},
        },
        CMDType.CONTROL: {  # Set Control Values on Device
            "command": {"devId": "", "uid": "", "t": "", "cid": ""},
        },
        CMDType.STATUS: {  # Get Status from Device
            "command": {"gwId": "", "devId": "", "cid": ""},
        },
        CMDType.HEART_BEAT: {"command": {"gwId": "", "devId": ""}},
        CMDType.DP_QUERY: {  # Get Data Points from Device
            "command": {"gwId": "", "devId": "", "uid": "", "t": "", "cid": ""},
        },
        CMDType.CONTROL_NEW: {"command": {"devId": "", "uid": "", "t": "", "cid": ""}},
        CMDType.DP_QUERY_NEW: {"command": {"devId": "", "uid": "", "t": "", "cid": ""}},
        CMDType.UPDATEDPS: {"command": {"dpId": [18, 19, 20], "cid": ""}},
        CMDType.LAN_EXT_STREAM: {"command": {"reqType": "", "data": {}}},
    },
    # Special Case Device "0d" - Some of these devices
    # Require the 0d command as the DP_QUERY status request and the list of
    # dps requested payload
    "type_0d": {
        CMDType.DP_QUERY: {  # Get Data Points from Device
            "command_override": CMDType.CONTROL_NEW,  # Uses CONTROL_NEW command for some reason
            "command": {"devId": "", "uid": "", "t": "", "cid": ""},
        },
    },
    "v3.4": {
        CMDType.CONTROL: {
            "command_override": CMDType.CONTROL_NEW,  # Uses CONTROL_NEW command
            "command": {"protocol": 5, "t": "int", "data": {"cid": ""}},
        },
        CMDType.DP_QUERY: {"command_override": CMDType.DP_QUERY_NEW},
    },
    "v3.5": {
        CMDType.CONTROL: {
            "command_override": CMDType.CONTROL_NEW,  # Uses CONTROL_NEW command
            "command": {"protocol": 5, "t": "int", "data": {"cid": ""}},
        },
        CMDType.DP_QUERY: {"command_override": CMDType.DP_QUERY_NEW},
    },
}


class TuyaLoggingAdapter(logging.LoggerAdapter):
    """Adapter that adds device id to all log points."""

    def process(self, msg, kwargs):
        """Process log point and return output."""
        dev_id = self.extra["device_id"]
        name = self.extra.get("name")
        prefix = f"{dev_id[0:3]}...{dev_id[-3:]}"
        if name:
            return f"[{prefix} - {name}] {msg}", kwargs

        return f"[{prefix}] {msg}", kwargs


class ContextualLogger:
    """Contextual logger adding device id to log points."""

    def __init__(self):
        """Initialize a new ContextualLogger."""
        self._logger = None
        self._enable_debug = False

        self._last_warning = ""

    def set_logger(self, logger, device_id, enable_debug=False, name=None):
        """Set base logger to use."""
        self._enable_debug = enable_debug
        self._logger = TuyaLoggingAdapter(
            logger, {"device_id": device_id, "name": name}
        )
        return self

    def debug(self, msg, *args, force=False):
        """Debug level log for device. force will ignore device debug check."""
        if not self._enable_debug and not force:
            return
        return self._logger.log(logging.DEBUG, msg, *args)

    def info(self, msg, *args, clear_warning=False):
        """Info level log. clear_warning to re-enable warnings msgs if duplicated"""
        if clear_warning:
            self._last_warning = ""

        return self._logger.log(logging.INFO, msg, *args)

    def warning(self, msg, *args):
        """Warning method log."""
        if msg != self._last_warning:
            self._last_warning = msg
            return self._logger.log(logging.WARNING, msg, *args)
        # else:
        #     self.info(msg)

    def error(self, msg, *args):
        """Error level log."""
        return self._logger.log(logging.ERROR, msg, *args)

    def exception(self, msg, *args):
        """Exception level log."""
        return self._logger.exception(msg, *args)


class MessageDispatcher(ContextualLogger):
    """Buffer and dispatcher for Tuya messages."""

    # Heartbeats on protocols < 3.3 respond with sequence number 0,
    # so they can't be waited for like other messages.
    # This is a hack to allow waiting for heartbeats.
    HEARTBEAT_SEQNO = -100
    RESET_SEQNO = -101
    SESS_KEY_SEQNO = -102
    SUB_DEVICE_QUERY_SEQNO = -103

    def __init__(self, dev_id, callback_status_update, protocol_version, local_key):
        """Initialize a new MessageBuffer."""
        super().__init__()
        self.buffer = b""
        self.listeners: dict[str, asyncio.Future] = {}
        # seqno -> cid of the sub-device each pending status query is about.
        self.query_cids: dict[int, str] = {}
        # Those of them that were sent as a query by DP id (see _query_by_dp_id).
        self.dp_id_queries: set[int] = set()
        self.callback_status_update = callback_status_update
        self.version = protocol_version
        self.local_key = local_key
        # Set by the protocol: the cid a message is about (None if it names
        # none), and a hook that sees every incoming sequence number.
        self.peek_cid = None
        self.sync_seqno = None

    def abort(self, reason="aborted"):
        """Fail every waiting client because the session is going away.

        These futures are failed, not cancelled: a CancelledError raised inside
        the keep-alive loop is indistinguishable from the loop's own task being
        cancelled, and it would make the loop tear the connection down.
        """
        self.query_cids.clear()
        self.dp_id_queries.clear()
        for seqno in list(self.listeners):
            future = self.listeners.pop(seqno)
            if isinstance(future, asyncio.Future) and not future.done():
                future.set_exception(TimeoutError(reason))
                # Read it here: a waiter cancelled in the same moment never
                # does, and asyncio then logs an ERROR for it.
                future.exception()

    def register(self, seqno, cmd, cid=None):
        """Register a listener for `seqno` and return its future.

        Replies are awaited outside the request lock, so two requests on a
        fixed key (heartbeat, sub-device query, reset) can overlap; the second
        shares the pending future rather than orphaning the first.

        `cid` marks a status query for that sub-device: its reply is matched
        by cid rather than by sequence number (see `_dispatch`).
        """
        existing = self.listeners.get(seqno)
        if existing is not None and not existing.done():
            if seqno < 0:
                return existing
            self.debug(f"listener exists for {seqno}")

        self.debug("Command %d waiting for seq. number %d", cmd, seqno)
        future = asyncio.Future()
        self.listeners[seqno] = future
        self.dp_id_queries.discard(seqno)
        if cid:
            self.query_cids[seqno] = cid
        else:
            self.query_cids.pop(seqno, None)
        return future

    def discard(self, seqno):
        """Drop a listener that will never be awaited."""
        self.listeners.pop(seqno, None)
        self.query_cids.pop(seqno, None)
        self.dp_id_queries.discard(seqno)

    async def wait_future(self, future, seqno, cmd, timeout=TIMEOUT_REPLY):
        """Await an already-registered listener."""
        try:
            # Shielded: one waiter timing out must not cancel a future that
            # another waiter shares.
            return await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
        except asyncio.TimeoutError:
            raise TimeoutError(
                f"Command {cmd} timed out waiting for sequence number {seqno}"
            )
        finally:
            if self.listeners.get(seqno) is future:
                self.discard(seqno)

    async def wait_for(self, seqno, cmd, timeout=TIMEOUT_REPLY):
        """Register a listener and wait for its response.

        One command timing out must NOT abort the others: on a gateway every
        sub-device shares this dispatcher, and aborting all of them turned a
        single slow child into a full disconnect of the whole hub.
        """
        future = self.register(seqno, cmd)
        return await self.wait_future(future, seqno, cmd, timeout)

    def _release_listener(self, seqno, msg):
        if seqno not in self.listeners:
            return

        future = self.listeners[seqno]
        if isinstance(future, asyncio.Future) and not future.done():
            future.set_result(msg)
        else:
            self.debug(f"{seqno} - Got additional message without request: skip {msg}")

    def _cid_of(self, msg: TuyaMessage):
        """The sub-device a state frame is about, if the protocol can tell."""
        if self.peek_cid is None or not msg.payload or msg.cmd not in STATE_CMDS:
            return None
        return self.peek_cid(msg)

    def _answer_queries(self, cid, msg: TuyaMessage) -> bool:
        """Release every pending status query about `cid` with `msg`."""
        waiting = [
            seqno for seqno, query_cid in self.query_cids.items() if query_cid == cid
        ]
        for seqno in waiting:
            self.query_cids.pop(seqno)
            future = self.listeners.pop(seqno, None)
            if future is not None and not future.done():
                future.set_result(msg)
        return bool(waiting)

    def _accepts(self, seqno, msg: TuyaMessage, cid) -> bool:
        """Whether `msg`, found at `seqno`, may be taken as that request's reply."""
        # Sub-device online reports are pushed unsolicited; the query that
        # asks for them waits on SUB_DEVICE_QUERY_SEQNO, not on a number.
        if msg.cmd == CMDType.LAN_EXT_STREAM:
            return False
        if seqno in self.query_cids:
            # A reply naming its sub-device was matched by cid already. One
            # naming none ("data unvalid", an error) can only be matched here.
            # A query by DP id is sent as CONTROL_NEW and may be answered so.
            commands = STATE_CMDS
            if seqno in self.dp_id_queries:
                commands = (*STATE_CMDS, CMDType.CONTROL_NEW)
            return cid is None and bool(msg.payload) and msg.cmd in commands
        return True

    def add_data(self, data: bytes):
        """Add new data to the buffer and try to parse messages."""
        self.buffer += data
        prefixes_bin = {prefix.bin for prefix in Affix.prefixes}
        suffixes_bin = {suffix.bin for suffix in Affix.suffixes}
        header_len = struct.calcsize(MessagesFormat.END_55AA)
        while self.buffer:

            # Check if enough data for measage header
            if len(self.buffer) < header_len:
                break

            if (prefix_index := self.buffer.find(Affix.prefix_55aa.bin)) == -1:
                prefix_index = self.buffer.find(Affix.prefix_6699.bin)

            if prefix_index == -1:
                self.debug(f"Invalid prefix: {self.buffer!r}")
                self.buffer = b""
            elif self.buffer[:4] not in (prefixes_bin) and prefix_index > 0:
                self.debug(f"prefix is not at the end: {self.buffer}")
                self.buffer = self.buffer[prefix_index:]

            if (suffix_index := self.buffer.find(Affix.suffix_55aa.bin)) == -1:
                suffix_index = self.buffer.find(Affix.suffix_6699.bin)

            # if not any (self.buffer.endswith(suffix) for suffix in suffixes)
            if suffix_index == -1:
                self.debug(f"Invalid suffix: {self.buffer!r}")
                self.buffer = b""
            if not any(self.buffer.endswith(suffix_bin) for suffix_bin in suffixes_bin):
                self.debug(f"suffix is not at the end: {self.buffer!r}")
                break
                # self.buffer = self.buffer[: suffix_index + 4]

            header = parser.parse_header(self.buffer, logger=self)
            if len(self.buffer) < header.total_length:
                self.debug(f"Not enough data to parse: {self.buffer}")
                break  # not enough data.

            hmac_key = self.local_key if self.version >= 3.4 else None
            no_retcode = False
            msg = parser.unpack_message(
                self.buffer,
                header=header,
                hmac_key=hmac_key,
                no_retcode=no_retcode,
                logger=self,
            )
            self.buffer = self.buffer[header.total_length :]
            self._dispatch(msg)

    def _dispatch(self, msg: TuyaMessage):
        """Dispatch a message to someone that is listening."""

        self.debug("Dispatching message CMD %r %s", msg.cmd, msg)

        if msg.seqno > 0 and self.sync_seqno is not None:
            self.sync_seqno(msg.seqno)

        # A hub such as the Zemismart M1 numbers every frame it sends from one
        # counter and does not echo the request's number, so a request can only
        # predict the number of its reply. Any frame pushed in between (the
        # sub-device online report arrives in several chunks right after the
        # handshake) takes that number and shifts every later reply by one:
        # at HA startup a child got a report chunk or its neighbour's reply as
        # its status, and stayed unavailable. A reply naming a sub-device is
        # therefore given to the query about that sub-device, whatever its
        # sequence number.
        cid = self._cid_of(msg)
        if cid is not None:
            answered = self._answer_queries(cid, msg)
            if msg.cmd != CMDType.STATUS:
                if not answered:
                    # No one is waiting (any more), but the reply still carries
                    # this sub-device's state.
                    self.callback_status_update(msg)
                return

        if msg.seqno in self.listeners and self._accepts(msg.seqno, msg, cid):
            self.debug("Dispatching sequence number %d", msg.seqno)
            self._release_listener(msg.seqno, msg)

        if msg.cmd == CMDType.HEART_BEAT:
            self.debug("Got heartbeat response")
            self._release_listener(self.HEARTBEAT_SEQNO, msg)
        elif msg.cmd == CMDType.UPDATEDPS:
            self.debug("Got normal updatedps response")
            self._release_listener(self.RESET_SEQNO, msg)
        elif msg.cmd == CMDType.SESS_KEY_NEG_RESP:
            self.debug("Got key negotiation response")
            self._release_listener(self.SESS_KEY_SEQNO, msg)
        elif msg.cmd == CMDType.STATUS:
            if self.RESET_SEQNO in self.listeners:
                self.debug("Got reset status update")
                self._release_listener(self.RESET_SEQNO, msg)
            else:
                self.debug("Got status update")
                self.callback_status_update(msg)
        elif msg.cmd == CMDType.LAN_EXT_STREAM:
            self._release_listener(self.SUB_DEVICE_QUERY_SEQNO, msg)
            if msg.payload:
                self.debug(f"Got Sub-devices status update")
                self.callback_status_update(msg)
        else:
            if msg.cmd == CMDType.CONTROL_NEW or not msg.payload:
                self.debug(
                    "Got ACK message for command %d: ignoring it %s", msg.cmd, msg.seqno
                )
                self.callback_status_update(msg, ack=True)
            elif msg.seqno not in self.listeners:
                self.debug(
                    "Got message type %d for unknown listener %d: %s",
                    msg.cmd,
                    msg.seqno,
                    msg,
                )


def split_subdev_report(reported: set, known: set, cycle: set):
    """Decide which children a sub-device report proves to be absent.

    A hub with many children answers `subdev_online_stat_query` with SEVERAL
    replies, each listing only a slice of them (a Zemismart M1 with 55 children
    sends ~15 per reply). Treating "not in this reply" as absent marks roughly
    three quarters of the hub offline on every heartbeat.

    So absence is only concluded once a full cycle has been seen: a reply that
    repeats a cid already in the current cycle starts a new one, and whatever
    was never mentioned during the finished cycle is the absent set.

    Returns (absent, next_cycle).
    """
    if cycle & reported:  # a repeat -> the previous cycle is complete
        return known - cycle, set(reported)
    return set(), cycle | reported


def _values(reply) -> dict:
    """The data points a reply has a value for (a query's echo has none)."""
    dps = reply.get("dps") if isinstance(reply, dict) else None
    if not isinstance(dps, dict):
        return {}
    return {dp: value for dp, value in dps.items() if value is not None}


class TuyaListener(ABC):
    """Listener interface for Tuya device changes."""

    sub_devices: dict[str, Self]

    @abstractmethod
    def status_updated(self, status):
        """Device updated status."""

    @abstractmethod
    def disconnected(self, exc=""):
        """Device disconnected."""

    @abstractmethod
    def subdevice_state_updated(self, state: SubdeviceState):
        """Device is offline or online."""

    def dps_reported(self, dps):
        """Data points the device has just reported on its own."""


class EmptyListener(TuyaListener):
    """Listener doing nothing."""

    sub_devices: dict = {}

    def status_updated(self, status):
        """Device updated status."""

    def disconnected(self, exc=""):
        """Device disconnected."""

    def subdevice_state_updated(self, state: SubdeviceState):
        """Device is offline or online."""


class TuyaProtocol(asyncio.Protocol, ContextualLogger):
    """Implementation of the Tuya protocol."""

    def __init__(
        self,
        dev_id: str,
        local_key: str,
        protocol_version: float,
        enable_debug: bool,
        listener: TuyaListener,
    ):
        """
        Initialize a new TuyaInterface.

        Args:
            dev_id (str): The device id.
            address (str): The network address.
            local_key (str, optional): The encryption key. Defaults to None.

        Attributes:
            port (int): The port to connect to.
        """
        if len(local_key) != 16:
            raise ValueError("The localkey is incorrect")

        super().__init__()
        self.loop = asyncio.get_running_loop()
        self.id = dev_id
        self.local_key = local_key.encode("latin1")
        self.real_local_key = self.local_key
        self.dev_type = "type_0a"
        self.dps_to_request = {}

        if protocol_version:
            self.set_version(float(protocol_version))
        else:
            # make sure we call our set_version() and not a subclass since some of
            # them (such as BulbDevice) make connections when called
            TuyaProtocol.set_version(self, 3.1)

        self.cipher = AESCipher(self.local_key)
        self.seqno = 1
        self.transport = None
        self.listener = weakref.ref(listener)
        self.dispatcher = self._setup_dispatcher()
        self.heartbeater: asyncio.Task | None = None
        self._sub_devs_query_task: asyncio.Task | None = None
        self.dps_cache = {}
        self.local_nonce = b"0123456789abcdef"  # not-so-random random key
        self.remote_nonce = b""
        self.dps_whitelist = UPDATE_DPS_WHITELIST
        self.dispatched_dps = {}  # Store payload so we can trigger an event in HA.
        self._last_command_sent = 1  # The time last command was sent
        self._write_lock = asyncio.Lock()  # To serialize writes
        self._request_lock = asyncio.Lock()  # To serialize seqno use
        self._subdev_cycle: set = set()  # cids seen in the current hub report
        self._serves_subdevices = False  # set once a request carries a cid
        self.data_unvalid_seen = False  # a readable "data unvalid" reply arrived
        # The last session key negotiation failed (3.4 and later).
        self.handshake_failed = False
        # cid -> DP ids of sub-devices that may be asked by DP id (3.3 hubs that
        # answer "data unvalid"), and those that did not answer that way.
        self._cid_dps: dict[str, list[str]] = {}
        self._cid_dps_silent: set[str] = set()
        # Queries of sub-devices by DP id: whether one brought a value, and who
        # was refused ("data unvalid"). See may_ask_plainly.
        self._dp_id_query_works = False
        self._dp_id_refused: set[str] = set()
        self._plainly_asked: set[str] = set()  # see plain_status
        # What this connection tells about the local key (see key_in_doubt).
        self.heard = False  # the device sent something
        self.readable = False  # a payload was readable with the key
        self.unreadable = False  # a payload was not
        self._other_key_seen = False  # see other_key_seen
        self._key_read_at: float | None = None  # last readable one (see key_proven)
        self.enable_debug(enable_debug)

    def set_version(self, protocol_version):
        """Set the device version and eventually start available DPs detection."""
        self.version = protocol_version
        self.version_bytes = str(protocol_version).encode("latin1")
        self.version_header = self.version_bytes + PROTOCOL_3x_HEADER
        if protocol_version == 3.2:  # 3.2 behaves like 3.3 with type_0d
            # self.version = 3.3
            self.dev_type = "type_0d"
        elif protocol_version == 3.4:
            self.dev_type = "v3.4"
        elif protocol_version == 3.5:
            self.dev_type = "v3.5"

    def error_json(self, number=None, payload=None):
        """Return error details in JSON."""
        try:
            spayload = json.dumps(payload)
            # spayload = payload.replace('\"','').replace('\'','')
        except Exception:  # pylint: disable=broad-except
            spayload = '""'

        vals = (error_codes[number], str(number), spayload)
        self.debug("ERROR %s - %s - payload: %s", *vals)

        return json.loads('{ "Error":"%s", "Err":"%s", "Payload":%s }' % vals)

    def _msg_subdevs_query(self, decoded_message):
        """
        Handle the sub-devices query message.
        Message: {"online": [cids, ...], "offline": [cids, ...], "nearby": [cids, ...]}
        """

        async def _action(on_devs, off_devs):
            try:
                self.debug(f"Sub-Devices States Update: {on_devs=} {off_devs=}")
                listener = self.listener and self.listener()
                if listener is None:
                    return
                absent, self._subdev_cycle = split_subdev_report(
                    set(on_devs) | set(off_devs),
                    set(listener.sub_devices),
                    self._subdev_cycle,
                )
                for cid, device in listener.sub_devices.items():
                    if cid in on_devs:
                        device.subdevice_state_updated(SubdeviceState.ONLINE)
                    elif cid in off_devs:
                        device.subdevice_state_updated(SubdeviceState.OFFLINE)
                    elif cid in absent:
                        device.subdevice_state_updated(SubdeviceState.ABSENT)
            except asyncio.CancelledError:
                pass
            finally:
                self._sub_devs_query_task = None

        if (data := decoded_message.get("data")) and isinstance(data, dict):
            on_devs, off_devs = data.get("online", []), data.get("offline", [])
            self._sub_devs_query_task = self.loop.create_task(
                _action(on_devs, off_devs)
            )

    def _setup_dispatcher(self) -> MessageDispatcher:
        def _status_update(msg, ack=False):
            if msg.seqno > 0 and ack:
                self.debug(
                    f"Got update ack message update seqno only. msg.seqno={msg.seqno} self.seqno={self.seqno}"
                )
                return

            decoded_message: dict = self._decode_payload(msg.payload)
            if not isinstance(decoded_message, dict):
                return  # "data unvalid" nobody asked about
            cid = None

            # Sub-devices query message.
            if msg.cmd == CMDType.LAN_EXT_STREAM:
                return self._msg_subdevs_query(decoded_message)

            if "dps" not in decoded_message:
                return

            if dps_payload := decoded_message.get("dps"):
                if cid := decoded_message.get("cid"):
                    self.dps_cache.setdefault(cid, {})
                    self.dps_cache[cid].update(dps_payload)
                else:
                    self.dps_cache.setdefault("parent", {})
                    self.dps_cache["parent"].update(dps_payload)

            if msg.cmd == CMDType.DP_QUERY and cid in self._plainly_asked:
                self.dispatched_dps = {}  # a late answer to plain_status

            listener = self.listener and self.listener()
            if listener is not None:
                if cid:
                    # Don't pass sub-device's payload to the (fake)gateway!
                    if not (listener := listener.sub_devices.get(cid, None)):
                        return self.debug(
                            f'Payload for missing sub-device discarded: "{decoded_message}"'
                        )
                    status = self.dps_cache.get(cid, {})
                else:
                    status = self.dps_cache.get("parent", {})

                listener.status_updated(status)
                if msg.cmd == CMDType.STATUS:
                    listener.dps_reported(dps_payload)

        def _sync_seqno(seqno):
            # Hubs that number their own frames answer under the number that
            # follows the last one they sent: predict it for the next request.
            if seqno >= self.seqno:
                self.seqno = seqno + 1

        def _peek_cid(msg):
            if not self._serves_subdevices:
                return None
            decoded = self._decode_payload(msg.payload)
            return decoded.get("cid") if isinstance(decoded, dict) else None

        dispatcher = MessageDispatcher(
            self.id, _status_update, self.version, self.local_key
        )
        dispatcher.sync_seqno = _sync_seqno
        dispatcher.peek_cid = _peek_cid
        return dispatcher

    def connection_made(self, transport):
        """Did connect to the device."""
        self.transport = transport

    async def gateway_beat(self, caps: dict):
        """One keep-alive beat for a gateway connection.

        The sub-device online list is the preferred beat: it also tells which
        sub-devices went offline. Not every gateway answers it (Tuya 3.3 hubs
        and some 3.5 ones don't; a LIDL 3.3 hub simply ignores it), and a beat
        that is never answered used to drop the connection every ~20s. So the
        query is probed: after SUBDEV_QUERY_PROBES unanswered attempts the
        gateway is marked as not supporting it and gets a plain heartbeat.
        `caps` outlives this connection, so the probe isn't repeated on every
        reconnect.
        """
        if caps.get("subdev_query") is False:
            return await self.heartbeat()
        try:
            await self.subdevices_query()
        except TimeoutError:
            if caps.get("subdev_query"):
                raise  # it used to answer: this is a real miss
            misses = caps.get("subdev_query_misses", 0) + 1
            caps["subdev_query_misses"] = misses
            if misses >= SUBDEV_QUERY_PROBES:
                caps["subdev_query"] = False
                self.info(
                    "Gateway does not answer the sub-device query; using a plain "
                    "heartbeat. Sub-devices that go offline cannot be detected on "
                    "this gateway."
                )
            # Keep the session alive this beat all the same.
            return await self.heartbeat()
        caps["subdev_query"] = True

    def keep_alive(self, is_gateway: bool = False, caps: dict | None = None):
        """
        Start the heartbeat transmissions with the device.
            is_gateway: beat with the sub-device query where the gateway answers it.
            caps: gateway capabilities that outlive this connection.
        """
        caps = caps if caps is not None else {}

        async def keep_alive_loop(action):
            """Continuously send heart beat updates."""
            self.debug("Started keep alive loop.")
            fail_attempt = 0
            delta = 0
            while True:
                start = time.monotonic()
                try:
                    await asyncio.sleep(HEARTBEAT_INTERVAL - delta)
                    if not self.is_connected:
                        self.debug("Session already closed, stopping heartbeat")
                        return
                    await action()
                    fail_attempt = 0
                except asyncio.CancelledError:
                    self.debug("Stopped heartbeat loop")
                    break
                except asyncio.TimeoutError:
                    fail_attempt += 1
                    if fail_attempt >= 2:
                        self.debug("Heartbeat failed due to timeout, disconnecting")
                        break
                except Exception as ex:  # pylint: disable=broad-except
                    self.exception("Heartbeat failed (%s), disconnecting", ex)
                    break
                # Adjusts sleep time to maintain the heartbeat interval
                delta = (time.monotonic() - start) - HEARTBEAT_INTERVAL
                delta = max(0, min(delta, HEARTBEAT_INTERVAL))

            self.heartbeater = None
            if self.transport is not None:
                self.clean_up_session()

            self.debug("Stopped heartbeat loop")

        if self.heartbeater is None:
            # Prevent duplicates heartbeat task
            self.heartbeater = self.loop.create_task(
                keep_alive_loop(
                    (lambda: self.gateway_beat(caps)) if is_gateway else self.heartbeat
                )
            )

    def data_received(self, data):
        """Received data from device."""
        # self.debug("received data=%r", binascii.hexlify(data), force=True)
        self.heard = True
        self.dispatcher.add_data(data)

    def connection_lost(self, exc):
        """Disconnected from device."""
        self.debug("Connection lost: %s", exc, force=True)

        listener = self.listener and self.listener()
        self.clean_up_session()

        try:
            if listener is not None:
                listener.disconnected(exc or "Connection lost")
        except Exception:  # pylint: disable=broad-except
            self.exception("Failed to call disconnected callback")

    async def transport_write(self, data):
        """Write data on transport, ensure that no massive requests happen all at once."""
        async with self._write_lock:
            while self.last_command_sent < 0.050:
                await asyncio.sleep(0.010)

            self._last_command_sent = time.monotonic()
            self.transport.write(data)

    async def close(self):
        """Close connection and abort all outstanding listeners."""
        self.debug("Closing connection")
        self.clean_up_session()

        if self.heartbeater:
            await self.heartbeater

        if self._sub_devs_query_task:
            await self._sub_devs_query_task

    def clean_up_session(self):
        """Clean up session."""
        self.debug(f"Cleaning up session.")
        self.local_key = self.real_local_key

        if self.heartbeater:
            self.heartbeater.cancel()

        if self._sub_devs_query_task:
            self._sub_devs_query_task.cancel()

        if self.is_connected:
            self.transport.close()

        if self.dispatcher:
            self.dispatcher.abort()

    async def exchange_quick(self, payload, recv_retries):
        """Similar to exchange() but never retries sending and does not decode the response."""
        if not self.is_connected:
            self.debug("send quick failed, could not get socket: %s", payload)
            return None
        enc_payload = (
            self._encode_message(payload)
            if isinstance(payload, MessagePayload)
            else payload
        )
        # self.debug("Quick-dispatching message %s, seqno %s", binascii.hexlify(enc_payload), self.seqno)

        try:
            await self.transport_write(enc_payload)
        except (Exception, TimeoutError) as ee:  # pylint: disable=broad-except
            return self.clean_up_session()

        while recv_retries:
            try:
                seqno = MessageDispatcher.SESS_KEY_SEQNO
                msg = await self.dispatcher.wait_for(seqno, payload.cmd)
                # for 3.4 devices, we get the starting seqno with the SESS_KEY_NEG_RESP message
                self.seqno = msg.seqno
            except Exception:  # pylint: disable=broad-except
                msg = None
            if msg and len(msg.payload) != 0:
                return msg
            recv_retries -= 1
            if recv_retries == 0:
                self.debug(
                    "received null payload (%r) but out of recv retries, giving up", msg
                )
            else:
                self.debug(
                    "received null payload (%r), fetch new one - %s retries remaining",
                    msg,
                    recv_retries,
                )
        return None

    async def exchange(
        self,
        command: CMDType,
        dps: dict = None,
        nodeID: str = None,
        payload: dict = None,
    ):
        """Send and receive a message, returning response from device."""
        if not self.is_connected:
            return None

        # Sending is one request at a time: reading self.seqno, encoding
        # (which increments it), registering the listener and writing must be
        # atomic, or two exchanges end up waiting on the same sequence number,
        # and only one sub-device may renegotiate the session key. Waiting for
        # the reply is NOT under the lock: a sleeping Zigbee child takes ~20s
        # to answer, and holding the lock that long starved the heartbeat
        # until the hub closed the session (every one to two minutes on a
        # Zemismart M1 with seven battery children). Replies are matched by
        # sequence number, so they can be awaited concurrently.
        if nodeID:
            self._serves_subdevices = True
        # A status query of a sub-device for which DP ids are known, not one
        # that already is such a query.
        may_ask_by_dp_id = (
            command == CMDType.DP_QUERY
            and payload is None
            and self.version == 3.3
            and nodeID in self._cid_dps
        )
        if may_ask_by_dp_id and self.dev_type == "type_0d":
            return await self._query_by_dp_id(nodeID)
        by_dp_id = (
            payload is not None
            and command == CMDType.DP_QUERY
            and payload.cmd == CMDType.CONTROL_NEW
        )
        async with self._request_lock:
            if self.version >= 3.4 and self.real_local_key == self.local_key:
                self.debug("3.4 or 3.5 device: negotiating a new session key")
                negotiated = False
                try:
                    negotiated = await self._negotiate_session_key()
                finally:
                    # Also when the device hangs up, which cancels the caller.
                    self.handshake_failed = not negotiated
                if not negotiated:
                    return self.clean_up_session()

            self.debug(
                "Sending command %s (device type: %s) DPS: %s",
                command,
                self.dev_type,
                dps,
            )
            asked = payload  # None: built here, and built anew for a resend
            payload = payload or self._generate_payload(command, dps, nodeId=nodeID)
            real_cmd = payload.cmd
            dev_type = self.dev_type

            seqno = self.seqno

            if payload.cmd == CMDType.HEART_BEAT:
                seqno = MessageDispatcher.HEARTBEAT_SEQNO
            elif payload.cmd == CMDType.UPDATEDPS:
                seqno = MessageDispatcher.RESET_SEQNO
            elif payload.cmd == CMDType.LAN_EXT_STREAM:
                seqno = MessageDispatcher.SUB_DEVICE_QUERY_SEQNO

            enc_payload = self._encode_message(payload)
            query_cid = nodeID if command in QUERY_CMDS else None
            future = self.dispatcher.register(seqno, payload.cmd, cid=query_cid)
            if by_dp_id:
                self.dispatcher.dp_id_queries.add(seqno)

            try:
                await self.transport_write(enc_payload)
            except Exception:  # pylint: disable=broad-except
                self.dispatcher.discard(seqno)
                return self.clean_up_session()

        reply_timeout = TIMEOUT_REPLY_SUBDEVICE if nodeID else TIMEOUT_REPLY
        msg = await self.dispatcher.wait_future(
            future, seqno, payload.cmd, reply_timeout
        )
        if msg is None:
            self.debug("Wait was aborted for seqno %d", seqno)
            return None

        # TODO: Verify stuff, e.g. CRC sequence number?
        if (
            real_cmd in [CMDType.HEART_BEAT, CMDType.CONTROL, CMDType.CONTROL_NEW]
            and len(msg.payload) == 0
        ):
            # device may send messages with empty payload in response
            # to a HEART_BEAT or CONTROL or CONTROL_NEW command: consider them an ACK
            self.debug(f"ACK received for command {real_cmd}: ignoring: {msg.seqno}")
            return None
        payload = self._decode_payload(msg.payload)

        # Only a "data unvalid" reply decodes to None.
        if by_dp_id:
            if payload is None:
                self._dp_id_refused.add(nodeID)
            elif _values(payload):
                self._dp_id_query_works = True

        if payload is None and may_ask_by_dp_id:
            return await self._query_by_dp_id(nodeID)

        # Perform a new exchange (once) if we switched device type
        if dev_type != self.dev_type:
            self.debug(
                "Re-send %s due to device type change (%s -> %s)",
                command,
                dev_type,
                self.dev_type,
            )
            return await self.exchange(command, dps, nodeID=nodeID, payload=asked)
        return payload

    async def _query_by_dp_id(self, cid: str):
        """Ask a sub-device's state by naming its DPs, with no value for any.

        Some 3.3 hubs answer every plain status query "data unvalid". This is the
        query 3.3 "type_0d" devices are asked with: CONTROL_NEW listing the DPs,
        each null, so it sets nothing. Returns the reply without its null values,
        or None if it brought no value of this sub-device.
        """
        if cid in self._cid_dps_silent:
            return None
        dps = {dp: None for dp in self._cid_dps[cid]}
        dev_type, self.dev_type = self.dev_type, "type_0d"
        try:
            payload = self._generate_payload(CMDType.DP_QUERY, dps, nodeId=cid)
        finally:
            self.dev_type = dev_type
        try:
            reply = await self.exchange(CMDType.DP_QUERY, nodeID=cid, payload=payload)
        except TimeoutError:
            # Do not wait for it again on this connection.
            self._cid_dps_silent.add(cid)
            return None
        if not isinstance(reply, dict) or reply.get("cid", cid) != cid:
            return None
        if not isinstance(reply.get("dps"), dict):
            return None
        values = {dp: v for dp, v in reply["dps"].items() if v is not None}
        return {**reply, "cid": cid, "dps": values} if values else None

    def may_ask_plainly(self, cid: str) -> bool:
        """Whether a plain status query is the one thing left to try for `cid`.

        A 3.3 hub that answers "data unvalid" to the sub-device list query has
        its sub-devices asked by DP id only. This is for one that refuses that
        as well: it said so for this sub-device, no sub-device returned a value
        that way, and nothing else is known about this one.
        """
        return (
            self.is_connected
            and self.version == 3.3
            and self.dev_type == "type_0d"
            and not self._dp_id_query_works
            and cid in self._dp_id_refused
            and not self.dps_cache.get(cid)
        )

    async def plain_status(self, cid: str) -> dict:
        """Ask one sub-device the plain way; {} if that is refused as well.

        Changes nothing about how this connection asks. TimeoutError: no answer.
        The answer is no "dp triggered" event: it may hold the last press of a
        scene button, read again after every reconnect.
        """
        self._plainly_asked.add(cid)
        dev_type, self.dev_type = self.dev_type, "type_0a"
        try:
            payload = self._generate_payload(CMDType.DP_QUERY, nodeId=cid)
        finally:
            self.dev_type = dev_type
        reply = await self.exchange(CMDType.DP_QUERY, nodeID=cid, payload=payload)
        self.dispatched_dps = {}
        if not isinstance(reply, dict) or reply.get("cid", cid) != cid:
            return {}
        if values := _values(reply):
            # What was reported in the meantime is at least as recent.
            self.dps_cache[cid] = {**values, **self.dps_cache.get(cid, {})}
        return self.dps_cache.get(cid, {})

    async def status(self, cid=None):
        """Return device status."""
        status: dict = await self.exchange(command=CMDType.DP_QUERY, nodeID=cid)

        self.dps_cache.setdefault("parent", {})
        if status and "dps" in status:
            # Merged, not replaced: a query can be answered by a pushed report
            # that carries only the data points that changed.
            self.dps_cache.setdefault(status.get("cid", "parent"), {}).update(
                status["dps"]
            )

        return self.dps_cache.get(cid or "parent", {})

    async def heartbeat(self):
        """Send a heartbeat message."""
        return await self.exchange(CMDType.HEART_BEAT)

    async def reset(self, dpIds=None, cid=None):
        """Send a reset message (3.3 only)."""
        if self.version == 3.3:
            self.dev_type = "type_0a"
            self.debug("reset switching to dev_type %s", self.dev_type)
            return await self.exchange(CMDType.UPDATEDPS, dpIds, nodeID=cid)

        return True

    def set_updatedps_list(self, update_list):
        """Set the DPS to be requested with the update command."""
        self.dps_whitelist = update_list

    async def update_dps(self, dps=None, cid=None):
        """
        Request device to update index.

        Args:
            dps([int]): list of dps to update, default=detected&whitelisted
        """
        if self.version in UPDATE_DPS_LIST and self.is_connected:
            if dps is None:
                if not self.dps_cache:
                    await self.detect_available_dps(cid=cid)
                if self.dps_cache:
                    if cid and cid in self.dps_cache:
                        dps = [int(dp) for dp in self.dps_cache[cid]]
                    else:
                        dps = [int(dp) for dp in self.dps_cache["parent"]]
                    # filter non whitelisted dps
                    dps = list(set(dps).intersection(set(self.dps_whitelist)))
            payload = self._generate_payload(CMDType.UPDATEDPS, dps, nodeId=cid)
            enc_payload = self._encode_message(payload)
            await self.transport_write(enc_payload)
        return True

    async def set_dp(self, value, dp_index, cid=None):
        """
        Set value (may be any type: bool, int or string) of any dps index.

        Args:
            dp_index(int):   dps index to set
            value: new value for the dps index
        """
        return await self.exchange(CMDType.CONTROL, {str(dp_index): value}, nodeID=cid)

    async def set_dps(self, dps, cid=None):
        """Set values for a set of datapoints."""
        return await self.exchange(CMDType.CONTROL, dps, nodeID=cid)

    async def subdevices_query(self):
        """Request a list of sub-devices and their status."""
        # Return payload: {"online": [cid1, ...], "offline": [cid2, ...]}
        # "nearby": [cids, ...] can come in payload.
        payload = self._generate_payload(
            CMDType.LAN_EXT_STREAM,
            rawData={"cids": []},
            reqType="subdev_online_stat_query",
        )

        return await self.exchange(command=CMDType.LAN_EXT_STREAM, payload=payload)

    async def detect_available_dps(self, cid=None):
        """Return which datapoints are supported by the device."""
        # type_0d devices need a sort of bruteforce querying in order to detect the
        # list of available dps experience shows that the dps available are usually
        # in the ranges [1-25] and [100-110] need to split the bruteforcing in
        # different steps due to request payload limitation (max. length = 255)

        if cid:
            # A gateway answers a cid query with that child's complete DP set,
            # so the range brute force below (which exists for devices that
            # only return the DPs they were asked for) would just repeat the
            # same query four times per sub-device.
            if data := await self.status(cid=cid):
                return data

        ranges = [(2, 11), (11, 21), (21, 31), (100, 111)]

        for dps_range in ranges:
            # dps 1 must always be sent, otherwise it might fail in case no dps is found
            # in the requested range
            self.dps_to_request = {"1": None}
            self.add_dps_to_request(range(*dps_range))
            data = await self.status(cid=cid)
            if cid and cid in data:
                self.dps_cache.update({cid: data[cid]})
            elif not cid and "parent" in data:
                self.dps_cache.update({"parent": data["parent"]})

            if self.dev_type == "type_0a" and not cid:
                return self.dps_cache.get("parent", {})

        return self.dps_cache.get(cid or "parent", {})

    def add_dps_to_request(self, dp_indicies, cid=None):
        """Add a datapoint (DP) to be included in requests.

        With `cid`, they are also remembered as that sub-device's DPs, which lets
        it be asked by DP id (see _query_by_dp_id).
        """
        if cid and not isinstance(dp_indicies, int):
            ids = {str(dp) for dp in dp_indicies}
            ids.update(self._cid_dps.get(cid, ()))
            if ids := sorted((i for i in ids if i.isdigit() and i != "0"), key=int):
                self._cid_dps[cid] = ids
        if isinstance(dp_indicies, int):
            self.dps_to_request[str(dp_indicies)] = None
        else:
            self.dps_to_request.update({str(index): None for index in dp_indicies})

    @property
    def key_in_doubt(self) -> bool:
        """Nothing on this connection was readable with the local key.

        Either the device stayed completely silent, or it only sent payloads that
        could not be read: both are what a device does after it was paired again.
        Protocol 3.4 and later prove the key in the session handshake.
        """
        if self.version >= 3.4 or self.readable:
            return False
        return self.unreadable or not self.heard

    @property
    def key_proven(self) -> bool:
        """This open connection shows that the device uses the local key.

        3.4 and later: a session key was negotiated with it. Before that: the
        last payload was readable with it, and not long ago, because a device
        paired again without dropping the connection may just fall silent.
        (3.1 also sends plain JSON, which proves nothing.)
        """
        if not self.is_connected or self.version < 3.2:
            return False
        if self.version >= 3.4:
            return self.local_key != self.real_local_key
        return (
            self._key_read_at is not None
            and time.monotonic() - self._key_read_at < KEY_PROOF_AGE
        )

    @property
    def other_key_seen(self) -> bool:
        """The device answered, and used a key that is not the local key.

        Unlike key_in_doubt and handshake_failed, this is never the result of
        silence, a dropped connection or a device that is busy or full. 3.4 and
        later: it answered the handshake under another key. 3.2/3.3: it sent
        something encrypted that the local key does not open, and nothing on
        this connection was readable.
        """
        return self._other_key_seen and not self.readable

    def _is_sealed_with_another_key(self, payload: bytes) -> bool:
        """Whether a 3.2/3.3 payload is AES data that the local key does not open.

        With the right key the padding is always correct; with another one it is
        by chance, about once in 255 times. Text sent in the clear, or a payload
        that is not whole blocks, says nothing.
        """
        if not payload or len(payload) % 16 or all(9 <= b < 127 for b in payload):
            return False
        decryptor = AESCipher(self.real_local_key).cipher.decryptor()
        data = decryptor.update(payload) + decryptor.finalize()
        pad = data[-1]
        return not 1 <= pad <= 16 or data[-pad:] != bytes([pad]) * pad

    def _note_payload(self, readable: bool):
        """Keep what a received payload tells about the local key."""
        if readable:
            self.readable = True
            self._key_read_at = time.monotonic()
        else:
            self.unreadable = True
            self._key_read_at = None

    def _decode_payload(self, payload):
        cipher = AESCipher(self.local_key)
        received = bool(payload)

        if self.version == 3.4:
            # 3.4 devices encrypt the version header in addition to the payload
            try:
                # self.debug("decrypting=%r", payload)
                payload = cipher.decrypt(payload, False, decode_text=False)
            except Exception as ex:
                self.debug(
                    "incomplete payload=%r with len:%d (%s)", payload, len(payload), ex
                )
                return self.error_json(ERR_PAYLOAD)

            # self.debug("decrypted 3.x payload=%r", payload)

        if payload.startswith(PROTOCOL_VERSION_BYTES_31):
            # Received an encrypted payload
            # Remove version header
            payload = payload[len(PROTOCOL_VERSION_BYTES_31) :]
            # Decrypt payload
            # Remove 16-bytes of MD5 hexdigest of payload
            payload = cipher.decrypt(payload[16:])
        elif self.version >= 3.2:  # 3.2 or 3.3 or 3.4
            # Trim header for non-default device type
            if payload.startswith(self.version_bytes):
                payload = payload[len(self.version_header) :]
                # self.debug("removing 3.x=%r", payload)
            elif self.dev_type == "type_0d" and (len(payload) & 0x0F) != 0:
                payload = payload[len(self.version_header) :]
                # self.debug("removing type_0d 3.x header=%r", payload)

            if self.version < 3.4:
                if self._is_sealed_with_another_key(payload):
                    self._other_key_seen = True
                try:
                    # self.debug("decrypting=%r", payload)
                    payload = cipher.decrypt(payload, False)
                except Exception as ex:
                    self.debug(
                        "incomplete payload=%r with len:%d (%s)",
                        payload,
                        len(payload),
                        ex,
                    )
                    if received:
                        self._note_payload(readable=False)
                    return self.error_json(ERR_PAYLOAD)

                # self.debug("decrypted 3.x payload=%r", payload)
                # Try to detect if type_0d found

            if not isinstance(payload, str):
                try:
                    payload = payload.decode()
                except Exception as ex:
                    self.debug("payload was not string type and decoding failed")
                    return self.error_json(ERR_JSON, payload)

            if "data unvalid" in payload:  # codespell:ignore
                self.data_unvalid_seen = True
                self._note_payload(readable=True)
                # On a gateway the reply concerns one sub-device, and some hubs
                # answer this way when polled without a cid. Switching the whole
                # shared connection to type_0d would change how every other
                # sub-device is queried (tinytuya disables the detection for
                # gateways for the same reason).
                if self.version == 3.3 and not self._serves_subdevices:
                    self.dev_type = "type_0d"
                    self.debug(
                        "'data unvalid' error detected: switching to dev_type %r",
                        self.dev_type,
                    )
                return None
        elif not payload.startswith(b"{"):
            self.debug("Unexpected payload=%r", payload)
            return self.error_json(ERR_PAYLOAD, payload)

        if not isinstance(payload, str):
            payload = payload.decode()
        self.debug("Deciphered data = %r", payload)
        try:
            json_payload = json.loads(payload)
            self._note_payload(readable=True)
        except Exception as ex:
            json_payload = self.error_json(ERR_JSON, payload)
            # A wrong key can also "decrypt" to nothing, or to noise.
            if received:
                self._note_payload(readable=False)

            if "devid not" in payload:  # DeviceID Not found.
                raise ValueError(f"DeviceID [{self.id}] Not found")
            # else:
            #     raise DecodeError(
            #         f"[{self.id}]: could not decrypt data: wrong local_key? (exception: {ex}, payload: {payload})"
            #     )
            # json_payload = self.error_json(ERR_JSON, payload)

        # v3.4 stuffs it into {"data":{"dps":{"1":true}}, ...}
        if (
            "dps" not in json_payload
            and "data" in json_payload
            and "dps" in json_payload["data"]
        ):
            json_payload["dps"] = json_payload["data"]["dps"]

            if "cid" in json_payload["data"]:
                json_payload["cid"] = json_payload["data"]["cid"]

        # We will store the payload to trigger an event in HA.
        if "dps" in json_payload:
            self.dispatched_dps = json_payload["dps"]
        return json_payload

    async def _negotiate_session_key(self):
        self.remote_nonce = b""
        self.local_key = self.real_local_key
        self.dispatcher.local_key = self.real_local_key

        rkey = None
        try:
            rkey = await self.exchange_quick(
                MessagePayload(CMDType.SESS_KEY_NEG_START, self.local_nonce), 2
            )
        except Exception:  # never swallow a CancelledError: timeouts rely on it
            # Device may instantly disconnect if we sent send wrong localkey.
            if not self.is_connected:
                raise ConnectionAbortedError(
                    "Session key negotiation failed on step 1: the device closed "
                    "the connection. Usual causes: wrong local key, or the device "
                    "already serves its maximum number of local clients (Smart "
                    "Life app in LAN mode, another integration, a debug script)"
                )

        if not rkey or not isinstance(rkey, TuyaMessage) or len(rkey.payload) < 48:
            # error
            self.debug("session key negotiation failed on step 1")

            return False

        if rkey.cmd != CMDType.SESS_KEY_NEG_RESP:
            self.debug(
                "session key negotiation step 2 returned wrong command: %d", rkey.cmd
            )
            return False

        # It answered; its frame is signed with the key it uses. Taken back below
        # if its proof of the key is right after all.
        self._other_key_seen = not rkey.crc_good

        payload = rkey.payload
        if self.version == 3.4:
            try:
                # self.debug("decrypting %r using %r", payload, self.real_local_key)
                cipher = AESCipher(self.real_local_key)
                payload = cipher.decrypt(payload, False, decode_text=False)
            except Exception as ex:
                self.debug(
                    "session key step 2 decrypt failed, payload=%r with len:%d (%s)",
                    payload,
                    len(payload),
                    ex,
                )
                return False

        self.debug("decrypted session key negotiation step 2: payload=%r", payload)

        if len(payload) < 48:
            self.debug("session key negotiation step 2 failed, too short response")
            return False

        self.remote_nonce = payload[:16]
        hmac_check = hmac.new(self.local_key, self.local_nonce, sha256).digest()

        if not hmac.compare_digest(hmac_check, payload[16:48]):
            self.debug("session key negotiation step 2 failed HMAC check")
            return False
        self._other_key_seen = False

        # self.debug("session local nonce: %r remote nonce: %r", self.local_nonce, self.remote_nonce)
        rkey_hmac = hmac.new(self.local_key, self.remote_nonce, sha256).digest()
        await self.exchange_quick(
            MessagePayload(CMDType.SESS_KEY_NEG_FINISH, rkey_hmac), None
        )

        self.local_key = bytes(
            [a ^ b for (a, b) in zip(self.local_nonce, self.remote_nonce)]
        )
        # self.debug("Session nonce XOR'd: %r" % self.local_key)

        cipher = AESCipher(self.real_local_key)
        if self.version == 3.4:
            self.local_key = self.dispatcher.local_key = cipher.encrypt(
                self.local_key, False, pad=False
            )
        else:
            iv = self.local_nonce[:12]
            self.debug("Session IV: %r", iv)
            self.local_key = self.dispatcher.local_key = cipher.encrypt(
                self.local_key, use_base64=False, pad=False, iv=iv
            )[12:28]

        self.debug("Session key negotiation succeeded")
        return True

    # adds protocol header (if needed) and encrypts
    def _encode_message(self, msg: MessagePayload):
        hmac_key = None
        iv = None
        payload = msg.payload
        self.cipher = AESCipher(self.local_key)

        if self.version >= 3.4:
            hmac_key = self.local_key
            if msg.cmd not in NO_PROTOCOL_HEADER_CMDS:
                # add the 3.x header
                payload = self.version_header + payload
            self.debug("final payload for cmd %r: %r", msg.cmd, payload)

            if self.version >= 3.5:
                iv = True
                # seqno cmd retcode payload crc crc_good, prefix, iv
                msg = TuyaMessage(
                    self.seqno,
                    msg.cmd,
                    None,
                    payload,
                    0,
                    True,
                    Affix.prefix_6699.value,
                    True,
                )
                self.seqno += 1  # increase message sequence number
                data = parser.pack_message(msg, hmac_key=self.local_key)
                self.debug("payload encrypted=%r", binascii.hexlify(data))
                return data

            payload = self.cipher.encrypt(payload, False)
        elif self.version >= 3.2:
            # expect to connect and then disconnect to set new
            payload = self.cipher.encrypt(payload, False)
            if msg.cmd not in NO_PROTOCOL_HEADER_CMDS:
                # add the 3.x header
                payload = self.version_header + payload
        elif msg.cmd == CMDType.CONTROL:
            # need to encrypt
            payload = self.cipher.encrypt(payload)
            preMd5String = (
                b"data="
                + payload
                + b"||lpv="
                + PROTOCOL_VERSION_BYTES_31
                + b"||"
                + self.local_key
            )
            m = md5()
            m.update(preMd5String)
            hexdigest = m.hexdigest()
            # some tuya libraries strip 8: to :24
            payload = (
                PROTOCOL_VERSION_BYTES_31
                + hexdigest[8:][:16].encode("latin1")
                + payload
            )

        self.cipher = None
        msg = TuyaMessage(
            self.seqno, msg.cmd, 0, payload, 0, True, Affix.prefix_55aa.value, False
        )
        self.seqno += 1  # increase message sequence number
        buffer = parser.pack_message(msg, hmac_key=hmac_key)
        # self.debug("payload encrypted with key %r => %r", self.local_key, binascii.hexlify(buffer))
        return buffer

    def _generate_payload(
        self,
        command: CMDType,
        data: dict = None,
        gwId: str = None,
        devId: str = None,
        uid: str = None,
        nodeId: str = None,
        rawData: dict = None,
        reqType: str = None,
    ):
        """
        Generate the payload to be sent.

        Args:
            command (str): The type of command (must be a key from `payload_dict`).
            data (dict, optional): Payload data, typically assigned to the 'dps' field.
            gwId (str, optional): Gateway ID.
            devId (str, optional): Device ID.
            uid (str, optional): User ID.
            nodeId (str, optional): Sub-device node ID.
            rawData (str, optional): Overrides the 'data' field in the payload.
            reqType (str, optional): Request type, used for gateway-level commands.
        """
        json_data = command_override = None

        # Create a deep copy of payload_dict. otherwise, the original references will be overwritten
        def deepcopy_dict(_dict: dict):
            output = _dict.copy()
            for key, value in output.items():
                output[key] = deepcopy_dict(value) if isinstance(value, dict) else value
            return output

        payloads = deepcopy_dict(payload_dict)

        if command in payloads[self.dev_type]:
            if "command" in payloads[self.dev_type][command]:
                json_data = payloads[self.dev_type][command]["command"].copy()
            if "command_override" in payloads[self.dev_type][command]:
                command_override = payloads[self.dev_type][command]["command_override"]

        if self.dev_type != "type_0a":
            if (
                json_data is None
                and command in payloads["type_0a"]
                and "command" in payloads["type_0a"][command]
            ):
                json_data = payloads["type_0a"][command]["command"].copy()
            if (
                command_override is None
                and command in payloads["type_0a"]
                and "command_override" in payloads["type_0a"][command]
            ):
                command_override = payloads["type_0a"][command]["command_override"]

        if command_override is None:
            command_override = command
        if json_data is None:
            # I have yet to see a device complain about included but unneeded attribs, but they *will*
            # complain about missing attribs, so just include them all unless otherwise specified
            json_data = {"gwId": "", "devId": "", "uid": "", "t": "", "cid": ""}

        if "gwId" in json_data:
            json_data["gwId"] = gwId if gwId is not None else self.id
        if "devId" in json_data:
            json_data["devId"] = devId if devId is not None else self.id
        if "uid" in json_data:
            json_data["uid"] = uid if uid is not None else self.id
        if "cid" in json_data:
            if nodeId:
                json_data["cid"] = nodeId
                # for <= 3.3 we don't need `gwID`, `devID` and `uid` in payload.
                if command in (CMDType.CONTROL, CMDType.DP_QUERY):
                    for k in ("gwId", "devId", "uid"):
                        json_data.pop(k, None)
            else:
                del json_data["cid"]
        if "data" in json_data and "cid" in json_data["data"]:
            # "cid" is inside "data" For 3.4 and 3.5 versions.
            if nodeId:
                json_data["data"]["cid"] = nodeId
            else:
                del json_data["data"]["cid"]
        if rawData is not None and "data" in json_data:
            json_data["data"] = rawData
        elif data is not None:
            if "dpId" in json_data:
                json_data["dpId"] = data
            elif "data" in json_data:
                json_data["data"]["dps"] = data  # We don't want to remove CID
            else:
                json_data["dps"] = data
        elif self.dev_type == "type_0d" and command == CMDType.DP_QUERY:
            json_data["dps"] = self.dps_to_request
        if reqType and "reqType" in json_data:
            json_data["reqType"] = reqType
        if "t" in json_data:
            t = time.time()
            json_data["t"] = int(t) if json_data["t"] == "int" else str(int(t))

        payload = json.dumps(json_data, separators=(",", ":")) if json_data else ""

        self.debug("Sending payload: %s", payload)
        return MessagePayload(command_override, payload.encode())

    def enable_debug(self, enable=False, friendly_name=None):
        """Enable the debug logs for the device."""
        self.set_logger(_LOGGER, self.id, enable, friendly_name)
        self.dispatcher.set_logger(_LOGGER, self.id, enable, friendly_name)

    @property
    def is_connected(self):
        return self.transport and not self.transport.is_closing()

    @property
    def last_command_sent(self):
        """Return last command sent by seconds"""
        return time.monotonic() - self._last_command_sent

    def __repr__(self):
        """Return internal string representation of object."""
        return self.id


async def connect(
    address: str,
    device_id: str,
    local_key: str,
    protocol_version: float,
    enable_debug: bool,
    listener=None,
    port=6668,
    timeout=TIMEOUT_CONNECT,
):
    """Connect to a device."""
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(timeout):
            _, protocol = await loop.create_connection(
                lambda: TuyaProtocol(
                    device_id,
                    local_key,
                    protocol_version,
                    enable_debug,
                    listener or EmptyListener(),
                ),
                address,
                port,
            )
    # Assuming the connect timed out then then the host isn't reachable.
    except (OSError, TimeoutError) as ex:
        if ex.errno == errno.EHOSTUNREACH or isinstance(ex, TimeoutError):
            raise OSError(
                errno.EHOSTUNREACH,
                os.strerror(errno.EHOSTUNREACH) + f" ('{address}', '{port}')",
            )
        raise ex
    except (Exception, asyncio.CancelledError) as ex:
        raise ex
    except:
        raise Exception(f"The host refused to connect")

    return protocol
