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
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from homeassistant.const import CONF_DEVICES, CONF_HOST
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CLOUD_MODE_RELAY,
    CONF_CLOUD_MODE,
    CONF_GATEWAY_ID,
    CONF_GATEWAYS,
    CONF_LOCAL_KEY,
    CONF_RELAY_ACCOUNT,
    CONF_RELAY_TAG,
    CONF_RELAY_URL,
    DEFAULT_RELAY_URL,
)
from .core.relay_api import RelayCloudApi, RelayError, is_secure_url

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
    "verification_failed": 1800,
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
# that a flapping one cannot undo it.
EARLY_REFRESH_INTERVAL = 3600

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
}

_GATEWAY_ID_RE = re.compile(r"^[A-Za-z0-9]{16,32}$")
_TAG_RE = re.compile(r"^[A-Za-z0-9]{12,32}$")


def create_relay_api(hass, base_url: str, gateways: list[dict] | None = None):
    """Return the broker client. The only place the real class is constructed."""
    return RelayCloudApi(
        async_get_clientsession(hass),
        base_url,
        gateways=gateway_records(gateways or []),
        user_agent=USER_AGENT,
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


async def refresh_device_list(api) -> None:
    """Refresh the broker-backed device list without ever raising."""
    try:
        await api.async_get_devices_list()
    except RelayError as ex:
        _LOGGER.info("Key service refresh failed: %s", getattr(ex, "code", "error"))
    except Exception as ex:  # pylint: disable=broad-except
        _LOGGER.info("Key service refresh failed: %s", type(ex).__name__)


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
        self._refusals: dict[str, int] = {}
        self._ended_early_at: dict[str, float] = {}

    def current_key(self, gateway_id: str) -> str | None:
        """The key the last refresh/onboarding returned, if any."""
        return (self.api.device_list.get(gateway_id) or {}).get(CONF_LOCAL_KEY)

    def _doubled(self, times: int, limit: float) -> float:
        return min(self._interval * 2 ** (times - 1), limit)

    def _end_quiet_early(self, gateway_id: str) -> None:
        """Cut the longer wait short: a connection that worked has now failed.

        At most once per EARLY_REFRESH_INTERVAL. If that was used recently, the
        wait is shortened to the end of the interval, so the news is not lost.
        """
        now = time.monotonic()
        last = self._ended_early_at.get(gateway_id, float("-inf"))
        at = max(now, last + EARLY_REFRESH_INTERVAL)
        if at < self._quiet_until.get(gateway_id, 0):
            self._ended_early_at[gateway_id] = at
            self._quiet_until[gateway_id] = at

    async def refresh(
        self,
        gateway_id: str,
        key_in_use: str | None = None,
        was_working: bool = False,
    ) -> str | None:
        """Ask the broker for the gateway's current key; None if unavailable.

        `key_in_use` is the key that just failed. `was_working` says the device
        had connected since it last asked, which makes this failure news.
        """
        lock = self._locks.setdefault(gateway_id, asyncio.Lock())
        async with lock:
            if was_working:
                self._end_quiet_early(gateway_id)
            if time.monotonic() < max(
                self._not_before.get(gateway_id, 0),
                self._quiet_until.get(gateway_id, 0),
            ):
                return self.current_key(gateway_id)
            wait = self._interval
            unchanged = False
            try:
                await self.api.async_refresh_gateway(gateway_id)
                if not self.current_key(gateway_id):
                    # Nothing was known about this gateway yet (the broker is not
                    # called at startup), so ask the full question once.
                    record = next(
                        (
                            g
                            for g in self.api.gateways
                            if g[CONF_GATEWAY_ID] == gateway_id
                        ),
                        None,
                    )
                    if record:
                        await self.api.async_onboard_gateway(
                            gateway_id,
                            record[CONF_RELAY_ACCOUNT],
                            record[CONF_RELAY_TAG],
                        )
                unchanged = bool(key_in_use) and (
                    self.current_key(gateway_id) == key_in_use
                )
                self._upstream_failures.pop(gateway_id, None)
                self._refusals.pop(gateway_id, None)
                if not unchanged:
                    self._unchanged.pop(gateway_id, None)
                    self._quiet_until.pop(gateway_id, None)
            except RelayError as ex:
                code = getattr(ex, "code", None)
                wait = REFRESH_BACKOFF.get(code, REFRESH_BACKOFF_DEFAULT)
                if code in _FAILING_UPSTREAM:
                    failures = self._upstream_failures.get(gateway_id, 0) + 1
                    self._upstream_failures[gateway_id] = failures
                    wait = self._doubled(failures, UPSTREAM_BACKOFF_MAX)
                elif code == "verification_failed":
                    # Saving a new tag reloads the entry, and with it this
                    # object, so a working connection need not cut this short.
                    refusals = self._refusals.get(gateway_id, 0) + 1
                    self._refusals[gateway_id] = refusals
                    wait = min(wait * 2 ** (refusals - 1), UNCHANGED_BACKOFF_MAX)
                _LOGGER.warning(
                    "Could not refresh the key of gateway %s: %s", gateway_id[:6], code
                )
            except Exception as ex:  # pylint: disable=broad-except
                wait = REFRESH_BACKOFF_DEFAULT
                _LOGGER.warning(
                    "Could not refresh the key of gateway %s: %s",
                    gateway_id[:6],
                    type(ex).__name__,
                )
            self._not_before[gateway_id] = time.monotonic() + wait
            if unchanged:
                times = self._unchanged.get(gateway_id, 0) + 1
                self._unchanged[gateway_id] = times
                self._quiet_until[gateway_id] = time.monotonic() + self._doubled(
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
