"""RelayCloudApi against a fake key broker (an in-process aiohttp server).

Nothing here talks to a real endpoint. The fake enforces the same contract as
the Worker: POST JSON, {gateway_id, account, tag} must match, errors are
{"ok": false, "error": <code>}.
"""

import asyncio
import json
import logging
import traceback
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.localtuya import relay_support
from custom_components.localtuya.core import relay_api
from custom_components.localtuya.core.ha_entities import get_dp_values
from custom_components.localtuya.core.ha_entities.base import CLOUD_VALUE
from custom_components.localtuya.core.helpers import gateway_children, get_gateway_by_deviceid
from custom_components.localtuya.core.relay_api import RelayCloudApi, RelayError

# tests/__init__.py (imported by the entity tests) replaces these two globally
# and never puts them back; aiohttp needs the real ones.
_REAL_CREATE_TASK = asyncio.create_task
_REAL_GET_RUNNING_LOOP = asyncio.get_running_loop


@pytest.fixture(autouse=True)
def _real_asyncio(monkeypatch):
    monkeypatch.setattr(asyncio, "create_task", _REAL_CREATE_TASK)
    monkeypatch.setattr(asyncio, "get_running_loop", _REAL_GET_RUNNING_LOOP)


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch):
    monkeypatch.setattr(relay_api, "RETRY_DELAY", 0)


GW_A = "bfgatewayaaaaaaaaaa01"
GW_B = "bfgatewaybbbbbbbbbb02"
ACCOUNT_A = "owner.a@example.invalid"
ACCOUNT_B = "+886900000002"
TAG_A = "Tag7Kq9mP2xLd4Z"
TAG_B = "TagZ4dLx2Pm9qK7"
KEY_A = "KeyAaaaaaaaaaaaa"
KEY_B = "KeyBbbbbbbbbbbbb"
SECRETS = (ACCOUNT_A, ACCOUNT_B, TAG_A, TAG_B, KEY_A, KEY_B, "KeyRotated0000000")
USER_AGENT = "WoowtechHome-LocalTuya/test"


def dps(code):
    return {"1": {"id": 1, "code": code, "accessMode": "rw", "values": '{"type":"bool"}'}}


def child(cid, node_id, category="dj", name=None):
    return {
        "id": cid,
        "name": name or f"{cid} name",
        "node_id": node_id,
        "category": category,
        "model": "M-" + cid,
        "product_name": "P-" + cid,
        "product_id": "prod" + cid,
        "online": True,
        "dps_data": dps("switch_" + cid),
    }


def gateway(account, tag, key, children, name="Hub"):
    return {"account": account, "tag": tag, "name": name, "local_key": key, "children": children}


@dataclass
class Call:
    path: str
    headers: dict
    body: dict


class FakeBroker:
    def __init__(self):
        self.gateways = {}
        self.calls: list[Call] = []
        self.scripted: dict[str, list] = {}
        self.failing: dict[str, tuple[int, str]] = {}  # one route is down
        self.delay = 0.0
        self.base_url = ""

    def script(self, gateway_id, status, payload, content_type="application/json"):
        """Next answer for this gateway (queued, one per request)."""
        body = payload if isinstance(payload, str) else json.dumps(payload)
        self.scripted.setdefault(gateway_id, []).append((status, body, content_type))

    def error(self, gateway_id, status, code):
        self.script(gateway_id, status, {"ok": False, "error": code})

    def calls_for(self, path=None, gateway_id=None):
        return [
            c
            for c in self.calls
            if (path is None or c.path == path) and (gateway_id is None or c.body["gateway_id"] == gateway_id)
        ]

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.calls.append(Call(request.path, dict(request.headers), body))
        if self.delay:
            await asyncio.sleep(self.delay)
        gw_id = body["gateway_id"]
        if self.scripted.get(gw_id):
            status, text, content_type = self.scripted[gw_id].pop(0)
            return web.Response(status=status, text=text, content_type=content_type)
        if request.path in self.failing:
            status, code = self.failing[request.path]
            return web.json_response({"ok": False, "error": code}, status=status)
        gw = self.gateways.get(gw_id)
        if not gw or gw["account"] != body["account"] or gw["tag"] != body["tag"]:
            return web.json_response({"ok": False, "error": "verification_failed"}, status=403)
        if request.path == "/v1/refresh":
            return web.json_response(
                {
                    "ok": True,
                    "generated_at": "2026-12-03T00:00:00Z",
                    "gateway": {"id": gw_id, "local_key": gw["local_key"]},
                    "children": [{"id": c["id"], "node_id": c["node_id"]} for c in gw["children"]],
                }
            )
        return web.json_response(
            {
                "ok": True,
                "generated_at": "2026-12-03T00:00:00Z",
                "gateway": {
                    "id": gw_id,
                    "name": gw["name"],
                    "local_key": gw["local_key"],
                    "category": "wg2",
                    "online": True,
                },
                "children": gw["children"],
                **({"specs_unavailable": True} if gw.get("specs_unavailable") else {}),
            }
        )


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


@pytest.fixture
async def broker():
    fake = FakeBroker()
    app = web.Application()
    app.router.add_post("/v1/onboard", fake.handle)
    app.router.add_post("/v1/refresh", fake.handle)
    server = TestServer(app)
    await server.start_server()
    fake.base_url = str(server.make_url("")).rstrip("/")
    fake.session = aiohttp.ClientSession()
    fake.server = server
    yield fake
    await fake.session.close()
    await server.close()


@pytest.fixture
def two_gateways(broker):
    kids_a = [child("bf01lampa", "a4c1a001"), child("bf02plugA", "a4c1a002", "cz")]
    broker.gateways[GW_A] = gateway(ACCOUNT_A, TAG_A, KEY_A, kids_a)
    broker.gateways[GW_B] = gateway(ACCOUNT_B, TAG_B, KEY_B, [child("bf11motionb", "a4c1b001", "pir")], name="Hub B")
    return broker


def make_api(broker, gateways=None, **kwargs):
    kwargs.setdefault("user_agent", USER_AGENT)
    api = RelayCloudApi(broker.session, broker.base_url, gateways, **kwargs)
    api._now = Clock()
    return api


GATEWAY_A = {"gateway_id": GW_A, "account": ACCOUNT_A, "tag": TAG_A, "host": "192.168.1.50"}
GATEWAY_B = {"gateway_id": GW_B, "account": ACCOUNT_B, "tag": TAG_B, "host": "192.168.1.51"}


def assert_no_secrets(text):
    for secret in SECRETS + (GW_A, GW_B):
        assert secret not in text, "a secret leaked"


# ---------------------------------------------------------------- onboard / refresh
async def test_onboard_success_shapes_devices_like_the_cloud_api(two_gateways):
    api = make_api(two_gateways)

    devices = await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    assert [c.path for c in two_gateways.calls] == ["/v1/onboard"]
    # Exactly the three values go out, nothing else (no IP, no host).
    assert two_gateways.calls[0].body == {"gateway_id": GW_A, "account": ACCOUNT_A, "tag": TAG_A}
    assert set(devices) == {GW_A, "bf01lampa", "bf02plugA"}
    gw = api.device_list[GW_A]
    assert gw == {
        "id": GW_A,
        "name": "Hub",
        "local_key": KEY_A,
        "category": "wg2",
        "online": True,
        "gateway_id": None,
    }
    lamp = api.device_list["bf01lampa"]
    assert lamp["local_key"] == KEY_A  # a child talks through its gateway
    assert lamp["gateway_id"] == GW_A
    assert lamp["node_id"] == "a4c1a001"
    fields = {"id", "name", "node_id", "category", "model", "product_name", "product_id", "online", "dps_data"}
    assert fields <= set(lamp)
    assert api.gateways == [{"gateway_id": GW_A, "account": ACCOUNT_A, "tag": TAG_A}]


async def test_dps_data_is_served_without_network(two_gateways):
    api = make_api(two_gateways)
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    before = len(two_gateways.calls)

    assert await api.async_get_device_functions("bf01lampa") == dps("switch_bf01lampa")
    assert await api.async_get_device_functions(GW_A) == {}  # the hub has no DPs
    assert await api.async_get_device_functions("unknown") == {}
    assert len(two_gateways.calls) == before
    assert set(api.cached_device_list) == {"bf01lampa", "bf02plugA"}


@pytest.mark.parametrize(
    "in_the_app,shown",
    [
        (f"客廳網關 #{TAG_A}", "客廳網關"),
        (f"客廳網關 {TAG_A}", "客廳網關"),
        (f"#{TAG_A} 客廳網關", "客廳網關"),
        (f"#{TAG_A}", GW_A),
        ("客廳網關", "客廳網關"),
        # A tag added earlier and not deleted is still accepted by the broker.
        (f"客廳網關 #0ldTag9aB3cD #{TAG_A}", "客廳網關"),
        (f"客廳網關 #{TAG_A} ＃0ldTag9aB3cD", "客廳網關"),
        (f"#0ldTag9aB3cD #{TAG_A}", GW_A),
        # Not shaped like a tag from the installer page: part of the name.
        (f"網關 #2 #{TAG_A}", "網關 #2"),
        (f"Hub #upstairs-hall #{TAG_A}", "Hub #upstairs-hall"),
    ],
)
async def test_the_gateway_name_is_kept_without_the_tag(two_gateways, in_the_app, shown):
    # The name reaches device lists, messages and the log; the tag must not.
    two_gateways.gateways[GW_A]["name"] = in_the_app
    api = make_api(two_gateways)

    devices = await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    assert devices[GW_A]["name"] == shown
    assert api.device_list[GW_A]["name"] == shown

    listed = make_api(two_gateways, [GATEWAY_A])
    await listed.async_get_devices_list()
    assert listed.device_list[GW_A]["name"] == shown


async def test_refresh_updates_key_and_membership_but_keeps_known_data(two_gateways):
    api = make_api(two_gateways)
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    gw = two_gateways.gateways[GW_A]
    gw["local_key"] = "KeyRotated0000000"
    gw["children"] = [child("bf01lampa", "a4c1a099"), child("bf03newone", "a4c1a003")]  # plug gone, new one added

    await api.async_refresh_gateway(GW_A)

    assert two_gateways.calls[-1].path == "/v1/refresh"
    assert set(api.device_list) == {GW_A, "bf01lampa", "bf03newone"}
    assert api.device_list[GW_A]["local_key"] == "KeyRotated0000000"
    assert api.device_list[GW_A]["name"] == "Hub"  # refresh carries no name; the old one stays
    lamp = api.device_list["bf01lampa"]
    assert lamp["local_key"] == "KeyRotated0000000"
    assert lamp["node_id"] == "a4c1a099"
    assert lamp["name"] == "bf01lampa name"
    assert lamp["dps_data"] == dps("switch_bf01lampa")
    new = api.device_list["bf03newone"]
    assert new["gateway_id"] == GW_A and new["local_key"] == "KeyRotated0000000"
    assert new["dps_data"] == {}  # a refresh does not carry DP specs


async def test_refresh_of_an_unknown_gateway_is_a_bad_request(two_gateways):
    api = make_api(two_gateways)
    with pytest.raises(RelayError) as exc:
        await api.async_refresh_gateway(GW_A)
    assert exc.value.code == "bad_request"
    assert two_gateways.calls == []


async def test_devices_list_onboards_first_then_refreshes_and_completes_new_children(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A])
    assert await api.async_get_devices_list() == "ok"
    assert [c.path for c in two_gateways.calls] == ["/v1/onboard"]

    api._now.advance(60)
    assert await api.async_get_devices_list(force_update=True) == "ok"
    assert [c.path for c in two_gateways.calls] == ["/v1/onboard", "/v1/refresh"]

    # A device added in the app: the refresh only knows id + node_id, so the
    # list call follows up with a full onboard to get its name and DP specs.
    two_gateways.gateways[GW_A]["children"].append(child("bf03newone", "a4c1a003"))
    api._now.advance(60)
    assert await api.async_get_devices_list(force_update=True) == "ok"
    assert [c.path for c in two_gateways.calls][2:] == ["/v1/refresh", "/v1/onboard"]
    assert api.device_list["bf03newone"]["name"] == "bf03newone name"
    assert await api.async_get_device_functions("bf03newone") == dps("switch_bf03newone")


async def test_calls_are_paced_like_the_legacy_cloud_client(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A])
    await api.async_get_devices_list()

    await api.async_get_devices_list(force_update=True)  # < 10 s ago
    api._now.advance(11)
    await api.async_get_devices_list()  # forced interval passed, but not the 300 s one
    assert len(two_gateways.calls) == 1

    await api.async_get_devices_list(force_update=True)
    assert len(two_gateways.calls) == 2
    api._now.advance(301)
    await api.async_get_devices_list()
    assert len(two_gateways.calls) == 3


async def test_concurrent_list_calls_share_one_broker_call(two_gateways):
    """A gateway going down makes every child ask for the key at once."""
    api = make_api(two_gateways, [GATEWAY_A])
    await asyncio.gather(*(api.async_get_devices_list(force_update=True) for _ in range(5)))
    assert len(two_gateways.calls) == 1


async def test_gateway_id_tag_and_account_are_cleaned_up(two_gateways):
    api = make_api(two_gateways)
    await api.async_onboard_gateway(f" {GW_A} ", f" {ACCOUNT_A} ", f" #{TAG_A} ")
    assert two_gateways.calls[0].body == {"gateway_id": GW_A, "account": ACCOUNT_A, "tag": TAG_A}


async def test_a_child_first_seen_by_an_explicit_refresh_is_still_completed(two_gateways):
    """The key refresher (connect path) calls async_refresh_gateway directly;
    the child it discovers must not stay a nameless placeholder forever."""
    api = make_api(two_gateways, [GATEWAY_A])
    await api.async_get_devices_list()
    two_gateways.gateways[GW_A]["children"].append(child("bf03newone", "a4c1a003"))

    await api.async_refresh_gateway(GW_A)
    assert api.device_list["bf03newone"]["dps_data"] == {}
    api._now.advance(11)
    await api.async_refresh_gateway(GW_A)  # a second light refresh changes nothing
    api._now.advance(11)

    await api.async_get_devices_list(force_update=True)

    assert [c.path for c in two_gateways.calls][-2:] == ["/v1/refresh", "/v1/onboard"]
    assert api.device_list["bf03newone"]["name"] == "bf03newone name"
    assert await api.async_get_device_functions("bf03newone") == dps("switch_bf03newone")
    api._now.advance(11)
    await api.async_get_devices_list(force_update=True)  # complete now: refresh only
    assert two_gateways.calls[-1].path == "/v1/refresh"


@pytest.mark.parametrize(
    "status, code", [(403, "verification_failed"), (429, "locked"), (400, "bad_request")]
)
async def test_rejected_values_are_not_retried_by_the_background_sync(two_gateways, status, code):
    """Each failed verification counts toward the broker's lockout, so HA must
    not keep its own gateway locked by re-sending values that were refused."""
    api = make_api(two_gateways, [GATEWAY_A])
    two_gateways.error(GW_A, status, code)
    assert await api.async_get_devices_list() == code

    for _ in range(80):  # a child retrying every ~11 s for almost 15 minutes
        api._now.advance(11)
        assert await api.async_get_devices_list(force_update=True) == code
    assert len(two_gateways.calls) == 1
    api.add_gateway(GW_A, ACCOUNT_A, TAG_A)  # the same values again lift nothing
    assert await api.async_get_devices_list(force_update=True) == code
    assert len(two_gateways.calls) == 1

    api._now.advance(25)  # 15 minutes since the refusal
    assert await api.async_get_devices_list() == "ok"
    assert len(two_gateways.calls) == 2


async def test_an_explicit_onboard_is_never_held_back(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A])
    await api.async_get_devices_list()
    two_gateways.error(GW_A, 403, "verification_failed")
    with pytest.raises(RelayError):
        await api.async_refresh_gateway(GW_A)

    assert await api.async_get_devices_list(force_update=True) == "verification_failed"  # backed off
    assert len(two_gateways.calls) == 2
    with pytest.raises(RelayError) as held:
        await api.async_refresh_gateway(GW_A)
    assert held.value.code == "verification_failed" and held.value.retry_in == 1800
    assert len(two_gateways.calls) == 2
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)  # the user submitted the form
    assert len(two_gateways.calls) == 3 and api.errors == {}
    await api.async_refresh_gateway(GW_A)  # accepted since: nothing left to hold back
    assert len(two_gateways.calls) == 4


async def test_a_reload_does_not_ask_again_about_refused_values(two_gateways):
    """Saving one gateway reloads the entry; the others' refused tags must not use
    up the failures the broker allows (5 in 15 minutes) before it locks them."""
    old, new = "OldTag7Kq9mP2xLd", TAG_A
    refused, clock = {}, Clock()

    def reloaded(tag):
        api = make_api(two_gateways, [{**GATEWAY_A, "tag": tag}, GATEWAY_B], refused=refused)
        api._now = clock
        return api

    with pytest.raises(RelayError):
        await reloaded(old).async_refresh_gateway(GW_A)
    for _ in range(3):
        api = reloaded(old)
        # Opening the settings and a failing connection, at the same moment.
        listed, refresh = await asyncio.gather(
            api.async_get_devices_list(), api.async_refresh_gateway(GW_A), return_exceptions=True
        )
        assert listed == refresh.code == "verification_failed"
        assert api.errors == {GW_A: "verification_failed"} and GW_B in api.device_list
        clock.advance(60)
    assert len(two_gateways.calls_for(gateway_id=GW_A)) == 1

    # A new tag is asked about at once, in the form as well as after saving it.
    assert GW_A in await reloaded(old).async_onboard_gateway(GW_A, ACCOUNT_A, new)
    assert GW_A in await reloaded(new).async_refresh_gateway(GW_A)
    assert len(two_gateways.calls_for(gateway_id=GW_A)) == 3

    # The old tag, put back on the name, is found when the wait is over.
    two_gateways.gateways[GW_A]["tag"] = old
    clock.advance(1800 - 180)
    assert GW_A in await reloaded(old).async_refresh_gateway(GW_A)
    assert GW_A in await reloaded(old).async_refresh_gateway(GW_A)


async def test_two_paths_waiting_for_one_refusal_ask_once(two_gateways):
    two_gateways.delay = 0.05
    api = make_api(two_gateways, [{**GATEWAY_A, "tag": "WrongTag12345678"}])
    listing = asyncio.create_task(api.async_get_devices_list())
    await asyncio.sleep(0.02)  # the settings menu asks first, a failing connection right after
    with pytest.raises(RelayError):
        await api.async_refresh_gateway(GW_A)
    await listing
    assert len(two_gateways.calls) == 1


def quota_refusal(**more):
    return {"ok": False, "error": "verification_unavailable", "reason": "monthly_quota", **more}


def in_days(days):
    return dt_util.utcnow() + timedelta(days=days)


@pytest.mark.parametrize(
    "said, header, days",
    [
        (in_days(3).isoformat(), "60", 3),  # the date wins
        (in_days(3).strftime("%Y-%m-%dT%H:%M:%SZ"), None, 3),
        (in_days(3).replace(tzinfo=None).isoformat(), None, 3),  # taken as UTC
        (None, "172800", 2),
        ("soon", "172800", 2),
        (12, "172800", 2),
        ("2026-02-31T00:00:00Z", "172800", 2),
        ("2020-01-01T00:00:00Z", "172800", 2),  # over
        ("9999-12-31T23:59:59Z", "172800", 2),  # nobody waits that long
    ],
    ids=["date", "z", "naive", "none", "text", "number", "no-such-day", "past", "far"],
)
def test_when_the_quota_is_back(said, header, days):
    at = relay_api._quota_available_at(quota_refusal(available_at=said), header)
    assert abs(at - in_days(days)) < timedelta(hours=1)


@pytest.mark.parametrize("header", [None, "", "0", "-5", "99999999", "9" * 5000, "Fri, 01 Jan"])
@pytest.mark.parametrize("now", ["2026-12-01T00:00:00Z", "2026-12-31T23:59:59Z", "2027-01-31T12:00:00Z"])
def test_without_a_usable_date_it_is_the_next_month(monkeypatch, header, now):
    now = dt_util.parse_datetime(now)
    monkeypatch.setattr(relay_api.dt_util, "utcnow", lambda: now)
    at = relay_api._quota_available_at(quota_refusal(), header)
    # The 1st has begun even in the last time zone (UTC-12).
    assert (at.day, at.hour) == (1, 12) and at.month == now.month % 12 + 1
    assert timedelta(0) < at - now <= relay_api.MAX_QUOTA_WAIT


async def test_a_quota_refusal_is_known_by_its_reason(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A])
    two_gateways.script(GW_A, 503, quota_refusal(available_at=in_days(3).isoformat()))
    with pytest.raises(RelayError) as exc:
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert exc.value.code == "monthly_quota" and exc.value.status == 503
    assert exc.value.retry_in == pytest.approx(3 * 86400, abs=60)
    assert len(two_gateways.calls) == 1  # not retried

    two_gateways.script(GW_A, 503, quota_refusal(reason="other"))
    with pytest.raises(RelayError) as exc:
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert exc.value.code == "verification_unavailable"
    two_gateways.script(GW_A, 503, {"ok": False, "error": "monthly_quota"})  # not the contract
    with pytest.raises(RelayError) as exc:
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert exc.value.code == "upstream_error"


async def test_a_used_up_quota_silences_every_client_until_the_date(two_gateways):
    quota, clock = {}, Clock()

    def client():  # a reload, or the scratch client of a form
        api = make_api(two_gateways, [GATEWAY_A, GATEWAY_B], quota=quota)
        api._now = clock
        return api

    refusal = quota_refusal(available_at=in_days(3).isoformat())
    two_gateways.script(GW_A, 503, refusal)
    with pytest.raises(RelayError):
        await client().async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    api = client()
    assert await api.async_get_devices_list(force_update=True) == "monthly_quota"
    assert api.errors == {GW_A: "monthly_quota", GW_B: "monthly_quota"}
    assert len(two_gateways.calls) == 1 and api.quota_available_at

    # A key refresh may use the reserve, and says nothing about onboards.
    assert GW_B in await client().async_refresh_gateway(GW_B)
    assert client().quota_available_at
    two_gateways.script(GW_B, 503, refusal)
    with pytest.raises(RelayError):
        await client().async_refresh_gateway(GW_B)
    with pytest.raises(RelayError) as exc:
        await client().async_refresh_gateway(GW_A)
    assert (exc.value.code, exc.value.status) == ("monthly_quota", None)
    assert exc.value.available_at == client().quota_available_at
    assert len(two_gateways.calls) == 3

    # A submitted form always asks; an accepted one ends the wait for all.
    await client().async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert client().quota_available_at is None
    assert await client().async_get_devices_list() == "ok"
    assert len(two_gateways.calls) == 6

    two_gateways.script(GW_A, 503, refusal)
    with pytest.raises(RelayError):
        await client().async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    clock.advance(3 * 86400 + 60)
    assert await client().async_get_devices_list() == "ok"


async def test_verification_unavailable_is_retried_at_the_normal_pace(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A])
    two_gateways.error(GW_A, 503, "verification_unavailable")
    assert await api.async_get_devices_list() == "verification_unavailable"

    api._now.advance(11)
    assert await api.async_get_devices_list(force_update=True) == "ok"
    assert len(two_gateways.calls) == 2


async def test_an_answer_to_replaced_values_is_neither_applied_nor_counted(two_gateways):
    two_gateways.delay = 0.1
    api = make_api(two_gateways, [{**GATEWAY_A, "tag": "WrongTag12345678"}])
    task = asyncio.create_task(api.async_get_devices_list())
    await asyncio.sleep(0.03)  # the wrong tag is on its way

    api.add_gateway(GW_A, ACCOUNT_A, TAG_A)
    await task

    assert api.errors == {}  # the refusal was for values that are gone
    two_gateways.delay = 0
    assert await api.async_get_devices_list() == "ok"  # not held back
    assert two_gateways.calls[-1].body["tag"] == TAG_A and GW_A in api.device_list

    # ...and the other way round: data fetched with old values is not kept.
    two_gateways.delay = 0.1
    api.remove_gateway(GW_A)
    api.add_gateway(GW_A, ACCOUNT_A, TAG_A)
    task = asyncio.create_task(api.async_get_devices_list())
    await asyncio.sleep(0.03)
    api.add_gateway(GW_A, ACCOUNT_A, "WrongTag12345678")
    await task
    assert api.device_list == {}


async def test_a_lasting_failure_is_warned_about_once(two_gateways, caplog):
    caplog.set_level(logging.WARNING, logger=relay_api.__name__)
    api = make_api(two_gateways, [GATEWAY_A])
    for status, code in [(503, "verification_unavailable")] * 3 + [(502, "upstream_error")] * 2:
        two_gateways.error(GW_A, status, code)
    for _ in range(4):
        await api.async_get_devices_list(force_update=True)
        api._now.advance(11)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert "verification_unavailable" in warnings[0] and "upstream_error" in warnings[1]


# ---------------------------------------------------------------- connect
async def test_connect_without_gateways_is_fine(broker):
    assert await make_api(broker).async_connect() == (True, "ok")
    assert broker.calls == []


async def test_connect_success(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A, GATEWAY_B])
    assert await api.async_connect() == (True, "ok")
    assert api.errors == {}


@pytest.mark.parametrize(
    "status, code, reason",
    [
        (403, "verification_failed", "authentication_failed"),
        (429, "locked", "authentication_failed"),
        (503, "verification_unavailable", "authentication_failed"),
        (400, "bad_request", "authentication_failed"),
        (502, "upstream_error", "device_list_failed"),
    ],
)
async def test_connect_failure_names_the_reason(two_gateways, status, code, reason):
    api = make_api(two_gateways, [GATEWAY_A])
    for _ in range(2):  # a 502 is retried once
        two_gateways.error(GW_A, status, code)
    assert await api.async_connect() == (reason, code)
    assert api.device_list == {}


async def test_connect_network_failure_is_a_device_list_failure(broker):
    api = make_api(broker, [GATEWAY_A])
    await broker.server.close()
    assert await api.async_connect() == ("device_list_failed", "network")


async def test_connect_survives_one_bad_gateway(two_gateways):
    two_gateways.gateways[GW_B]["tag"] = "SomethingElse12345"
    api = make_api(two_gateways, [GATEWAY_A, GATEWAY_B])

    assert await api.async_connect() == (True, "ok")
    assert api.errors == {GW_B: "verification_failed"}
    assert GW_A in api.device_list and GW_B not in api.device_list


# ---------------------------------------------------------------- error mapping
def _ok(gateway_id, key, children):
    return {"ok": True, "gateway": {"id": gateway_id, "local_key": key}, "children": children}


@pytest.mark.parametrize(
    "status, body, content_type, code",
    [
        (400, {"ok": False, "error": "bad_request"}, "application/json", "bad_request"),
        (403, {"ok": False, "error": "verification_failed"}, "application/json", "verification_failed"),
        (429, {"ok": False, "error": "locked"}, "application/json", "locked"),
        (502, {"ok": False, "error": "upstream_error"}, "application/json", "upstream_error"),
        (503, {"ok": False, "error": "verification_unavailable"}, "application/json", "verification_unavailable"),
        (500, {"ok": False, "error": "server_misconfigured"}, "application/json", "upstream_error"),
        (404, "<html>not here</html>", "text/html", "upstream_error"),
        # Cloudflare's block page is a 403 too; it must not read as "wrong tag".
        (403, "<html>error code: 1010</html>", "text/html", "upstream_error"),
        (503, "<html>maintenance</html>", "text/html", "upstream_error"),
        (200, "not json", "text/plain", "upstream_error"),
        (200, {"ok": False, "error": "locked"}, "application/json", "locked"),
        (200, {"ok": True}, "application/json", "upstream_error"),
        (200, {"ok": True, "gateway": {"id": GW_A}, "children": []}, "application/json", "upstream_error"),  # no key
        # another gateway's id in the answer
        (200, _ok(GW_B, KEY_B, []), "application/json", "upstream_error"),
        # a child without an id / a children field that is not a list
        (200, _ok(GW_A, KEY_A, [{"node_id": "x"}]), "application/json", "upstream_error"),
        (200, _ok(GW_A, KEY_A, "oops"), "application/json", "upstream_error"),
        (418, {"ok": False, "error": "teapot"}, "application/json", "upstream_error"),
    ],
)
async def test_every_answer_maps_to_one_relay_error_code(two_gateways, status, body, content_type, code):
    api = make_api(two_gateways)
    for _ in range(2):  # transient statuses are tried twice
        two_gateways.script(GW_A, status, body, content_type)

    with pytest.raises(RelayError) as exc:
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    assert exc.value.code == code
    if status != 200:  # a malformed 200 is caught while parsing, after the HTTP layer
        assert exc.value.status == status
    assert str(exc.value) == code
    assert api.device_list == {}


@pytest.mark.parametrize("status", [400, 403, 404, 429, 503])
async def test_client_errors_and_unavailable_are_not_retried(two_gateways, status):
    api = make_api(two_gateways)
    two_gateways.script(GW_A, status, {"ok": False, "error": "whatever"})
    two_gateways.script(GW_A, 200, "never reached", "text/plain")

    with pytest.raises(RelayError):
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    assert len(two_gateways.calls) == 1


async def test_a_transient_failure_is_retried_once(two_gateways):
    api = make_api(two_gateways)
    error_page = "<html>bad gateway</html>"
    two_gateways.script(GW_A, 502, error_page, "text/html")

    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert len(two_gateways.calls) == 2 and GW_A in api.device_list

    for _ in range(3):
        two_gateways.script(GW_B, 502, error_page, "text/html")
    with pytest.raises(RelayError) as exc:
        await api.async_onboard_gateway(GW_B, ACCOUNT_B, TAG_B)
    assert exc.value.code == "upstream_error"
    assert len(two_gateways.calls_for(gateway_id=GW_B)) == 2  # not three


async def test_the_brokers_own_upstream_error_is_not_retried(two_gateways):
    """It already asked Tuya: asking again at once only spends the shared quota."""
    api = make_api(two_gateways)
    two_gateways.error(GW_A, 502, "upstream_error")

    with pytest.raises(RelayError) as exc:
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    assert exc.value.code == "upstream_error"
    assert len(two_gateways.calls) == 1


# ---------------------------------------------------------------- transport details
async def test_custom_user_agent_is_sent_and_never_the_python_default(two_gateways):
    api = make_api(two_gateways)
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert two_gateways.calls[0].headers["User-Agent"] == USER_AGENT
    assert two_gateways.calls[0].headers["Content-Type"].startswith("application/json")

    default = RelayCloudApi(two_gateways.session, two_gateways.base_url)
    await default.async_onboard_gateway(GW_B, ACCOUNT_B, TAG_B)
    ua = two_gateways.calls[-1].headers["User-Agent"]
    manifest = json.loads((Path(relay_api.__file__).parents[1] / "manifest.json").read_text())
    assert ua == f"WoowtechHome-LocalTuya/{manifest['version']}"
    assert "Python" not in ua and "aiohttp" not in ua


def test_default_timeouts_follow_the_contract():
    timeout = RelayCloudApi(Mock(), "https://broker.invalid")._timeout
    assert (timeout.connect, timeout.total) == (10, 60)


@pytest.mark.parametrize("base_url", [None, "", "  "])
def test_no_address_means_the_public_broker(base_url):
    assert relay_api.DEFAULT_RELAY_URL == "https://home-keys.woowtech.io"
    assert RelayCloudApi(Mock(), base_url)._base_url == relay_api.DEFAULT_RELAY_URL


async def test_the_default_address_is_the_one_called():
    session = StubSession(exc=aiohttp.ClientConnectionError())
    with pytest.raises(RelayError):
        await RelayCloudApi(session, None).async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert session.urls == ["https://home-keys.woowtech.io/v1/onboard"] * 2


class StubSession:
    """aiohttp session whose post() raises, to hit failure modes a server can't."""

    def __init__(self, exc=None, response=None):
        self.exc, self.response, self.posts, self.urls = exc, response, 0, []

    def post(self, url, *args, **kwargs):
        self.posts += 1
        self.urls.append(url)
        if self.exc:
            raise self.exc
        return self.response


async def test_nothing_is_sent_over_plain_http():
    """An entry stored with an http address must not put the tag on the wire."""
    session = StubSession(exc=AssertionError("a request was made"))
    api = RelayCloudApi(session, "http://broker.invalid")
    with pytest.raises(RelayError) as exc:
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert exc.value.code == "network"
    assert session.posts == 0


async def test_redirects_are_not_followed(two_gateways):
    """A 307 would post the three values again, wherever it points."""
    api = make_api(two_gateways)
    two_gateways.script(GW_A, 307, "", "text/plain")
    with patch.object(
        two_gateways.session, "post", wraps=two_gateways.session.post
    ) as post:
        with pytest.raises(RelayError) as exc:
            await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert exc.value.code == "upstream_error"
    assert post.call_args.kwargs["allow_redirects"] is False


async def test_timeout_is_a_network_error_and_is_not_retried():
    session = StubSession(exc=asyncio.TimeoutError())
    api = RelayCloudApi(session, "https://broker.invalid")
    with pytest.raises(RelayError) as exc:
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert exc.value.code == "network"
    assert session.posts == 1


async def test_a_real_slow_broker_times_out_as_network(two_gateways):
    two_gateways.delay = 0.5
    api = make_api(two_gateways, timeout=aiohttp.ClientTimeout(total=0.05))
    with pytest.raises(RelayError) as exc:
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert exc.value.code == "network"


async def test_connection_errors_are_retried_once_then_network():
    session = StubSession(exc=aiohttp.ClientConnectionError("boom"))
    api = RelayCloudApi(session, "https://broker.invalid")
    with pytest.raises(RelayError) as exc:
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert exc.value.code == "network"
    assert session.posts == 2


async def test_an_oversized_answer_is_refused():
    class Resp:
        status, content_length = 200, relay_api.MAX_RESPONSE_BYTES + 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def read(self):
            raise AssertionError("must not read it")

    api = RelayCloudApi(StubSession(response=Resp()), "https://broker.invalid")
    with pytest.raises(RelayError) as exc:
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert exc.value.code == "upstream_error"


async def test_a_home_assistant_object_gets_the_shared_session(two_gateways, monkeypatch):
    hass = HomeAssistant("")
    monkeypatch.setattr(relay_api, "async_get_clientsession", lambda h: two_gateways.session if h is hass else None)
    api = RelayCloudApi(hass, two_gateways.base_url + "/", user_agent=USER_AGENT)  # trailing slash is fine
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert GW_A in api.device_list


# ---------------------------------------------------------------- secrets
async def test_secrets_never_reach_logs_or_exceptions(two_gateways, caplog):
    caplog.set_level(logging.DEBUG)
    api = make_api(two_gateways, [GATEWAY_A, GATEWAY_B])
    problems = []

    async def attempt(coro):
        try:
            await coro
        except RelayError as ex:
            problems.append("".join(traceback.format_exception(ex)) + repr(ex) + str(ex))

    # success paths
    await api.async_connect()
    api._now.advance(60)
    await api.async_get_devices_list(force_update=True)
    # every kind of failure
    answers = [(403, "verification_failed"), (429, "locked"), (503, "verification_unavailable"), (400, "bad_request")]
    for status, code in answers:
        two_gateways.error(GW_A, status, code)
        await attempt(api.async_refresh_gateway(GW_A))
    two_gateways.script(GW_A, 403, "<html>1010</html>", "text/html")
    await attempt(api.async_refresh_gateway(GW_A))
    two_gateways.script(GW_A, 200, '{"ok":true,"gateway":{"id":"%s","local_key":"%s"},"children":"x"}' % (GW_A, KEY_A))
    await attempt(api.async_refresh_gateway(GW_A))
    # Even an exception that itself carries secrets must not travel on.
    leaky = StubSession(exc=aiohttp.ClientConnectionError(f"{TAG_A} {ACCOUNT_A}"))
    bad = RelayCloudApi(leaky, "https://broker.invalid")
    await attempt(bad.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A))
    bad = RelayCloudApi(StubSession(exc=asyncio.TimeoutError(TAG_A)), "https://broker.invalid")
    await attempt(bad.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A))

    assert len(problems) == 8
    assert caplog.records, "the test should have produced log lines"
    assert_no_secrets(caplog.text)
    for text in problems:
        assert_no_secrets(text)
    # The object itself is safe to print as well.
    assert_no_secrets(repr(api) + str(api))


def test_relay_error_message_is_only_the_code():
    ex = RelayError("locked", 429)
    assert str(ex) == "locked" and ex.args == ("locked",) and ex.code == "locked" and ex.status == 429


# ---------------------------------------------------------------- several gateways
async def test_two_gateways_are_merged_with_explicit_gateway_ids(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A, GATEWAY_B])  # the extra "host" key is ignored
    assert await api.async_get_devices_list() == "ok"

    assert set(api.device_list) == {GW_A, GW_B, "bf01lampa", "bf02plugA", "bf11motionb"}
    assert api.device_list["bf01lampa"]["gateway_id"] == GW_A
    assert api.device_list["bf11motionb"]["gateway_id"] == GW_B
    assert api.device_list["bf01lampa"]["local_key"] == KEY_A
    assert api.device_list["bf11motionb"]["local_key"] == KEY_B
    assert api.device_list[GW_A]["gateway_id"] is None and api.device_list[GW_B]["gateway_id"] is None
    assert set(gateway_children(GW_A, api.device_list)) == {"bf01lampa", "bf02plugA"}
    assert set(gateway_children(GW_B, api.device_list)) == {"bf11motionb"}
    assert get_gateway_by_deviceid("bf11motionb", api.device_list).id == GW_B
    assert await api.async_get_device_functions("bf11motionb") == dps("switch_bf11motionb")
    assert set(api.cached_device_list) == {"bf01lampa", "bf02plugA", "bf11motionb"}
    # Each gateway asked once, with its own three values.
    assert {c.body["gateway_id"]: c.body["account"] for c in two_gateways.calls} == {GW_A: ACCOUNT_A, GW_B: ACCOUNT_B}


async def test_gateways_property_is_a_copy(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A])
    api.gateways.append({"gateway_id": "x"})
    api.gateways[0]["tag"] = "changed"
    assert api.gateways == [{"gateway_id": GW_A, "account": ACCOUNT_A, "tag": TAG_A}]
    api.errors["x"] = "y"
    assert api.errors == {}


async def test_one_failing_gateway_keeps_the_others_and_its_own_last_data(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A, GATEWAY_B])
    await api.async_connect()
    two_gateways.gateways[GW_A]["local_key"] = "KeyRotated0000000"
    two_gateways.error(GW_B, 503, "verification_unavailable")
    api._now.advance(60)

    assert await api.async_get_devices_list(force_update=True) == "verification_unavailable"

    assert api.errors == {GW_B: "verification_unavailable"}
    assert api.device_list[GW_A]["local_key"] == "KeyRotated0000000"  # A moved on
    assert api.device_list["bf01lampa"]["local_key"] == "KeyRotated0000000"
    assert api.device_list[GW_B]["local_key"] == KEY_B  # B keeps its last good data
    assert api.device_list["bf11motionb"]["dps_data"] == dps("switch_bf11motionb")

    api._now.advance(60)  # recovery clears the error
    assert await api.async_get_devices_list(force_update=True) == "ok"
    assert api.errors == {}


async def test_a_failing_first_gateway_does_not_hide_the_second(two_gateways):
    two_gateways.gateways[GW_A]["tag"] = "NotTheTag1234567"
    api = make_api(two_gateways, [GATEWAY_A, GATEWAY_B])

    assert await api.async_get_devices_list() == "verification_failed"

    assert api.errors == {GW_A: "verification_failed"}
    assert set(api.device_list) == {GW_B, "bf11motionb"}


async def test_removed_gateway_disappears_with_its_children(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A, GATEWAY_B])
    await api.async_connect()
    two_gateways.error(GW_B, 503, "verification_unavailable")
    api._now.advance(60)
    await api.async_get_devices_list(force_update=True)
    assert GW_B in api.errors
    calls = len(two_gateways.calls_for(gateway_id=GW_B))

    api.remove_gateway(GW_B)

    assert set(api.device_list) == {GW_A, "bf01lampa", "bf02plugA"}
    assert "bf11motionb" not in api.cached_device_list
    assert api.errors == {}
    assert [g["gateway_id"] for g in api.gateways] == [GW_A]
    api._now.advance(60)
    await api.async_get_devices_list(force_update=True)
    assert len(two_gateways.calls_for(gateway_id=GW_B)) == calls  # never asked again
    api.remove_gateway("never-added")  # harmless


async def test_removing_a_gateway_while_it_is_being_fetched(two_gateways):
    two_gateways.delay = 0.1
    api = make_api(two_gateways, [GATEWAY_A, GATEWAY_B])
    task = asyncio.create_task(api.async_get_devices_list(force_update=True))
    await asyncio.sleep(0.03)  # both requests are in flight

    api.remove_gateway(GW_B)
    assert await task == "ok"

    assert set(api.device_list) == {GW_A, "bf01lampa", "bf02plugA"}
    assert api.errors == {}


async def test_device_list_object_is_updated_in_place(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A])
    held, held_cache = api.device_list, api.cached_device_list
    await api.async_get_devices_list()
    api.remove_gateway(GW_A)
    assert held is api.device_list and held_cache is api.cached_device_list
    assert held == {} and held_cache == {}


async def test_correcting_a_tag_takes_effect_on_the_next_sync(two_gateways):
    api = make_api(two_gateways, [{**GATEWAY_A, "tag": "WrongTag12345678"}])
    assert await api.async_get_devices_list() == "verification_failed"

    api.add_gateway(GW_A, ACCOUNT_A, TAG_A)  # no waiting for the pacing interval
    assert await api.async_get_devices_list() == "ok"
    assert api.errors == {} and GW_A in api.device_list


async def test_onboarding_a_new_gateway_registers_it_only_when_accepted(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A])
    await api.async_get_devices_list()

    with pytest.raises(RelayError) as exc:
        await api.async_onboard_gateway(GW_B, ACCOUNT_B, "WrongTag12345678")
    assert exc.value.code == "verification_failed"
    assert [g["gateway_id"] for g in api.gateways] == [GW_A]
    assert api.errors == {}  # nothing registered, nothing to report

    devices = await api.async_onboard_gateway(GW_B, ACCOUNT_B, TAG_B)
    assert set(devices) == {GW_B, "bf11motionb"}
    assert [g["gateway_id"] for g in api.gateways] == [GW_A, GW_B]
    assert GW_A in api.device_list and GW_B in api.device_list


async def test_a_typo_cannot_damage_a_working_gateway(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A])
    await api.async_get_devices_list()

    with pytest.raises(RelayError):
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, "WrongTag12345678")

    assert api.gateways == [{"gateway_id": GW_A, "account": ACCOUNT_A, "tag": TAG_A}]  # old tag kept
    assert api.device_list[GW_A]["local_key"] == KEY_A  # old data kept
    # The configured values still work: the typo is the caller's error, not
    # the gateway's, and must not hold back its own sync.
    assert api.errors == {}
    api._now.advance(11)
    assert await api.async_get_devices_list(force_update=True) == "ok"
    assert two_gateways.calls[-1].path == "/v1/refresh" and two_gateways.calls[-1].body["tag"] == TAG_A


async def test_a_failing_reonboard_with_the_configured_values_is_recorded(two_gateways):
    api = make_api(two_gateways, [GATEWAY_A])
    await api.async_get_devices_list()
    two_gateways.gateways[GW_A]["tag"] = "RenamedInApp1234"  # the tag was revoked in the app

    with pytest.raises(RelayError):
        await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    assert api.errors == {GW_A: "verification_failed"}
    assert api.device_list[GW_A]["local_key"] == KEY_A


async def test_a_device_id_is_never_claimed_twice(two_gateways):
    """A broker bug (or a shared child) must not let one gateway overwrite another."""
    two_gateways.gateways[GW_B]["children"].append(child("bf01lampa", "a4c1b777"))  # also in A
    two_gateways.gateways[GW_B]["children"].append(child(GW_A, "a4c1b778"))  # an id equal to gateway A
    api = make_api(two_gateways, [GATEWAY_A, GATEWAY_B])

    assert await api.async_get_devices_list() == "ok"

    assert api.device_list["bf01lampa"]["gateway_id"] == GW_A  # first one wins
    assert api.device_list["bf01lampa"]["node_id"] == "a4c1a001"
    assert api.device_list[GW_A]["gateway_id"] is None and "node_id" not in api.device_list[GW_A]
    assert set(gateway_children(GW_B, api.device_list)) == {"bf11motionb"}


# ------------------------------------ the cloud withholds DP specs (quota, plan)
def withhold_specs(gw, *ids):
    """The broker's answer then: keys as usual, a flag, and no datapoints for
    `ids` (every child without them)."""
    gw["specs_unavailable"] = True
    for row in gw["children"]:
        if not ids or row["id"] in ids:
            row["dps_data"] = {}


def marked(api):
    return {k for k, v in api.device_list.items() if v.get(relay_api.SPECS_UNAVAILABLE)}


async def test_withheld_specs_are_not_an_error_and_mark_only_the_empty_children(
    two_gateways, caplog
):
    withhold_specs(two_gateways.gateways[GW_A], "bf02plugA")
    api = make_api(two_gateways, [GATEWAY_A, GATEWAY_B])

    assert await api.async_get_devices_list() == "ok"

    assert api.errors == {}
    assert api.device_list[GW_A]["local_key"] == KEY_A
    assert api.device_list["bf02plugA"]["local_key"] == KEY_A
    assert marked(api) == {"bf02plugA"}  # not the hub, not the lamp, not gateway B

    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)  # said once, not every time
    assert caplog.text.count("without all datapoint specs") == 1
    assert_no_secrets(caplog.text)


async def test_the_first_key_recovery_after_a_restart_is_a_light_one(two_gateways):
    """Broker data lives in memory; the key alone still does not take an onboard,
    which the monthly quota may refuse while a refresh has a reserve."""
    api = make_api(two_gateways, [GATEWAY_A])
    refresher = relay_support.RelayKeyRefresher(api, interval=0)

    assert await refresher.refresh(GW_A) == KEY_A
    assert [c.path for c in two_gateways.calls] == ["/v1/refresh"]
    lamp = api.device_list["bf01lampa"]
    assert (lamp["node_id"], lamp["gateway_id"]) == ("a4c1a001", GW_A)

    two_gateways.gateways[GW_A]["local_key"] = "KeyRotated0000000"
    assert await refresher.refresh(GW_A, key_in_use=KEY_A) == "KeyRotated0000000"
    assert two_gateways.calls[-1].path == "/v1/refresh"  # recovery stays light
    assert api.device_list["bf01lampa"]["local_key"] == "KeyRotated0000000"

    # The list for adding a device fills in the names and datapoints.
    withhold_specs(two_gateways.gateways[GW_A])
    api._now.advance(11)
    await api.async_get_devices_list(force_update=True)
    assert [c.path for c in two_gateways.calls[-2:]] == ["/v1/refresh", "/v1/onboard"]
    assert api.device_list["bf01lampa"]["name"] == "bf01lampa name"
    await refresher.refresh(GW_A)
    assert marked(api) == {"bf01lampa", "bf02plugA"}  # a refresh does not clear it


async def test_withheld_specs_are_asked_for_again_at_the_normal_pace(two_gateways):
    gw = two_gateways.gateways[GW_A]
    withhold_specs(gw)
    api = make_api(two_gateways, [GATEWAY_A])
    await api.async_get_devices_list()

    api._now.advance(60)
    await api.async_get_devices_list(force_update=True)  # too soon: no extra calls
    assert len(two_gateways.calls) == 1
    api._now.advance(301)
    await api.async_get_devices_list()  # still withheld
    del gw["specs_unavailable"]
    gw["children"] = [child("bf01lampa", "a4c1a001"), child("bf02plugA", "a4c1a002", "cz")]
    api._now.advance(301)
    await api.async_get_devices_list()

    again = ["/v1/refresh", "/v1/onboard"]
    assert [c.path for c in two_gateways.calls] == ["/v1/onboard", *again, *again]
    assert marked(api) == set()
    assert await api.async_get_device_functions("bf01lampa") == dps("switch_bf01lampa")
    api._now.advance(301)
    await api.async_get_devices_list()  # complete now: the light refresh again
    assert two_gateways.calls[-1].path == "/v1/refresh"


async def test_an_answer_cut_short_keeps_the_datapoints_already_known(two_gateways):
    gw = two_gateways.gateways[GW_A]
    full = {
        "1": {"id": 1, "code": "switch_led", "values": "{}", "accessMode": "rw"},
        "3": {"id": 3, "code": "bright_value"},
    }
    gw["children"][0]["dps_data"] = full
    api = make_api(two_gateways)
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    # One source left for the lamp (less about DP 1, a DP 2 not seen before,
    # nothing about DP 3), none for the plug.
    gw["children"][0]["dps_data"] = {"1": {"code": "switch_led"}, "2": {"code": "work_mode"}}
    withhold_specs(gw, "bf02plugA")
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    assert api.device_list["bf01lampa"]["dps_data"] == {
        "1": full["1"],
        "2": {"code": "work_mode"},
        "3": full["3"],
    }
    assert api.device_list["bf02plugA"]["dps_data"] == dps("switch_bf02plugA")
    assert marked(api) == set()  # both have datapoints

    # A complete answer replaces them, as before.
    del gw["specs_unavailable"]
    gw["children"][0]["dps_data"] = dps("switch_led")
    gw["children"][1]["dps_data"] = dps("switch_1")
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert api.device_list["bf01lampa"]["dps_data"] == dps("switch_led")


async def test_datapoints_of_another_product_are_not_carried_over(two_gateways):
    gw = two_gateways.gateways[GW_A]
    api = make_api(two_gateways)
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    gw["children"][0]["product_id"] = "prodsomethingelse"
    withhold_specs(gw)
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    assert api.device_list["bf01lampa"]["dps_data"] == {}
    assert marked(api) == {"bf01lampa"}


async def test_a_rotated_key_arrives_while_the_full_onboard_fails(two_gateways, caplog):
    caplog.set_level(logging.DEBUG, logger=relay_api.__name__)
    gw = two_gateways.gateways[GW_A]
    withhold_specs(gw)
    api = make_api(two_gateways, [GATEWAY_A])
    await api.async_get_devices_list()

    gw["local_key"] = "KeyRotated0000000"
    two_gateways.failing["/v1/onboard"] = (502, "upstream_error")
    caplog.clear()
    for _ in range(2):
        api._now.advance(301)
        assert await api.async_get_devices_list() == "upstream_error"
        assert api.device_list["bf01lampa"]["local_key"] == "KeyRotated0000000"

    assert [c.path for c in two_gateways.calls[1:]] == ["/v1/refresh", "/v1/onboard"] * 2
    assert marked(api) == {"bf01lampa", "bf02plugA"}
    # A failure that lasts is said once, not undone and repeated every round.
    said = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert len(said) == 1 and "failed (upstream_error)" in said[0]

    del two_gateways.failing["/v1/onboard"]
    api._now.advance(301)
    assert await api.async_get_devices_list() == "ok"
    assert api.errors == {} and "works again" in caplog.text
    assert_no_secrets(caplog.text)


async def test_fresh_datapoint_values_beat_the_ones_held(two_gateways):
    gw = two_gateways.gateways[GW_A]
    api = make_api(two_gateways)
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    # The lamp's product is answered in full and has changed; only the plug is
    # withheld, so the whole gateway is flagged.
    gw["children"][0]["dps_data"] = {"1": {"id": 1, "code": "switch_new", "values": "{}"}}
    withhold_specs(gw, "bf02plugA")
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    assert api.device_list["bf01lampa"]["dps_data"] == {
        # accessMode: the new answer has none, so the known one stays
        "1": {"id": 1, "code": "switch_new", "values": "{}", "accessMode": "rw"}
    }
    assert api.device_list["bf02plugA"]["dps_data"] == dps("switch_bf02plugA")


async def test_the_shadows_value_does_not_replace_a_known_integer(two_gateways):
    """Without the specs an integer is typed "value", which loses its range."""
    values = json.dumps({"type": "value", "min": 0, "max": 1000, "scale": 1, "step": 5})
    spec = {"id": 3, "code": "bright_value", "values": values}
    gw = two_gateways.gateways[GW_A]
    gw["children"][0]["dps_data"] = {"3": dict(spec, type="Integer")}
    api = make_api(two_gateways)
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    withhold_specs(gw)
    gw["children"][0]["dps_data"] = {"3": dict(spec, type="value")}
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    held = api.device_list["bf01lampa"]["dps_data"]
    assert held["3"]["type"] == "Integer"
    wanted = CLOUD_VALUE(1, "brightness", "max")
    assert get_dp_values("3", held, wanted) == {
        "type": "value",
        "min": 0,
        "max": 1000,
        "scale": 0.1,
        "step": 5,
    }

    # The other way round the specs' word still wins.
    gw["children"][0]["dps_data"] = {"3": dict(spec, type="Enum")}
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    assert api.device_list["bf01lampa"]["dps_data"]["3"]["type"] == "Enum"


async def test_the_shadows_value_is_not_added_to_an_untyped_datapoint(two_gateways):
    """Some datapoints only name their type inside "values"; a "type" of
    "value" on top of that would lose the range too."""
    values = json.dumps({"type": "value", "min": 0, "max": 1000, "scale": 1, "step": 5})
    spec = {"id": 3, "code": "bright_value", "values": values}
    gw = two_gateways.gateways[GW_A]
    gw["children"][0]["dps_data"] = {"3": dict(spec)}
    api = make_api(two_gateways)
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)
    wanted = CLOUD_VALUE(1, "brightness", "max")
    before = get_dp_values("3", api.device_list["bf01lampa"]["dps_data"], wanted)
    assert before["scale"] == 0.1 and before["max"] == 1000

    withhold_specs(gw)
    gw["children"][0]["dps_data"] = {"3": dict(spec, type="value")}
    await api.async_onboard_gateway(GW_A, ACCOUNT_A, TAG_A)

    held = api.device_list["bf01lampa"]["dps_data"]
    assert "type" not in held["3"]
    assert get_dp_values("3", held, wanted) == before


async def test_a_request_in_flight_is_not_queued_behind(two_gateways):
    """While the service hangs, each settings opening used to add one more."""
    two_gateways.delay = 0.5
    api = make_api(two_gateways, [GATEWAY_A])
    first = asyncio.create_task(api.async_get_devices_list())
    await asyncio.sleep(0.05)

    async with asyncio.timeout(0.2):
        await api.async_get_devices_list(force_update=True)

    assert api.pending == [GW_A]
    await first
    assert api.pending == [] and len(two_gateways.calls) == 1
