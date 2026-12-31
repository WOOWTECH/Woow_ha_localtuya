"""Glue between the integration and the key broker client (relay mode).

Everything that touches `core.relay_api` goes through here, so the client class
is obtained in exactly one place (`create_relay_api`).
"""

from __future__ import annotations

import asyncio
import copy
import ipaddress
import json
import logging
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from homeassistant.const import CONF_DEVICES, CONF_HOST
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .const import (
    CLOUD_MODE_RELAY,
    CONF_CLOUD_MODE,
    CONF_GATEWAY_ID,
    CONF_GATEWAYS,
    CONF_LOCAL_KEY,
    CONF_NODE_ID,
    CONF_RELAY_ACCOUNT,
    CONF_RELAY_TAG,
    CONF_RELAY_URL,
    DEFAULT_RELAY_URL,
)
from .core.relay_api import (
    ERR_MONTHLY_QUOTA,
    REFUSED_REFRESH_INTERVAL,
    RelayCloudApi,
    RelayError,
    is_secure_url,
)

_LOGGER = logging.getLogger(__name__)

# Cloudflare rejects the default Python user agent, so the client names itself.
try:
    _VERSION = json.loads(Path(__file__).with_name("manifest.json").read_text())[
        "version"
    ]
except (OSError, ValueError, KeyError):
    _VERSION = "unknown"
USER_AGENT = f"WoowtechHome-LocalTuya/{_VERSION}"

# A success is trusted for this long: a gateway that is merely switched off makes
# every child retry every few seconds, and none of those retries needs the broker.
REFRESH_INTERVAL_OK = 300
# After a failure, wait out what the failure means before asking again.
REFRESH_BACKOFF = {
    # The tag/account no longer match, so asking again cannot help. This is the
    # normal state once the tag is taken off the gateway name, as advised: the
    # first wait, which then doubles up to UNCHANGED_BACKOFF_MAX.
    "verification_failed": REFUSED_REFRESH_INTERVAL,
    "locked": 900,  # the broker locks a gateway for 15 minutes
}
REFRESH_BACKOFF_DEFAULT = 60
# The broker, or Tuya behind it, is failing. Every gateway of every home shares
# one Tuya quota, so the wait doubles while this goes on.
_FAILING_UPSTREAM = ("upstream_error", "verification_unavailable")
UPSTREAM_BACKOFF_MAX = 3600
# An answer with the key already in use means a new key is not the cure, as for a
# sub-device that never answers: the next question waits twice as long each time.
UNCHANGED_BACKOFF_MAX = 6 * 3600
# A device that had been working may end that wait early, but only this often, so
# that a flapping one cannot undo it. While those early questions keep bringing
# the same key, the gap between them doubles, up to UNCHANGED_BACKOFF_MAX.
EARLY_REFRESH_INTERVAL = 3600

# How long "Add new device" waits for the current list.
LIST_WAIT = 10

# Broker error code -> config-flow error key (see strings.json). The three
# verification factors share one answer on purpose: the broker never says which
# one failed, and neither do we.
_FORM_ERRORS = {
    "bad_request": "invalid_input",
    "verification_failed": "verification_failed",
    "locked": "locked",
    "verification_unavailable": "verification_unavailable",
    "upstream_error": "upstream_error",
    "network": "network_error",
    ERR_MONTHLY_QUOTA: "monthly_quota",
}

# In hass.data: what the broker refused, and when. Kept across reloads: saving one
# gateway reloads them all, and asking about the others again each time would use
# up the few failures the broker allows before it locks a gateway.
DATA_REFUSED = "localtuya_relay_refused"
# Likewise that this month's shared quota is used up, and until when.
DATA_QUOTA = "localtuya_relay_quota"

_GATEWAY_ID_RE = re.compile(r"^[A-Za-z0-9]{16,32}$")
_TAG_RE = re.compile(r"^[A-Za-z0-9]{12,32}$")


def create_relay_api(hass, base_url: str, gateways: list[dict] | None = None):
    """Return the broker client. The only place the real class is constructed."""
    return RelayCloudApi(
        async_get_clientsession(hass),
        base_url,
        gateways=gateway_records(gateways or []),
        user_agent=USER_AGENT,
        refused=hass.data.setdefault(DATA_REFUSED, {}),
        quota=hass.data.setdefault(DATA_QUOTA, {}),
    )


def is_relay_entry(data) -> bool:
    """Whether a config entry's data selects the key broker instead of cloud credentials."""
    return data.get(CONF_CLOUD_MODE) == CLOUD_MODE_RELAY


def gateway_records(gateways: list[dict]) -> list[dict]:
    """The three broker-facing values per gateway; the LAN IP stays on our side."""
    return [
        {
            CONF_GATEWAY_ID: gw[CONF_GATEWAY_ID],
            CONF_RELAY_ACCOUNT: gw[CONF_RELAY_ACCOUNT],
            CONF_RELAY_TAG: gw[CONF_RELAY_TAG],
        }
        for gw in gateways
    ]


def relay_url_of(data) -> str:
    """The broker address a relay entry uses."""
    return data.get(CONF_RELAY_URL) or DEFAULT_RELAY_URL


def form_error(ex: Exception) -> str:
    """Map a broker error to a form error key, whatever the client raised."""
    return _FORM_ERRORS.get(getattr(ex, "code", None), "unknown")


def quota_date(available_at: datetime | None) -> str:
    """The date and time for the quota messages, in Home Assistant's time zone."""
    if available_at is None:
        return ""
    # Rounded up: a minute early would be refused again.
    local = dt_util.as_local(available_at + timedelta(seconds=59))
    return local.strftime("%Y-%m-%d %H:%M")


def normalize_relay_url(url: str) -> str | None:
    """Return the broker URL without a trailing slash, or None if it is unusable."""
    url = (url or "").strip().rstrip("/")
    if not is_secure_url(url):
        return None
    parts = urlsplit(url)
    if parts.query or parts.fragment:
        return None
    return url


def clean_gateway_input(user_input: dict) -> tuple[dict, str | None]:
    """Normalise the four inputs; return (record, error key or None).

    These are format checks only, on public rules (the broker applies the same
    ones): they say nothing about whether the values match a real gateway.
    """
    gateway_id = str(user_input.get(CONF_GATEWAY_ID, "")).strip()
    account = str(user_input.get(CONF_RELAY_ACCOUNT, "")).strip()
    # Installers copy the tag out of "客廳網關 #7Kq9mP2xLd4Z", hash included.
    tag = str(user_input.get(CONF_RELAY_TAG, "")).strip().lstrip("#")
    host = str(user_input.get(CONF_HOST, "")).strip()
    record = {
        CONF_GATEWAY_ID: gateway_id,
        CONF_RELAY_ACCOUNT: account,
        CONF_RELAY_TAG: tag,
        CONF_HOST: host,
    }
    if not (
        _GATEWAY_ID_RE.match(gateway_id)
        and _TAG_RE.match(tag)
        and len(set(tag)) >= 8
        and 3 <= len(account) <= 120
    ):
        return record, "invalid_input"
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return record, "invalid_host"
    return record, None


def merge_relay_gateway(data: dict, record: dict, result: dict) -> dict:
    """Return `data` with one onboarded gateway merged in (a copy; `data` is untouched).

    Adding a gateway that is already there replaces its record: that is how an
    installer's re-pair (new key) or a renamed tag is applied. The children
    already configured follow the gateway's new key and address.
    """
    new = copy.deepcopy(dict(data))
    gw_id = record[CONF_GATEWAY_ID]
    gateways = [g for g in new.get(CONF_GATEWAYS, []) if g[CONF_GATEWAY_ID] != gw_id]
    gateways.append(dict(record))
    new[CONF_GATEWAYS] = gateways
    devices = new.setdefault(CONF_DEVICES, {})
    for dev in devices.values():
        if dev.get(CONF_GATEWAY_ID) == gw_id:
            dev[CONF_LOCAL_KEY] = result["local_key"]
            dev[CONF_HOST] = record[CONF_HOST]
    devices.update(result["devices"])
    return new


def gateway_members(data: dict, gateway_id: str) -> list[str]:
    """Ids of the configured devices that hang off one gateway of a relay entry.

    A sub-device added by hand may carry no gateway id; it is this gateway's if
    it is reached at this gateway's IP address.
    """
    host = next(
        (
            g.get(CONF_HOST)
            for g in data.get(CONF_GATEWAYS, [])
            if g[CONF_GATEWAY_ID] == gateway_id
        ),
        None,
    )
    return [
        dev_id
        for dev_id, dev in data.get(CONF_DEVICES, {}).items()
        if dev_id == gateway_id
        or dev.get(CONF_GATEWAY_ID) == gateway_id
        or (
            host
            and not dev.get(CONF_GATEWAY_ID)
            and dev.get(CONF_NODE_ID)
            and dev.get(CONF_HOST) == host
        )
    ]


def parent_gateway_id(data: dict, dev_id: str) -> str | None:
    """Tuya id of the gateway a configured sub-device hangs off, else None.

    In relay mode that is one of the entry's gateways; otherwise it is a
    gateway that is itself a configured device. The sub-device whose settings
    the shared connection borrows is neither: it is nobody's parent.
    """
    devices = data.get(CONF_DEVICES, {})
    config = devices.get(dev_id, {})
    if not config.get(CONF_NODE_ID):
        return None
    if is_relay_entry(data):
        for gateway in data.get(CONF_GATEWAYS, []):
            gw_id = gateway[CONF_GATEWAY_ID]
            if config.get(CONF_GATEWAY_ID) == gw_id or (
                not config.get(CONF_GATEWAY_ID)
                and config.get(CONF_HOST) == gateway.get(CONF_HOST)
            ):
                return gw_id
    return next(
        (
            other_id
            for other_id, other in devices.items()
            if not other.get(CONF_NODE_ID)
            and other.get(CONF_HOST) == config.get(CONF_HOST)
        ),
        None,
    )


def typed_key_targets(data: dict) -> dict[str, dict]:
    """The gateways of an entry whose key can be typed in, with who uses it.

    {choice: {"host", "gateway_id" (None if unknown), "members" (device ids)}}
    A relay entry records its gateways. The sub-devices that belong to none of
    those (every one, in an entry without the key service) are taken together by
    IP address, which is how they share a connection; the gateway may itself be
    a device of the entry.
    """
    devices = data.get(CONF_DEVICES, {})
    targets = {}
    for gateway in data.get(CONF_GATEWAYS, []) if is_relay_entry(data) else []:
        gw_id = gateway[CONF_GATEWAY_ID]
        if members := gateway_members(data, gw_id):
            targets[gw_id] = {
                "host": gateway.get(CONF_HOST),
                "gateway_id": gw_id,
                "members": members,
            }
    taken = {dev_id for target in targets.values() for dev_id in target["members"]}
    rest = {i: dev for i, dev in devices.items() if i not in taken}
    for host in {
        dev[CONF_HOST]: None for dev in rest.values() if dev.get(CONF_NODE_ID)
    }:
        here = {i: dev for i, dev in rest.items() if dev.get(CONF_HOST) == host}
        named = [i for i, dev in here.items() if not dev.get(CONF_NODE_ID)] + [
            dev[CONF_GATEWAY_ID] for dev in here.values() if dev.get(CONF_GATEWAY_ID)
        ]
        # One with an outdated IP address: the same gateway id and the same key.
        used = {
            (dev[CONF_GATEWAY_ID], dev.get(CONF_LOCAL_KEY))
            for dev in here.values()
            if dev.get(CONF_GATEWAY_ID)
        }
        targets[host] = {
            "host": host,
            "gateway_id": named[0] if named else None,
            "members": [
                i
                for i, dev in rest.items()
                if i in here
                or (dev.get(CONF_GATEWAY_ID), dev.get(CONF_LOCAL_KEY)) in used
            ],
        }
    return targets


def store_typed_key(data: dict, target: dict, local_key: str) -> dict:
    """Return `data` with the key set for every member of a target (a copy)."""
    new = copy.deepcopy(dict(data))
    for dev_id in target["members"]:
        new[CONF_DEVICES][dev_id][CONF_LOCAL_KEY] = local_key
    return new


def remove_relay_gateway(data: dict, gateway_id: str) -> dict:
    """Return `data` without one gateway and its devices (a copy).

    The gateway's record (account, tag, IP) goes with it; every other gateway
    and device is left as it was.
    """
    new = copy.deepcopy(dict(data))
    for dev_id in gateway_members(data, gateway_id):
        new[CONF_DEVICES].pop(dev_id, None)
    new[CONF_GATEWAYS] = [
        g for g in new.get(CONF_GATEWAYS, []) if g[CONF_GATEWAY_ID] != gateway_id
    ]
    return new


async def refresh_device_list(api) -> None:
    """Refresh the broker-backed device list without ever raising."""
    try:
        await api.async_get_devices_list(force_update=True)
        await api.async_wait_idle()  # one that was already on its way
    except RelayError as ex:
        _LOGGER.info("Key service refresh failed: %s", getattr(ex, "code", "error"))
    except Exception as ex:  # pylint: disable=broad-except
        _LOGGER.info("Key service refresh failed: %s", type(ex).__name__)


async def update_device_list(hass, api) -> str | None:
    """Ask for the current list, to add a device from it.

    Returns why it may lack devices, as a form error key, else None. A request
    that takes too long goes on, and its answer is there the next time.
    """
    task = hass.async_create_task(refresh_device_list(api))
    await asyncio.wait([task], timeout=LIST_WAIT)
    if not task.done():
        return "cloud_pending"
    codes = list(api.errors.values())
    for code in codes:
        if code == ERR_MONTHLY_QUOTA:
            return "monthly_quota_list"
        if code != "verification_failed":
            return _FORM_ERRORS.get(code, "upstream_error")
    # Normal once the tag is off the gateway name, so it gets its own words.
    return "cloud_list_refused" if codes else None


class RelayKeyRefresher:
    """Rate-limited, coalesced gateway key refresh for the connect path.

    Fifty children of one hub fail to connect at the same moment when the hub's
    key changes. They must cost the broker one call, not fifty (a failing
    verification counts toward the gateway's lockout).
    """

    def __init__(self, api, interval: float = REFRESH_INTERVAL_OK):
        self.api = api
        self._interval = interval
        self._locks: dict[str, asyncio.Lock] = {}
        self._not_before: dict[str, float] = {}
        # The longer wait after answers that changed nothing, and its history.
        self._quiet_until: dict[str, float] = {}
        self._unchanged: dict[str, int] = {}
        self._upstream_failures: dict[str, int] = {}
        # api.successes when the service stopped answering for a gateway.
        self._failed_at: dict[str, float] = {}
        self._refusals: dict[str, int] = {}
        self._ended_early_at: dict[str, float] = {}
        # An early question is scheduled, and how many in a row changed nothing.
        self._early_due: set[str] = set()
        self._early_unchanged: dict[str, int] = {}
        # The keys for which the gateway's own answer already ended a wait.
        self._disproved: dict[str, set[str]] = {}

    def current_key(self, gateway_id: str) -> str | None:
        """The key the last refresh/onboarding returned, if any."""
        return (self.api.device_list.get(gateway_id) or {}).get(CONF_LOCAL_KEY)

    def _doubled(self, times: int, limit: float) -> float:
        return min(self._interval * 2 ** (times - 1), limit)

    def _early_interval(self, gateway_id: str) -> float:
        """The gap required between two early questions about this gateway."""
        times = self._early_unchanged.get(gateway_id, 0)
        return min(
            EARLY_REFRESH_INTERVAL * 2 ** max(times - 1, 0), UNCHANGED_BACKOFF_MAX
        )

    def _end_quiet_early(self, gateway_id: str) -> None:
        """Cut the longer wait short: a connection that worked has now failed.

        At most once per early interval (an hour at first). If that was used
        recently, the wait is shortened to the end of the interval, so the news
        is not lost.
        """
        now = time.monotonic()
        last = self._ended_early_at.get(gateway_id, float("-inf"))
        at = max(now, last + self._early_interval(gateway_id))
        if at < self._quiet_until.get(gateway_id, 0):
            self._ended_early_at[gateway_id] = at
            self._quiet_until[gateway_id] = at
            self._early_due.add(gateway_id)

    def _end_quiet_for_another_key(self, gateway_id: str, key: str) -> bool:
        """End the longer wait: the gateway answered with a key that is not `key`.

        An unstable connection cannot cause this. Another Tuya device that got the
        gateway's IP address can, so it counts once for each key until the entry is
        reloaded: at most one question more than without it while the service
        answers, a few more if that fails as well (its shorter waits then apply).
        It is not used up when it could not bring the question forward, because
        the minimum gap (_not_before) ends later than the longer wait.
        """
        now = time.monotonic()
        used = self._disproved.setdefault(gateway_id, set())
        if key in used or self._quiet_until.get(gateway_id, 0) <= max(
            now, self._not_before.get(gateway_id, 0)
        ):
            return False
        used.add(key)
        self._quiet_until.pop(gateway_id)
        # The next early question of a device that had been working counts from here.
        self._ended_early_at[gateway_id] = now
        self._early_due.add(gateway_id)
        return True

    async def refresh(
        self,
        gateway_id: str,
        key_in_use: str | None = None,
        was_working: bool = False,
        other_key_seen: bool = False,
    ) -> str | None:
        """Ask the broker for the gateway's current key; None if unavailable.

        `key_in_use` is the key that just failed. `was_working` says the device
        had connected since it last asked, which makes this failure news.
        `other_key_seen` says the gateway answered with a key that is not
        `key_in_use` (see TuyaProtocol.other_key_seen).
        """
        lock = self._locks.setdefault(gateway_id, asyncio.Lock())
        async with lock:
            ended = (
                other_key_seen
                and key_in_use
                and self._end_quiet_for_another_key(gateway_id, key_in_use)
            )
            if was_working and not ended:
                self._end_quiet_early(gateway_id)
            if self.api.successes > self._failed_at.get(gateway_id, float("inf")):
                # It answers again: do not sit out a wait that grew while it did
                # not. Once until this gateway succeeds, so one that keeps
                # failing on its own goes on backing off.
                self._failed_at[gateway_id] = float("inf")
                self._not_before.pop(gateway_id, None)
            if time.monotonic() < max(
                self._not_before.get(gateway_id, 0),
                self._quiet_until.get(gateway_id, 0),
            ):
                return self.current_key(gateway_id)
            early = gateway_id in self._early_due
            self._early_due.discard(gateway_id)
            wait = self._interval
            unchanged = False
            try:
                await self.api.async_refresh_gateway(gateway_id)
                unchanged = bool(key_in_use) and (
                    self.current_key(gateway_id) == key_in_use
                )
                self._upstream_failures.pop(gateway_id, None)
                self._failed_at.pop(gateway_id, None)
                self._refusals.pop(gateway_id, None)
                if not unchanged:
                    self._unchanged.pop(gateway_id, None)
                    self._quiet_until.pop(gateway_id, None)
                    self._early_unchanged.pop(gateway_id, None)
                elif early:
                    self._early_unchanged[gateway_id] = (
                        self._early_unchanged.get(gateway_id, 0) + 1
                    )
                elif gateway_id in self._early_unchanged:
                    # An ordinary question just said the same: the next early
                    # one counts from here, or the two schedules would add up.
                    self._ended_early_at[gateway_id] = time.monotonic()
            except RelayError as ex:
                code = getattr(ex, "code", None)
                log = _LOGGER.warning
                wait = REFRESH_BACKOFF.get(code, REFRESH_BACKOFF_DEFAULT)
                if code in _FAILING_UPSTREAM or code == "network":
                    self._failed_at.setdefault(gateway_id, self.api.successes)
                else:
                    self._failed_at.pop(gateway_id, None)
                if code in _FAILING_UPSTREAM:
                    failures = self._upstream_failures.get(gateway_id, 0) + 1
                    self._upstream_failures[gateway_id] = failures
                    wait = self._doubled(failures, UPSTREAM_BACKOFF_MAX)
                elif code == ERR_MONTHLY_QUOTA:
                    # The client itself stays silent until the date. Look again
                    # now and then: a submitted form may find it over earlier.
                    wait = min(
                        getattr(ex, "retry_in", None) or wait, UPSTREAM_BACKOFF_MAX
                    )
                    if getattr(ex, "status", None) is None:
                        log = _LOGGER.debug  # said when the broker refused
                elif (left := getattr(ex, "retry_in", None)) is not None:
                    wait = left  # refused before a reload: not asked again yet
                elif code == "verification_failed":
                    # Saving a new tag reloads the entry, and with it this
                    # object, so a working connection need not cut this short.
                    refusals = self._refusals.get(gateway_id, 0) + 1
                    self._refusals[gateway_id] = refusals
                    wait = min(wait * 2 ** (refusals - 1), UNCHANGED_BACKOFF_MAX)
                log("Could not refresh the key of gateway %s: %s", gateway_id[:6], code)
            except Exception as ex:  # pylint: disable=broad-except
                wait = REFRESH_BACKOFF_DEFAULT
                _LOGGER.warning(
                    "Could not refresh the key of gateway %s: %s",
                    gateway_id[:6],
                    type(ex).__name__,
                )
            now = time.monotonic()  # one reading: the two waits are compared
            self._not_before[gateway_id] = now + wait
            if unchanged:
                times = self._unchanged.get(gateway_id, 0) + 1
                self._unchanged[gateway_id] = times
                self._quiet_until[gateway_id] = now + self._doubled(
                    times, UNCHANGED_BACKOFF_MAX
                )
            return self.current_key(gateway_id)


def children_membership(api, gateway_id: str) -> dict[str, Any]:
    """{child id: node_id} of a gateway as the last refresh reported it."""
    return {
        dev_id: dev.get("node_id")
        for dev_id, dev in api.device_list.items()
        if dev.get("gateway_id") == gateway_id and dev.get("node_id")
    }
