"""Cloud-side data for gateways, fetched from the woowtech home key broker.

Drop-in for `TuyaCloudApi` (same `device_list`, `cached_device_list`,
`async_connect`, `async_get_devices_list` and `async_get_device_functions`),
but instead of a project Access ID/Secret it sends, per gateway, three values
the installer already has (gateway device id, owner account of the app, name
tag) to a small broker that holds the cloud credentials. The broker answers
with that ONE gateway's local key and its sub-devices.

Why the shapes below look the way they do:
* The broker returns no local key for children. A Zigbee/BLE child talks
  through its gateway, so its key IS the gateway key; we copy it in so the
  existing helpers and `_update_local_key` keep working unchanged.
* Several gateways can live in one HA. Each child is tagged with an explicit
  `gateway_id`, so `gateway_children()` never has to guess by key.
* A broker failure for one gateway must not make the others' devices vanish:
  the last good data is kept per gateway and the error is reported per
  gateway in `errors`.
* The account, the tag and every local key are secrets. They are only ever
  put in the request body / `device_list`; never in an exception message or a
  log line (gateway ids are logged as a short hash).
* A verified onboard still answers when the cloud withholds DP specs (quota,
  plan, a passing fault) and says `specs_unavailable`. The keys are used, known
  datapoints are kept, the children left without any are marked in
  `device_list`, and every following sync refreshes the key first and then
  asks for the full onboard again.
* The broker refuses a whole onboard once this month's shared quota is used up,
  and says when it can be done again. Until then only a submitted form asks. A
  key refresh has a reserve of its own, so it stops only when it is refused too.
"""

import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from ..const import CONF_GATEWAY_ID, CONF_LOCAL_KEY, CONF_NODE_ID

_LOGGER = logging.getLogger(__name__)

# The broker's public address; the config flow lets an installer override it.
DEFAULT_RELAY_URL = "https://home-keys.woowtech.io"

# Same pacing as the legacy cloud client: a plain call at most every 5 minutes,
# a forced one (config flow, key re-sync after a failed connection) every 10 s.
DEVICES_UPDATE_INTERVAL = 300
DEVICES_UPDATE_INTERVAL_FORCED = 10
# After the broker REJECTED a gateway's values, asking again with the same
# values cannot succeed, and each failed verification counts toward the
# broker's lockout (5 in 15 min lock the gateway for 15 min, even for the right
# tag). A child that cannot connect forces a list call every few seconds, so
# without this HA alone would keep its own gateway locked. New values
# (add_gateway) lift it; an explicit onboard (a submitted form) is never held back.
REJECTED_RETRY_INTERVAL = 900
# How long the key refresh of a failing connection leaves refused values alone.
REFUSED_REFRESH_INTERVAL = 1800

CONNECT_TIMEOUT = 10
TOTAL_TIMEOUT = 60
# One quick second try for a transient failure (dropped connection, 5xx);
# never for a timeout (60 s twice would stall a config flow) or a 4xx.
RETRY_DELAY = 1.0
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

ONBOARD_PATH = "/v1/onboard"
REFRESH_PATH = "/v1/refresh"

# The broker's onboard flag, and the mark it leaves on a `device_list` child that
# has no datapoints because of it (so nobody blames the device for that).
SPECS_UNAVAILABLE = "specs_unavailable"

ERR_BAD_REQUEST = "bad_request"
ERR_VERIFICATION_FAILED = "verification_failed"
ERR_LOCKED = "locked"
ERR_VERIFICATION_UNAVAILABLE = "verification_unavailable"
ERR_UPSTREAM = "upstream_error"
ERR_NETWORK = "network"
# Our name for "verification_unavailable" with this "reason".
ERR_MONTHLY_QUOTA = "monthly_quota"
RELAY_ERROR_CODES = frozenset(
    {
        ERR_BAD_REQUEST,
        ERR_VERIFICATION_FAILED,
        ERR_LOCKED,
        ERR_VERIFICATION_UNAVAILABLE,
        ERR_UPSTREAM,
        ERR_NETWORK,
        ERR_MONTHLY_QUOTA,
    }
)
# Codes about the three values or their verification, not about the transport:
# async_connect reports these as "authentication_failed" (like a bad secret on
# the legacy path), the rest as "device_list_failed".
_REJECTED_CODES = frozenset(
    {ERR_BAD_REQUEST, ERR_VERIFICATION_FAILED, ERR_LOCKED, ERR_VERIFICATION_UNAVAILABLE}
)
# ...and of those, the ones the same values will get again. 503 is not one:
# the broker could not check (cloud side down), so it is worth asking again.
_BACKOFF_CODES = frozenset({ERR_BAD_REQUEST, ERR_VERIFICATION_FAILED, ERR_LOCKED})

# The furthest "next month" can be; a later date is a mistake.
MAX_QUOTA_WAIT = timedelta(days=32)

_USER_AGENT_PRODUCT = "WoowtechHome-LocalTuya"
_CHILD_FIELDS = (
    "id",
    "name",
    CONF_NODE_ID,
    "category",
    "model",
    "product_name",
    "product_id",
    "online",
)


def _manifest_version() -> str:
    """Integration version for the User-Agent. Read once at import time (the
    module is imported off the event loop; reading later would block it)."""
    try:
        manifest = Path(__file__).resolve().parents[1] / "manifest.json"
        return str(json.loads(manifest.read_text(encoding="utf-8"))["version"])
    except (OSError, ValueError, KeyError):
        return "unknown"


DEFAULT_USER_AGENT = f"{_USER_AGENT_PRODUCT}/{_manifest_version()}"


class RelayError(Exception):
    """The broker could not give us a gateway's data.

    Only `code` (one of RELAY_ERROR_CODES) and the HTTP status are kept: the
    message is the bare code, so it can be logged or shown without leaking the
    tag, the account or a key. `retry_in` is set (seconds) when the broker was
    not asked, because it refused these very values a short while ago, and with
    `monthly_quota`, where `available_at` is the date to try again.
    """

    def __init__(
        self,
        code: str,
        status: int | None = None,
        retry_in: float | None = None,
        available_at: datetime | None = None,
    ):
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_in = retry_in
        self.available_at = available_at

    def __str__(self) -> str:
        return self.code


def _short_hash(value: str) -> str:
    """8 hex chars: enough to tell gateways apart in a log, not to find one."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def is_secure_url(url: str) -> bool:
    """https, or http to this machine only (tests): the account, the tag and the
    local key travel in these requests."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # pylint: disable=pointless-statement  (raises if malformed)
    except ValueError:
        return False
    if not host or parts.scheme not in ("http", "https"):
        return False
    if parts.scheme == "https" or host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_transient(status: int) -> bool:
    """HTTP statuses worth one more try. 503 is excluded on purpose: from the
    broker it means 'verification unavailable' (fail closed), which a retry
    cannot change."""
    return status in (500, 502, 504) or 520 <= status <= 530


def _error_code(status: int, payload) -> str:
    """Map a non-success answer to a RelayError code.

    The body's `error` wins, but only when it is one of the broker's own codes:
    a Cloudflare block page also answers 403 (HTML, no JSON) and must NOT be
    reported as "verification_failed", or the user would go and fix a tag that
    was never wrong.
    """
    error = payload.get("error") if isinstance(payload, dict) else None
    if error == ERR_VERIFICATION_UNAVAILABLE:
        quota = payload.get("reason") == ERR_MONTHLY_QUOTA
        return ERR_MONTHLY_QUOTA if quota else error
    if (
        isinstance(error, str)
        and error in RELAY_ERROR_CODES
        and error not in (ERR_NETWORK, ERR_MONTHLY_QUOTA)
    ):
        return error
    return ERR_UPSTREAM


def _quota_available_at(payload: dict, retry_after: str | None) -> datetime:
    """When a refusal for the monthly quota ends: what the broker says if it is
    usable, else the next month, once it has begun in every time zone."""
    now = dt_util.utcnow()
    try:
        at = dt_util.parse_datetime(payload["available_at"])
        at = at if at.tzinfo else at.replace(tzinfo=UTC)
        if now < at <= now + MAX_QUOTA_WAIT:
            return at
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    if retry_after and re.fullmatch(r"[0-9]{1,8}", retry_after):
        wait = timedelta(seconds=int(retry_after))
        if timedelta(0) < wait <= MAX_QUOTA_WAIT:
            return now + wait
    month = (now.replace(day=1) + timedelta(days=32)).replace(day=1)
    return month.replace(hour=12, minute=0, second=0, microsecond=0)


@dataclass
class _GatewayState:
    """Last good data of one gateway."""

    gateway: dict
    children: dict[str, dict]
    # Children first seen in a /refresh: id + node_id only, no name or DP specs
    # until the next full onboard.
    incomplete: set[str] = field(default_factory=set)
    # The last onboard answered without all the DP specs it should have had.
    specs_unavailable: bool = False


def _require_str(value) -> str:
    if not isinstance(value, str) or not value:
        raise RelayError(ERR_UPSTREAM)
    return value


# A tag as installer-page/index.html makes it, written with its "#".
_PAGE_TAG = r"\s*[#＃][A-Za-z0-9]{12}(?![A-Za-z0-9])"


def _name_without_tag(name, tag: str):
    """A gateway's name without the tags the installer put on it in the app.

    The name travels on into device lists, messages, diagnostics and log lines
    (the gateway connection logs its friendly name); a tag must not. That goes
    for an earlier tag left in the name too, which the broker still accepts:
    "#" and twelve letters or digits, as the installer page makes them.
    """
    if not isinstance(name, str):
        return name
    token = rf"\s*#?(?<![A-Za-z0-9]){re.escape(tag)}(?![A-Za-z0-9])"
    name = re.sub(token, "", name)
    return re.sub(_PAGE_TAG, "", name).strip()


def _parse_gateway_core(gateway_id: str, payload: dict) -> tuple[dict, list[dict]]:
    """Validate the part shared by /onboard and /refresh; return (gateway, children).

    A broker bug or a wrong base_url must surface as `upstream_error`, not as a
    KeyError later, and one gateway's answer must never be able to write
    another gateway's entry, hence the id check.
    """
    gateway = payload.get("gateway")
    children = payload.get("children")
    if not isinstance(gateway, dict) or not isinstance(children, list):
        raise RelayError(ERR_UPSTREAM)
    _require_str(gateway.get(CONF_LOCAL_KEY))
    if gateway.get("id", gateway_id) != gateway_id:
        raise RelayError(ERR_UPSTREAM)
    rows = []
    for row in children:
        if not isinstance(row, dict):
            raise RelayError(ERR_UPSTREAM)
        _require_str(row.get("id"))
        rows.append(row)
    return gateway, rows


def _keep_known_datapoints(new: _GatewayState, old: _GatewayState) -> None:
    """An answer cut short by the cloud must not take datapoints away.

    What it does say wins; what is held fills in only what it leaves out.
    """
    for cid, child in new.children.items():
        before = old.children.get(cid) or {}
        if not before.get("dps_data"):
            continue
        if before.get("product_id") != child.get("product_id"):
            continue
        merged = dict(before["dps_data"])
        for dp, fresh in child["dps_data"].items():
            known = merged.get(dp)
            both = isinstance(fresh, dict) and isinstance(known, dict)
            merged[dp] = {**known, **fresh} if both else fresh
            # Without the specs an integer is typed "value", which the entity
            # setup reads only if it is complete: keep the word of the specs.
            if both and fresh.get("type") == "value":
                if not known.get("type"):
                    del merged[dp]["type"]  # its "values" said what it is
                elif known["type"] == "Integer":
                    merged[dp]["type"] = "Integer"
        child["dps_data"] = merged


class RelayCloudApi:
    """TuyaCloudApi look-alike backed by the key broker, for several gateways."""

    # The broker reports each child's DP ids, so a child may be asked by DP id.
    queries_by_dp_id = True

    def __init__(
        self,
        session_or_hass,
        base_url: str | None,
        gateways: list[dict] | None = None,
        user_agent: str | None = None,
        *,
        timeout: aiohttp.ClientTimeout | None = None,
        refused: dict[tuple, float] | None = None,
        quota: dict[tuple, tuple[float, datetime]] | None = None,
    ):
        if isinstance(session_or_hass, HomeAssistant):
            self._hass = session_or_hass
            self._session = None
        else:
            self._hass = None
            self._session = session_or_hass
        self._base_url = (base_url or "").strip().rstrip("/") or DEFAULT_RELAY_URL
        self._headers = {
            "User-Agent": user_agent or DEFAULT_USER_AGENT,
            "Accept": "application/json",
        }
        self._timeout = timeout or aiohttp.ClientTimeout(
            total=TOTAL_TIMEOUT, connect=CONNECT_TIMEOUT
        )
        self._now = time.monotonic
        # When the broker last refused these values. The caller may pass one dict
        # to every client it makes, so that a reload does not ask the same again.
        self._refused = {} if refused is None else refused
        # Likewise {(address, path): (when to ask again, the date to show)}, set
        # while the shared monthly quota is used up.
        self._quota = {} if quota is None else quota

        # Public surface shared with TuyaCloudApi. Mutated in place, never
        # rebound, so a reference taken by a caller stays valid.
        self.device_list: dict[str, dict] = {}
        self.cached_device_list: dict[str, dict] = {}

        self._gateways: dict[str, dict] = {}
        self._state: dict[str, _GatewayState] = {}
        self._errors: dict[str, str] = {}
        # Answers applied so far: a change says the service works again.
        self.successes = 0
        self._last_attempt: dict[str, float] = {}
        # Kept even after remove_gateway(): a request still in flight holds the
        # old lock, and a fresh one would let a re-added gateway run beside it.
        self._locks: dict[str, asyncio.Lock] = {}

        for gw in gateways or []:
            self.add_gateway(gw["gateway_id"], gw["account"], gw["tag"])

    # ------------------------------------------------------------------
    # Gateways
    # ------------------------------------------------------------------
    @property
    def gateways(self) -> list[dict]:
        """Copies of the configured gateways: {gateway_id, account, tag}."""
        return [dict(gw) for gw in self._gateways.values()]

    @property
    def errors(self) -> dict[str, str]:
        """Last error code per gateway id; a gateway that works has no entry."""
        return dict(self._errors)

    @property
    def pending(self) -> list[str]:
        """Ids of the gateways with a request on its way."""
        return [g for g in self._gateways if self._lock_for(g).locked()]

    async def async_wait_idle(self) -> None:
        """Return once the requests on their way are answered; asks nothing."""
        for gateway_id in list(self._gateways):
            async with self._lock_for(gateway_id):
                pass

    @staticmethod
    def _clean(gateway_id: str, account: str, tag: str) -> dict:
        # The tag is shown in the app as "name #TOKEN"; accept it pasted with
        # the '#' and stray spaces, the broker only wants the token.
        tag = str(tag).strip()
        if tag.startswith("#"):
            tag = tag[1:].strip()
        return {
            "gateway_id": str(gateway_id).strip(),
            "account": str(account).strip(),
            "tag": tag,
        }

    def add_gateway(self, gateway_id: str, account: str, tag: str) -> None:
        """Register (or update the values of) a gateway; no network call.

        Updating keeps the data already held. New values are tried on the next
        sync at once (that is what you want after correcting a tag); the same
        values again change nothing, so a reload cannot dodge the back-off.
        """
        gw = self._clean(gateway_id, account, tag)
        gid = gw["gateway_id"]
        if self._gateways.get(gid) != gw:
            self._last_attempt.pop(gid, None)
        self._gateways[gid] = gw

    def remove_gateway(self, gateway_id: str) -> None:
        """Forget a gateway and every device it brought."""
        for table in (self._gateways, self._state, self._errors, self._last_attempt):
            table.pop(gateway_id, None)
        self._rebuild()

    def _current(self, gateway_id: str, creds: dict) -> bool:
        """Whether `creds` are still this gateway's configured values.

        An answer to values that were removed or replaced while the request
        was in flight must neither land in device_list nor count as the
        gateway's error (it would hold back the new values).
        """
        return self._gateways.get(gateway_id) == creds

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------
    def _get_session(self):
        if self._session is None:
            self._session = async_get_clientsession(self._hass)
        return self._session

    async def _post(self, path: str, gw: dict) -> dict:
        """POST a gateway's three values; return the JSON body or raise RelayError."""
        url = self._base_url + path
        body = {k: gw[k] for k in ("gateway_id", "account", "tag")}
        ghash = _short_hash(gw["gateway_id"])
        if not is_secure_url(url):
            _LOGGER.warning("The key service address must start with https://")
            raise RelayError(ERR_NETWORK)
        session = self._get_session()

        for attempt in (1, 2):
            started = time.monotonic()
            status = None
            try:
                async with session.post(
                    url,
                    json=body,
                    headers=self._headers,
                    timeout=self._timeout,
                    # A redirect could repeat the request over plain http.
                    allow_redirects=False,
                ) as resp:
                    status = resp.status
                    if (resp.content_length or 0) > MAX_RESPONSE_BYTES:
                        raise RelayError(ERR_UPSTREAM, status)
                    raw = await resp.read()
            except RelayError:
                raise
            except TimeoutError:  # asyncio.TimeoutError, also aiohttp's own
                _LOGGER.debug("relay %s gw=%s: timeout", path, ghash)
                raise RelayError(ERR_NETWORK) from None
            except (aiohttp.ClientError, OSError) as ex:
                # Class name only: aiohttp messages can embed the URL.
                _LOGGER.debug("relay %s gw=%s: %s", path, ghash, type(ex).__name__)
                if attempt == 1:
                    await asyncio.sleep(RETRY_DELAY)
                    continue
                raise RelayError(ERR_NETWORK) from None

            latency = int((time.monotonic() - started) * 1000)
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = None
            _LOGGER.debug(
                "relay %s gw=%s: status=%s %dms", path, ghash, status, latency
            )

            if (
                status == 200
                and isinstance(payload, dict)
                and payload.get("ok") is True
            ):
                return payload
            code = _error_code(status, payload)
            if code == ERR_MONTHLY_QUOTA:
                at = _quota_available_at(payload, resp.headers.get("Retry-After"))
                left = (at - dt_util.utcnow()).total_seconds()
                raise RelayError(code, status, retry_in=left, available_at=at)
            if status == 403 and payload is None:
                _LOGGER.warning(
                    "The key broker address answered 403 without a JSON body; "
                    "something in front of it is blocking this client"
                )
            # The broker saying that Tuya failed it is an answer, not a blip:
            # asking again at once only spends more of the shared quota.
            answered = (
                isinstance(payload, dict) and payload.get("error") == ERR_UPSTREAM
            )
            if attempt == 1 and _is_transient(status) and not answered:
                await asyncio.sleep(RETRY_DELAY)
                continue
            raise RelayError(code, status)
        raise RelayError(ERR_NETWORK)  # pragma: no cover - loop always returns/raises

    def _refusal_key(self, creds: dict) -> tuple:
        return (self._base_url, creds["gateway_id"], creds["account"], creds["tag"])

    async def _ask(self, path: str, creds: dict) -> dict:
        """_post, remembering whether the broker refused these values."""
        key = self._refusal_key(creds)
        try:
            payload = await self._post(path, creds)
        except RelayError as ex:
            if ex.code == ERR_VERIFICATION_FAILED:
                self._refused[key] = self._now()
            elif ex.code == ERR_MONTHLY_QUOTA:
                hold = (self._now() + ex.retry_in, ex.available_at)
                self._quota[(self._base_url, ONBOARD_PATH)] = hold
                if path == REFRESH_PATH:  # its reserve is gone as well
                    self._quota[(self._base_url, REFRESH_PATH)] = hold
            raise
        self._refused.pop(key, None)
        self._quota.pop((self._base_url, REFRESH_PATH), None)
        if path == ONBOARD_PATH:
            self._quota.pop((self._base_url, ONBOARD_PATH), None)
        return payload

    def _quota_hold(self, path: str) -> tuple[float, datetime] | None:
        hold = self._quota.get((self._base_url, path))
        return hold if hold and hold[0] > self._now() else None

    @property
    def quota_available_at(self) -> datetime | None:
        """When an onboard can be asked for again; None if the quota is not used up."""
        hold = self._quota_hold(ONBOARD_PATH)
        return hold and hold[1]

    def _hold_back_quota(self, path: str) -> None:
        """Raise the refusal again while the monthly quota is used up; no request."""
        if hold := self._quota_hold(path):
            raise RelayError(
                ERR_MONTHLY_QUOTA,
                retry_in=hold[0] - self._now(),
                available_at=hold[1],
            )

    def _hold_back(self, creds: dict, interval: float) -> None:
        """Raise the refusal again if it is younger than `interval`; no request.

        The caller holds the gateway lock, or two paths could both ask.
        """
        at = self._refused.get(self._refusal_key(creds))
        if at is not None and (left := at + interval - self._now()) > 0:
            self._errors.setdefault(creds["gateway_id"], ERR_VERIFICATION_FAILED)
            raise RelayError(ERR_VERIFICATION_FAILED, retry_in=left)

    # ------------------------------------------------------------------
    # Applying answers
    # ------------------------------------------------------------------
    def _lock_for(self, gateway_id: str) -> asyncio.Lock:
        return self._locks.setdefault(gateway_id, asyncio.Lock())

    def _store(
        self, gateway_id: str, state: _GatewayState, *, clear_error: bool = True
    ) -> None:
        old = self._state.get(gateway_id)
        if state.specs_unavailable:
            if old is not None:
                _keep_known_datapoints(state, old)
            if old is None or not old.specs_unavailable:
                _LOGGER.warning(
                    "Key broker: gateway %s answered without all datapoint specs "
                    "(cloud quota, plan or a passing fault); its keys are current",
                    _short_hash(gateway_id),
                )
        self._state[gateway_id] = state
        self.successes += 1
        if clear_error and self._errors.pop(gateway_id, None) is not None:
            _LOGGER.info("Key broker: gateway %s works again", _short_hash(gateway_id))
        self._rebuild()

    def _fail(self, gateway_id: str, creds: dict, code: str) -> None:
        """Note a failure of the gateway's configured values (see _current)."""
        if not self._current(gateway_id, creds):
            return
        # Warn once per new problem: a child that cannot connect asks every few
        # seconds, and the same warning each time would bury the log.
        log = _LOGGER.warning if self._errors.get(gateway_id) != code else _LOGGER.debug
        log(
            "Key broker: gateway %s failed (%s); keeping its last data",
            _short_hash(gateway_id),
            code,
        )
        self._errors[gateway_id] = code

    @staticmethod
    def _state_from_onboard(gateway_id: str, payload: dict, tag: str) -> _GatewayState:
        gateway, rows = _parse_gateway_core(gateway_id, payload)
        key = gateway[CONF_LOCAL_KEY]
        gw_dev = {
            "id": gateway_id,
            "name": _name_without_tag(gateway.get("name"), tag) or gateway_id,
            CONF_LOCAL_KEY: key,
            "category": gateway.get("category"),
            "online": gateway.get("online"),
            CONF_GATEWAY_ID: None,
        }
        children = {}
        for row in rows:
            child = {k: row.get(k) for k in _CHILD_FIELDS}
            dps = row.get("dps_data")
            child["dps_data"] = dps if isinstance(dps, dict) else {}
            child[CONF_LOCAL_KEY] = key
            child[CONF_GATEWAY_ID] = gateway_id
            children[child["id"]] = child
        return _GatewayState(
            gw_dev,
            children,
            specs_unavailable=payload.get(SPECS_UNAVAILABLE) is True,
        )

    @staticmethod
    def _state_from_refresh(
        gateway_id: str, payload: dict, old: _GatewayState | None
    ) -> _GatewayState:
        if old is None:  # e.g. after a restart: every child is a placeholder
            blank = {"category": None, "online": None, CONF_GATEWAY_ID: None}
            old = _GatewayState({"id": gateway_id, "name": gateway_id, **blank}, {})
        gateway, rows = _parse_gateway_core(gateway_id, payload)
        key = gateway[CONF_LOCAL_KEY]
        gw_dev = dict(old.gateway, **{CONF_LOCAL_KEY: key})
        children, incomplete = {}, set()
        for row in rows:
            cid = row["id"]
            if cid in old.children:
                child = dict(old.children[cid])
                if row.get(CONF_NODE_ID):
                    child[CONF_NODE_ID] = row[CONF_NODE_ID]
                # Still a placeholder until an onboard fills it in, however
                # many refreshes come first.
                if cid in old.incomplete:
                    incomplete.add(cid)
            else:
                child = {k: None for k in _CHILD_FIELDS}
                child.update(
                    id=cid,
                    name=cid,
                    category="",
                    dps_data={},
                    **{CONF_NODE_ID: row.get(CONF_NODE_ID)},
                )
                incomplete.add(cid)
            child[CONF_LOCAL_KEY] = key
            child[CONF_GATEWAY_ID] = gateway_id
            children[cid] = child
        return _GatewayState(gw_dev, children, incomplete, old.specs_unavailable)

    def _rebuild(self) -> None:
        """Merge every gateway's data into device_list (in place)."""
        gateway_ids = set(self._gateways)
        merged: dict[str, dict] = {}
        for gw_id in self._gateways:
            if (state := self._state.get(gw_id)) is not None:
                merged[gw_id] = dict(state.gateway)
        for gw_id in self._gateways:
            if (state := self._state.get(gw_id)) is None:
                continue
            for cid, child in state.children.items():
                # An id is one device: never let a child overwrite a gateway or
                # a device another gateway already claimed (first one wins).
                if cid in gateway_ids or cid in merged:
                    _LOGGER.debug(
                        "Device %s listed twice; keeping the first", _short_hash(cid)
                    )
                    continue
                merged[cid] = dict(child)
                if state.specs_unavailable and not child.get("dps_data"):
                    merged[cid][SPECS_UNAVAILABLE] = True
        self.device_list.clear()
        self.device_list.update(merged)
        self.cached_device_list.clear()
        self.cached_device_list.update(
            {k: v for k, v in merged.items() if v.get("dps_data")}
        )

    def _devices_of(self, gateway_id: str) -> dict[str, dict]:
        return {
            k: v
            for k, v in self.device_list.items()
            if k == gateway_id or v.get(CONF_GATEWAY_ID) == gateway_id
        }

    # ------------------------------------------------------------------
    # Calls to the broker
    # ------------------------------------------------------------------
    async def _call(
        self, path: str, gateway_id: str, creds: dict, *, onboard_follows=False
    ) -> None:
        """One broker call with the gateway's configured values; apply the answer.

        `onboard_follows`: an onboard comes next if this answer leaves something
        to fill in, and only that one says whether the gateway works again (or
        a lasting onboard failure would be logged anew every round).

        Caller holds the gateway lock. Raises RelayError.
        """
        payload = await self._ask(path, creds)
        if path == ONBOARD_PATH:
            state = self._state_from_onboard(gateway_id, payload, creds["tag"])
        else:
            old = self._state.get(gateway_id)
            state = self._state_from_refresh(gateway_id, payload, old)
        if self._current(gateway_id, creds):
            unfinished = bool(state.incomplete) or state.specs_unavailable
            self._store(
                gateway_id, state, clear_error=not (onboard_follows and unfinished)
            )

    def _due(self, gateway_id: str, interval: int) -> bool:
        """Whether the background sync may ask the broker about this gateway now."""
        last = self._last_attempt.get(gateway_id)
        if last is None:
            return True
        if self._errors.get(gateway_id) in _BACKOFF_CODES:
            wait = REJECTED_RETRY_INTERVAL
        elif gateway_id not in self._state:
            # Never answered (e.g. HA came up before the network): try sooner.
            wait = min(interval, DEVICES_UPDATE_INTERVAL_FORCED)
        elif self._state[gateway_id].specs_unavailable:
            # Another full onboard each time, and those answers are not cached.
            wait = DEVICES_UPDATE_INTERVAL
        else:
            wait = interval
        return self._now() - last >= wait

    async def async_onboard_gateway(
        self, gateway_id: str, account: str, tag: str
    ) -> dict[str, dict]:
        """Full onboard (children with names, models and DP specs).

        The gateway is added (or its values replaced) only AFTER the broker
        accepted them, so a typo cannot damage a working gateway: its data,
        values, error state and back-off stay as they were. Returns this
        gateway's devices; raises RelayError.
        """
        creds = self._clean(gateway_id, account, tag)
        gid = creds["gateway_id"]
        async with self._lock_for(gid):
            try:
                payload = await self._ask(ONBOARD_PATH, creds)
                state = self._state_from_onboard(gid, payload, creds["tag"])
            except RelayError as ex:
                if self._current(gid, creds):
                    # These ARE the configured values: that says something.
                    self._last_attempt[gid] = self._now()
                    self._fail(gid, creds, ex.code)
                raise
            self._gateways[gid] = creds
            self._last_attempt[gid] = self._now()
            self._store(gid, state)
            return self._devices_of(gid)

    async def async_refresh_gateway(self, gateway_id: str) -> dict[str, dict]:
        """Lightweight refresh: current local key and child membership.

        Not paced (the caller decides when), except that values the broker just
        refused are not sent again, nor anything while the month's quota is used
        up; it does count for the pacing of async_get_devices_list. Children
        that were not known (all of them after a restart) get id + node_id only
        until the next onboard (async_get_devices_list does that). Returns this
        gateway's devices; raises RelayError (bad_request if not configured).
        """
        async with self._lock_for(gateway_id):
            if (creds := self._gateways.get(gateway_id)) is None:
                raise RelayError(ERR_BAD_REQUEST)
            self._hold_back(creds, REFUSED_REFRESH_INTERVAL)
            try:
                self._hold_back_quota(REFRESH_PATH)
                self._last_attempt[gateway_id] = self._now()
                await self._call(REFRESH_PATH, gateway_id, creds)
            except RelayError as ex:
                self._fail(gateway_id, creds, ex.code)
                raise
            return self._devices_of(gateway_id)

    async def _sync_gateway(self, gateway_id: str, interval: int) -> None:
        """Bring one gateway up to date; never raises (errors go to `errors`)."""
        lock = self._lock_for(gateway_id)
        if lock.locked():
            # A request is on its way: while the service hangs, one queued
            # behind it would keep diagnostics and the settings waiting too.
            return
        async with lock:
            creds = self._gateways.get(gateway_id)
            if creds is None or not self._due(gateway_id, interval):
                return
            try:
                self._hold_back(creds, REJECTED_RETRY_INTERVAL)
                # The list is for adding devices, which takes an onboard.
                self._hold_back_quota(ONBOARD_PATH)
                self._last_attempt[gateway_id] = self._now()
                if gateway_id not in self._state:
                    await self._call(ONBOARD_PATH, gateway_id, creds)
                else:
                    # The key first: an onboard may fail while this still works.
                    await self._call(
                        REFRESH_PATH, gateway_id, creds, onboard_follows=True
                    )
                    # New children come without names or DP specs, and specs the
                    # cloud withheld are asked for again: complete them.
                    state = self._state.get(gateway_id)
                    if state is not None and (
                        state.incomplete or state.specs_unavailable
                    ):
                        await self._call(ONBOARD_PATH, gateway_id, creds)
            except RelayError as ex:
                self._fail(gateway_id, creds, ex.code)
            except Exception as ex:  # pylint: disable=broad-except
                # One gateway's surprise must not stop the others' sync.
                _LOGGER.debug("Key broker sync crashed: %s", type(ex).__name__)
                self._fail(gateway_id, creds, ERR_UPSTREAM)

    # ------------------------------------------------------------------
    # TuyaCloudApi interface
    # ------------------------------------------------------------------
    async def async_get_devices_list(self, force_update: bool = False) -> str:
        """Update every gateway; "ok" or the first failing gateway's error code.

        A failing gateway keeps its last data, the others are still updated and
        merged (see `errors` for the per gateway codes). Calls are paced per
        gateway (see DEVICES_UPDATE_INTERVAL*, REJECTED_RETRY_INTERVAL); a
        paced-out gateway reports its last outcome.
        """
        interval = (
            DEVICES_UPDATE_INTERVAL_FORCED if force_update else DEVICES_UPDATE_INTERVAL
        )
        gateway_ids = list(self._gateways)
        if gateway_ids:
            await asyncio.gather(
                *(self._sync_gateway(g, interval) for g in gateway_ids)
            )
        for gw_id in gateway_ids:
            if gw_id in self._errors:
                return self._errors[gw_id]
        return "ok"

    async def async_get_devices_dps_query(self) -> str:
        """Nothing to fetch: the DP specs came with the onboard answers."""
        return "ok"

    async def async_get_device_functions(self, device_id: str) -> dict[str, dict]:
        """DP specs of a device, from the last onboard. No network: the broker
        sent them with the child list."""
        return (self.device_list.get(device_id) or {}).get("dps_data") or {}

    async def async_connect(self):
        """Onboard every configured gateway.

        Returns (True, "ok"), or ("authentication_failed" | "device_list_failed",
        error code) when NO gateway could be loaded. If at least one worked the
        connection counts as up and the rest is in `errors`.
        """
        if not self._gateways:
            return True, "ok"
        res = await self.async_get_devices_list(force_update=True)
        if res == "ok" or any(g in self._state for g in self._gateways):
            return True, "ok"
        reason = (
            "authentication_failed" if res in _REJECTED_CODES else "device_list_failed"
        )
        return reason, res
