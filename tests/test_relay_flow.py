"""Relay (key broker) mode: setup flow, options flow, key refresh, entry setup, diagnostics.

The broker and its client are the fakes in fake_relay_api (installed through the
integration's single seam); the LAN is stubbed at pytuya.connect. No network.
"""

import asyncio
import binascii
import functools
import json
import string
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState

from . import DEVICE_CONFIG, DEVICE_NAME, init
from . import fake_relay_api as fake
from custom_components import localtuya
from custom_components.localtuya import config_flow, coordinator, diagnostics, relay_support
from custom_components.localtuya.const import (
    DATA_DISCOVERY,
    DEFAULT_RELAY_URL,
    DOMAIN,
    PRODUCT_NAME,
)
from custom_components.localtuya.coordinator import HassLocalTuyaData
from custom_components.localtuya.core import pytuya
from custom_components.localtuya.core.pytuya.cipher import AESCipher
from custom_components.localtuya.core.relay_api import RelayCloudApi
from custom_components.localtuya.switch import LocalTuyaSwitch, DOMAIN as SWITCH

HOST1 = "192.168.1.50"
HOST2 = "192.168.1.51"
URL = "https://broker.example.test"
C1, C2, C3 = "bf01bulb000000001", "bf02sw0000000002", "bf03sens00000003"
LOCALTUYA_DIR = Path(config_flow.__file__).parent
# The `lan` fixture replaces this; tests of what it skips put it back.
_SETUP_DEVICES = config_flow.setup_localtuya_devices
# The shared test harness replaces these once a test calls init(); a test that
# talks over a real socket needs them back.
_REAL_CREATE_TASK = asyncio.create_task
_REAL_GET_RUNNING_LOOP = asyncio.get_running_loop


# ----------------------------------------------------------------- fixtures
@pytest.fixture
def broker(monkeypatch):
    b = fake.FakeBroker()
    b.add_gateway(
        fake.GW1,
        fake.ACCOUNT,
        fake.TAG1,
        fake.KEY1,
        "Living room hub",
        [fake.child(C1, "a4c101"), fake.child(C2, "a4c102", "Switch", "kg")],
    )
    b.add_gateway(
        fake.GW2,
        fake.ACCOUNT,
        fake.TAG2,
        fake.KEY2,
        "Bedroom hub",
        [fake.child(C3, "a4c103", "Sensor", "pir")],
    )
    b.apis = fake.install(monkeypatch, b)
    return b


@pytest.fixture
def lan(monkeypatch):
    """A network on which something answers at every IP, and what it does is settable."""
    state = SimpleNamespace(reachable=True, handshake=True, connects=[], setup_fails=False)
    iface = Mock()
    iface.close = AsyncMock()
    iface.is_connected = True
    iface.version = 3.4
    iface.exchange = AsyncMock(return_value={"dps": {}})
    iface.data_unvalid_seen = False
    state.iface = iface

    async def connect(host, dev_id, key, version, debug, *args, **kwargs):
        state.connects.append((host, dev_id, key, version))
        if not state.reachable:
            raise OSError(113, "unreachable")
        return iface

    async def verify(_iface, _version):
        return state.handshake

    async def setup_devices(hass, runtime, discovered, cloud_devs, log_fails=False):
        """Stand-in for validating each child on the LAN; keeps what discovery gave it."""
        if state.setup_fails:
            return {}, {d: {"name": cloud_devs[d]["name"], "reason": "no answer"} for d in discovered}
        devices = {
            dev_id: {
                "friendly_name": cloud_devs[dev_id]["name"],
                "device_id": dev_id,
                "host": d["ip"],
                "local_key": cloud_devs[dev_id]["local_key"],
                "node_id": d["node_id"],
                "gateway_id": d["gateway_id"],
                "protocol_version": d["version"],
                "entities": [{}],
            }
            for dev_id, d in discovered.items()
        }
        return devices, {}

    monkeypatch.setattr(config_flow.pytuya, "connect", connect)
    monkeypatch.setattr(config_flow, "verify_gateway_protocol", verify)
    monkeypatch.setattr(config_flow, "setup_localtuya_devices", setup_devices)
    monkeypatch.setattr(config_flow, "GATEWAY_CONNECT_RETRY_DELAY", 0)
    monkeypatch.setattr(config_flow, "PROGRESS_MIN_SECONDS", 0)
    return state


@pytest.fixture
def clock(monkeypatch):
    """The time the key refresher reads; move `now` forward by hand."""
    state = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        relay_support, "time", SimpleNamespace(monotonic=lambda: state.now)
    )
    return state


def fake_hass(discovered=None):
    hass = SimpleNamespace(data={DOMAIN: {}}, config_entries=Mock())
    # The test harness stubs asyncio.create_task out, so give hass a real one.
    hass.async_create_task = lambda coro, *a, **k: asyncio.ensure_future(coro)
    hass.async_create_background_task = hass.async_create_task
    hass.is_stopping = False
    hass.bus = SimpleNamespace(async_listeners=dict)
    if discovered is not None:
        hass.data[DOMAIN][DATA_DISCOVERY] = SimpleNamespace(devices=discovered)
    return hass


def stub_results(handler):
    """Stand-ins for the flow results. Like Home Assistant's flow manager they refuse
    a step id the handler has no method for (that is an UnknownStep in production)."""

    def result(kind, step_key="step_id"):
        def make(**kw):
            assert hasattr(handler, f"async_step_{kw[step_key]}"), kw[step_key]
            return {"type": kind, **kw}

        return make

    handler.async_show_form = result("form")
    handler.async_show_progress = result("progress")
    handler.async_show_progress_done = result("progress_done", "next_step_id")
    handler.async_show_menu = result("menu")
    handler.async_create_entry = lambda **kw: {"type": "create_entry", **kw}
    handler.async_abort = lambda **kw: {"type": "abort", **kw}


def setup_flow(hass, *, advanced=False, entries=()):
    flow = config_flow.LocaltuyaConfigFlow()
    flow.hass = hass
    flow.context = {"show_advanced_options": advanced}
    stub_results(flow)
    flow.async_set_unique_id = AsyncMock()
    flow._abort_if_unique_id_configured = Mock()
    flow._async_current_entries = lambda *a, **k: list(entries)
    return flow


def record(gw=fake.GW1, tag=fake.TAG1, host=HOST1, account=fake.ACCOUNT):
    return {"gateway_id": gw, "account": account, "tag": tag, "host": host}


async def submit_gateway(flow, user_input, step="gateway", result="gateway_result"):
    """Submit the gateway form, let the background onboarding finish, return the outcome step."""
    res = await getattr(flow, f"async_step_{step}")(user_input)
    if res["type"] != "progress":
        return res
    assert res["progress_action"] == "onboard_gateway"
    await flow._gateway_task
    done = await getattr(flow, f"async_step_{step}")()
    assert done == {"type": "progress_done", "next_step_id": result}
    return await getattr(flow, f"async_step_{result}")()


def field_names(form):
    return {str(key) for key in form["data_schema"].schema}


# ----------------------------------------------------------------- setup flow
async def test_user_step_goes_straight_to_the_gateway_form_by_default(broker):
    flow = setup_flow(fake_hass())
    res = await flow.async_step_user()
    assert res["type"] == "form" and res["step_id"] == "gateway"
    assert field_names(res) == {"gateway_id", "account", "tag", "host", "advanced"}
    assert flow._relay_url == DEFAULT_RELAY_URL == "https://home-keys.woowtech.io"
    assert broker.calls == []


async def test_advanced_user_step_offers_the_broker_url_and_the_legacy_path(broker, lan):
    flow = setup_flow(fake_hass(), advanced=True)
    res = await flow.async_step_user()
    assert res["step_id"] == "gateway"
    advanced = next(v for k, v in res["data_schema"].schema.items() if str(k) == "advanced")
    assert advanced.options["collapsed"] is True
    url_field = next(k for k in advanced.schema.schema if str(k) == "relay_url")
    assert url_field.default() == DEFAULT_RELAY_URL

    bad = await flow.async_step_gateway({**record(), "advanced": {"relay_url": "not a url"}})
    assert bad["step_id"] == "gateway" and bad["errors"] == {"base": "invalid_relay_url"}

    outcome = await submit_gateway(flow, {**record(), "advanced": {"relay_url": URL + "/"}})
    assert outcome["type"] == "menu"
    assert broker.apis[0].base_url == URL  # the override reached the client, without the slash

    legacy = setup_flow(fake_hass(), advanced=True)
    # The legacy choice must work before any gateway inputs have been entered.
    form = await legacy.async_step_user()
    legacy_input = form["data_schema"]({"advanced": {"legacy_cloud": True}})
    res = await legacy.async_step_gateway(legacy_input)
    assert res["step_id"] == "legacy_cloud"
    assert {"client_id", "client_secret", "region", "no_cloud"} <= field_names(res)


async def test_default_form_ignores_deprecated_always_true_advanced_flag(broker, monkeypatch):
    monkeypatch.setattr(config_flow.ConfigFlow, "show_advanced_options", property(lambda self: True))
    res = await setup_flow(fake_hass()).async_step_user()
    assert res["step_id"] == "gateway"


@pytest.mark.parametrize("single", [False, True])
async def test_diagnostics_redact_tag_inside_names_and_discovery(broker, single):
    data = relay_entry_data()
    data["devices"][C1]["friendly_name"] = f"Child #{fake.TAG1}"
    broker.gateways[fake.GW1]["name"] = f"Living room #{fake.TAG1}"
    api = fake.FakeRelayCloudApi(broker, URL, relay_support.gateway_records(data["gateways"]))
    await api.async_get_devices_list()
    hass = diag_hass(api)
    hass.data[DOMAIN][DATA_DISCOVERY] = SimpleNamespace(devices={fake.GW1: {"name": f"Hub #{fake.TAG1}"}})
    entry = SimpleNamespace(entry_id="e1", data=data)
    if single:
        device = SimpleNamespace(identifiers={(DOMAIN, f"{HOST1}_{C1}")})
        out = await diagnostics.async_get_device_diagnostics(hass, entry, device)
    else:
        out = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    assert fake.TAG1 not in json.dumps(out)
    assert fake.TAG1 in data["devices"][C1]["friendly_name"]
    assert fake.TAG1 in api.device_list[fake.GW1]["name"]


@pytest.mark.parametrize(
    "overrides,error",
    [
        ({"gateway_id": "short"}, "invalid_input"),
        ({"tag": "tooshort"}, "invalid_input"),
        ({"tag": "aaaaaaaaaaaa"}, "invalid_input"),  # fewer than 8 distinct characters
        ({"account": "ab"}, "invalid_input"),
        ({"host": "gateway.local"}, "invalid_host"),
        ({"host": "192.168.1"}, "invalid_host"),
    ],
)
async def test_malformed_input_is_refused_before_anything_is_contacted(broker, lan, overrides, error):
    flow = setup_flow(fake_hass())
    res = await flow.async_step_gateway({**record(), **overrides})
    assert res["type"] == "form" and res["errors"] == {"base": error}
    assert flow._gateway_task is None
    assert broker.calls == [] and lan.connects == []


async def test_a_pasted_hash_in_front_of_the_tag_is_accepted(broker, lan):
    flow = setup_flow(fake_hass())
    outcome = await submit_gateway(flow, record(tag="#" + fake.TAG1))
    assert outcome["type"] == "menu"
    assert broker.calls == [("onboard", fake.GW1, fake.ACCOUNT, fake.TAG1)]


async def test_two_gateways_then_finish_creates_one_relay_entry(broker, lan):
    flow = setup_flow(fake_hass(), advanced=False)
    await flow.async_step_user()

    first = await submit_gateway(flow, record())
    assert first["type"] == "menu" and first["step_id"] == "gateway_added"
    assert first["menu_options"] == ["gateway", "finish"]
    assert first["description_placeholders"]["added"] == "2"
    assert "Living room hub" in first["description_placeholders"]["gateway"]

    # "Add another" is the same step again, with an empty form.
    again = await flow.async_step_gateway()
    assert again["type"] == "form" and again["step_id"] == "gateway"
    second = await submit_gateway(flow, record(fake.GW2, fake.TAG2, HOST2))
    assert second["type"] == "menu" and second["description_placeholders"]["added"] == "1"

    entry = await flow.async_step_finish()
    assert entry["type"] == "create_entry" and entry["title"] == PRODUCT_NAME == "woowtech home"
    data = entry["data"]
    assert data["cloud_mode"] == "relay" and data["relay_url"] == DEFAULT_RELAY_URL
    assert data["no_cloud"] is False
    assert not {"client_id", "client_secret", "user_id", "region"} & set(data)
    assert data["gateways"] == [record(), record(fake.GW2, fake.TAG2, HOST2)]
    assert set(data["devices"]) == {C1, C2, C3}
    # Each child follows its own gateway's key, address and id.
    assert data["devices"][C1]["local_key"] == fake.KEY1 and data["devices"][C1]["host"] == HOST1
    assert data["devices"][C3]["local_key"] == fake.KEY2 and data["devices"][C3]["host"] == HOST2
    assert data["devices"][C3]["gateway_id"] == fake.GW2


async def test_the_lan_ip_is_never_sent_to_the_broker(broker, lan):
    flow = setup_flow(fake_hass())
    await submit_gateway(flow, record())
    assert broker.calls == [("onboard", fake.GW1, fake.ACCOUNT, fake.TAG1)]
    assert HOST1 not in json.dumps(broker.calls)
    assert all(HOST1 not in str(vars(api)) for api in broker.apis)


async def test_adding_the_same_gateway_twice_replaces_it(broker, lan):
    flow = setup_flow(fake_hass())
    await submit_gateway(flow, record())
    await submit_gateway(flow, record(host=HOST2))
    gateways = (await flow.async_step_finish())["data"]["gateways"]
    assert [g["host"] for g in gateways] == [HOST2]


async def test_a_second_setup_is_refused_while_a_relay_entry_exists(broker):
    flow = setup_flow(fake_hass(), entries=[SimpleNamespace(data={"cloud_mode": "relay"})])
    res = await flow.async_step_gateway()
    assert res == {"type": "abort", "reason": "relay_already_configured"}
    # A legacy entry does not count: it has no broker settings.
    flow = setup_flow(fake_hass(), entries=[SimpleNamespace(data={"client_id": "x"})])
    assert (await flow.async_step_gateway())["type"] == "form"


# ----------------------------------------------------------------- the LAN check
async def test_unreachable_ip_is_reported_and_nothing_is_stored(broker, lan):
    lan.reachable = False
    flow = setup_flow(fake_hass())
    res = await submit_gateway(flow, record())
    assert res["type"] == "form" and res["step_id"] == "gateway"
    assert res["errors"] == {"base": "gateway_unreachable"}
    assert lan.connects  # it did try
    assert flow._relay_data["gateways"] == []

    # Fixing the IP is enough: the form is shown again and the retry succeeds.
    lan.reachable = True
    assert (await submit_gateway(flow, record(host=HOST2)))["type"] == "menu"


async def test_a_device_that_cannot_prove_the_key_is_not_the_gateway(broker, lan):
    lan.handshake = False
    flow = setup_flow(fake_hass())
    res = await submit_gateway(flow, record())
    assert res["errors"] == {"base": "wrong_device_at_ip"}
    assert flow._relay_data["gateways"] == []


async def test_a_udp_announcement_under_another_id_rules_the_ip_out_without_connecting(broker, lan):
    other = {HOST1: {"ip": HOST1, "gwId": "bfotherdevice0000001", "version": "3.3"}}
    flow = setup_flow(fake_hass(discovered={"bfotherdevice0000001": other[HOST1]}))
    res = await submit_gateway(flow, record())
    assert res["errors"] == {"base": "wrong_device_at_ip"}
    assert lan.connects == []


async def test_the_announced_protocol_version_is_the_only_one_tried(broker, lan):
    announced = {fake.GW1: {"ip": HOST1, "gwId": fake.GW1, "version": "3.3", "productKey": "pk"}}
    flow = setup_flow(fake_hass(discovered=announced))
    assert (await submit_gateway(flow, record()))["type"] == "menu"
    assert {version for *_, version in lan.connects} == {3.3}


@pytest.mark.parametrize("reply", [None, {}, {"Error": "Invalid payload", "Err": "904"}])
async def test_3_3_heartbeat_alone_does_not_prove_the_gateway_key(broker, lan, reply):
    lan.iface.exchange.return_value = reply
    announced = {fake.GW1: {"ip": HOST1, "gwId": fake.GW1, "version": "3.3"}}
    flow = setup_flow(fake_hass(discovered=announced))
    result = await submit_gateway(flow, record())
    assert result["errors"] == {"base": "wrong_device_at_ip"}
    assert flow._relay_data["gateways"] == []


def _gateway_frame(seqno, cmd, payload):
    body = struct.pack(">I", 0) + payload  # return code, then the payload
    head = struct.pack(">4I", 0x000055AA, seqno, cmd, len(body) + 8)
    crc = binascii.crc32(head + body) & 0xFFFFFFFF
    return head + body + struct.pack(">2I", crc, 0x0000AA55)


@pytest.mark.parametrize(
    "gateway_key,error",
    [(fake.KEY1, "gateway_no_status"), ("anothergatewaykey"[:16], "wrong_device_at_ip")],
)
async def test_a_3_3_gateway_that_answers_data_unvalid_has_its_own_error(
    monkeypatch, gateway_key, error
):
    """A real 3.3 exchange on loopback: heartbeats are acknowledged and every
    status request is answered "json obj data unvalid". It is refused either way;
    only a reply our key can read gets the message that does not blame the IP."""
    monkeypatch.setattr(asyncio, "create_task", _REAL_CREATE_TASK)
    monkeypatch.setattr(asyncio, "get_running_loop", _REAL_GET_RUNNING_LOOP)
    reply = AESCipher(gateway_key.encode()).encrypt(
        b"json obj data unvalid", use_base64=False  # codespell:ignore
    )

    async def gateway(reader, writer):
        try:
            while True:
                head = await reader.readexactly(16)
                _, seqno, cmd, length = struct.unpack(">4I", head)
                await reader.readexactly(length)
                heartbeat = cmd == pytuya.CMDType.HEART_BEAT
                writer.write(_gateway_frame(seqno, cmd, b"" if heartbeat else reply))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(gateway, "127.0.0.1", 0)
    connect_here = functools.partial(
        pytuya.connect, port=server.sockets[0].getsockname()[1]
    )
    monkeypatch.setattr(config_flow.pytuya, "connect", connect_here)
    announced = {fake.GW1: {"ip": "127.0.0.1", "gwId": fake.GW1, "version": "3.3"}}
    try:
        with pytest.raises(config_flow.GatewayProbeError) as refused:
            await config_flow.probe_gateway(
                {}, "127.0.0.1", fake.GW1, fake.KEY1, announced
            )
    finally:
        server.close()
        await server.wait_closed()

    assert refused.value.code == error


async def test_a_live_connection_with_the_same_key_is_trusted_not_duplicated(broker, lan):
    """A hub allows few LAN clients: a second one could knock Home Assistant off."""
    live = SimpleNamespace(local_key=fake.KEY1, connected=True, _interface=SimpleNamespace(version=3.5))
    version = await config_flow.probe_gateway({HOST1: live}, HOST1, fake.GW1, fake.KEY1, {})
    assert version == "3.5" and lan.connects == []
    # A live connection that holds the OLD key proves nothing about the new one.
    stale = SimpleNamespace(local_key="oldkey0000000000", connected=False, _interface=None)
    assert await config_flow.probe_gateway({HOST1: stale}, HOST1, fake.GW1, fake.KEY1, {}) == "3.5"
    assert lan.connects


# ----------------------------------------------------------------- error mapping
@pytest.mark.parametrize(
    "code,form_error",
    [
        ("bad_request", "invalid_input"),
        ("verification_failed", "verification_failed"),
        ("locked", "locked"),
        ("verification_unavailable", "verification_unavailable"),
        ("upstream_error", "upstream_error"),
        ("network", "network_error"),
        ("a_code_from_the_future", "unknown"),
    ],
)
async def test_broker_errors_map_to_form_errors(broker, lan, code, form_error):
    broker.fail_with = code
    flow = setup_flow(fake_hass())
    res = await submit_gateway(flow, record())
    assert res["type"] == "form" and res["step_id"] == "gateway"
    assert res["errors"] == {"base": form_error}
    assert lan.connects == []  # nothing on the LAN is touched until the broker agrees
    assert flow._relay_data["gateways"] == []


async def test_the_form_never_says_which_input_was_wrong(broker, lan):
    wrong_account = record(account="someone.else@example.com")
    wrong_tag = record(tag="Aa1Bb2Cc3Dd4")
    wrong_id = record(gw="bf00doesnotexist0001")
    results = []
    for rec in (wrong_account, wrong_tag, wrong_id):
        flow = setup_flow(fake_hass())
        res = await submit_gateway(flow, rec)
        assert res["errors"] == {"base": "verification_failed"}
        answer = json.dumps([res["errors"], res["description_placeholders"]])
        # The answer repeats nothing that was typed (the form's own prefill aside) ...
        assert rec["tag"] not in answer and rec["account"] not in answer
        results.append(answer)
    # ... and is the same whichever input was wrong.
    assert len(set(results)) == 1


async def test_a_gateway_without_sub_devices_is_not_stored(broker, lan):
    broker.add_gateway("bf00emptygateway0001", fake.ACCOUNT, "Qq1Ww2Ee3Rr4", "emptykey00000001", "Empty", [])
    flow = setup_flow(fake_hass())
    res = await submit_gateway(flow, record("bf00emptygateway0001", "Qq1Ww2Ee3Rr4"))
    assert res["errors"] == {"base": "no_sub_devices"}
    assert flow._relay_data["gateways"] == []


async def test_when_no_sub_device_validates_the_gateway_is_not_stored(broker, lan):
    lan.setup_fails = True
    flow = setup_flow(fake_hass())
    res = await submit_gateway(flow, record())
    assert res["errors"] == {"base": "no_devices_added"}
    assert "no answer" in res["description_placeholders"]["details"]
    assert flow._relay_data["gateways"] == []


async def test_a_gateway_held_by_a_cloud_key_entry_says_how_to_switch(
    monkeypatch, broker, lan
):
    """Retrying cannot help here, so the advice must not be to press buttons."""
    monkeypatch.setattr(config_flow, "setup_localtuya_devices", _SETUP_DEVICES)
    hass = fake_hass()
    legacy = SimpleNamespace(data={"devices": {C1: {}, C2: {}}})
    hass.config_entries.async_entries.return_value = [legacy]
    flow = setup_flow(hass)

    res = await submit_gateway(flow, record())

    assert res["errors"] == {"base": "children_in_other_entry"}
    assert res["description_placeholders"]["skipped"] == "2"
    assert flow._relay_data["gateways"] == []


async def test_a_replacement_gateway_says_its_sub_devices_are_under_the_old_one(
    monkeypatch, broker, lan
):
    monkeypatch.setattr(config_flow, "setup_localtuya_devices", _SETUP_DEVICES)
    new_gateway, tag = "bf00gateway000000003", "Pp4Oo5Ii6Uu7"
    broker.add_gateway(
        new_gateway,
        fake.ACCOUNT,
        tag,
        "replacementkey01",
        "New hub",
        [fake.child(C1, "a4c101")],
    )
    handler, hass = make_options(monkeypatch, relay_entry_data(), broker)
    hass.config_entries.async_entries.return_value = [handler.config_entry]

    res = await submit_gateway(
        handler,
        record(new_gateway, tag, HOST2),
        step="add_relay_gateway",
        result="relay_gateway_result",
    )

    assert res["errors"] == {"base": "children_under_other_gateway"}
    hass.config_entries.async_update_entry.assert_not_called()
    for name in ("strings.json", "translations/en.json", "translations/zh-Hant.json"):
        assert res["errors"]["base"] in _json(LOCALTUYA_DIR / name)["options"]["error"]


async def test_an_unexpected_crash_in_the_background_task_becomes_a_form_error(broker, lan, monkeypatch):
    monkeypatch.setattr(config_flow, "probe_gateway", AsyncMock(side_effect=RuntimeError("boom")))
    flow = setup_flow(fake_hass())
    res = await submit_gateway(flow, record())
    assert res["errors"] == {"base": "unknown"}


# ----------------------------------------------------------------- options flow
def relay_entry_data(devices=None):
    return {
        "cloud_mode": "relay",
        "relay_url": URL,
        "no_cloud": False,
        "gateways": [record()],
        "devices": devices
        if devices is not None
        else {
            C1: {"device_id": C1, "host": HOST1, "local_key": fake.KEY1, "gateway_id": fake.GW1, "node_id": "a4c101"},
        },
    }


def make_options(monkeypatch, data, broker=None, live=None, api=None):
    hass = fake_hass()
    entry = SimpleNamespace(entry_id="e1", data=data, title=PRODUCT_NAME)
    gateways = relay_support.gateway_records(data.get("gateways", []))
    api = api or fake.FakeRelayCloudApi(broker or fake.FakeBroker(), URL, gateways)
    refresher = relay_support.RelayKeyRefresher(api)
    hass.data[DOMAIN]["e1"] = HassLocalTuyaData(api, live if live is not None else {}, refresher)
    handler = config_flow.LocalTuyaOptionsFlowHandler(entry)
    handler.hass = hass
    monkeypatch.setattr(type(handler), "config_entry", property(lambda self: entry))
    stub_results(handler)
    return handler, hass


async def test_relay_entry_menu_has_no_cloud_credentials_item(monkeypatch, broker):
    handler, _ = make_options(monkeypatch, relay_entry_data(), broker)
    menu = await handler.async_step_init()
    assert menu["menu_options"] == [
        "add_device",
        "add_relay_gateway",
        "edit_device",
        "gateway_key",
        "remove_relay_gateway",
    ]


async def test_mass_configure_adds_devices_with_the_real_client(monkeypatch, broker):
    """"Add new device" with mass configure on RelayCloudApi itself: only its
    HTTP request and the LAN socket are replaced."""

    async def post(self, path, gw):
        known = broker.check(path, gw["gateway_id"], gw["account"], gw["tag"])
        gateway = {"id": gw["gateway_id"], "local_key": known["key"], "online": True}
        return {"ok": True, "gateway": gateway, "children": known["children"]}

    async def connect(*args, **kwargs):
        interface = Mock(close=AsyncMock())
        interface.detect_available_dps = AsyncMock(return_value={"1": False})
        return interface

    monkeypatch.setattr(RelayCloudApi, "_post", post)
    monkeypatch.setattr(config_flow.pytuya, "connect", connect)
    api = RelayCloudApi(Mock(), URL, [record()])
    await api.async_onboard_gateway(fake.GW1, fake.ACCOUNT, fake.TAG1)
    handler, hass = make_options(monkeypatch, relay_entry_data(devices={}), api=api)
    hass.config_entries.async_entries.return_value = [handler.config_entry]
    on_lan = {"ip": HOST1, "gwId": fake.GW1, "version": "3.4"}
    hass.data[DOMAIN][DATA_DISCOVERY] = SimpleNamespace(devices={fake.GW1: on_lan})

    form = await handler.async_step_add_device()
    assert "mass_configure" in {str(key) for key in form["data_schema"].schema}

    result = await handler.async_step_add_device(
        {"selected_device": C1, "mass_configure": True}
    )

    assert result["step_id"] == "confirm_devices"
    await handler.async_step_confirm_devices({})
    saved = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved["devices"][C1]["node_id"] == "a4c101"
    assert saved["devices"][C1]["local_key"] == fake.KEY1
    assert saved["devices"][C1]["entities"]


async def test_legacy_entry_menu_is_unchanged(monkeypatch):
    legacy = {
        "region": "eu",
        "client_id": "cid",
        "client_secret": "s",
        "user_id": "u",
        "no_cloud": True,
        "devices": {C1: {}},
    }
    handler, _ = make_options(monkeypatch, legacy)
    menu = await handler.async_step_init()
    assert menu["menu_options"] == ["add_device", "add_gateway", "edit_device", "configure_cloud"]
    # ...and its add-gateway step is still the by-IP one.
    form = await handler.async_step_add_gateway()
    assert field_names(form) == {"host", "gwId"}
    refused = await handler.async_step_add_gateway({"host": HOST1, "gwId": ""})
    assert refused["errors"] == {"base": "cloud_required"}


async def test_a_failing_broker_does_not_raise_out_of_the_list_refresh(broker):
    api = fake.FakeRelayCloudApi(broker, URL, relay_support.gateway_records([record()]))
    await relay_support.refresh_device_list(api)
    assert fake.GW1 in api.device_list
    broker.fail_with = "network"
    await relay_support.refresh_device_list(api)  # a failing broker must not raise here


async def test_relay_entry_routes_the_by_ip_step_to_the_relay_one(monkeypatch, broker):
    handler, _ = make_options(monkeypatch, relay_entry_data(), broker)
    form = await handler.async_step_add_gateway()
    assert form["step_id"] == "add_relay_gateway" and field_names(form) == {"gateway_id", "account", "tag", "host"}


async def test_options_adds_a_second_gateway_only_after_confirmation(monkeypatch, broker, lan):
    handler, hass = make_options(monkeypatch, relay_entry_data(), broker)
    res = await submit_gateway(
        handler, record(fake.GW2, fake.TAG2, HOST2), step="add_relay_gateway", result="relay_gateway_result"
    )
    assert res["type"] == "form" and res["step_id"] == "relay_gateway_confirm"
    assert res["description_placeholders"]["added"] == "1"
    hass.config_entries.async_update_entry.assert_not_called()

    done = await handler.async_step_relay_gateway_confirm({})
    assert done["type"] == "create_entry"
    saved = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert [g["gateway_id"] for g in saved["gateways"]] == [fake.GW1, fake.GW2]
    assert set(saved["devices"]) == {C1, C3} and saved["devices"][C3]["local_key"] == fake.KEY2
    assert saved["cloud_mode"] == "relay" and saved["relay_url"] == URL


async def test_options_reentering_a_repaired_gateway_updates_its_configured_children(monkeypatch, broker, lan):
    broker.rotate_key(fake.GW1, "newgatewaykey001")
    lan.setup_fails = False
    handler, hass = make_options(monkeypatch, relay_entry_data(), broker)

    async def only_new(*args, **kwargs):
        return {}, {}  # every child is already configured, so none is new

    monkeypatch.setattr(config_flow, "setup_localtuya_devices", only_new)
    new_tag = "Mm1Nn2Bb3Vv4"
    broker.gateways[fake.GW1]["tag"] = new_tag  # the installer renamed the gateway
    res = await submit_gateway(
        handler, record(tag=new_tag, host=HOST2), step="add_relay_gateway", result="relay_gateway_result"
    )
    assert res["step_id"] == "relay_gateway_confirm"  # nothing new is fine for a known gateway
    await handler.async_step_relay_gateway_confirm({})
    saved = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved["gateways"] == [record(tag=new_tag, host=HOST2)]
    assert saved["devices"][C1]["local_key"] == "newgatewaykey001" and saved["devices"][C1]["host"] == HOST2


async def test_options_failure_returns_to_the_form_and_stores_nothing(monkeypatch, broker, lan):
    handler, hass = make_options(monkeypatch, relay_entry_data(), broker)
    broker.fail_with = "locked"
    res = await submit_gateway(
        handler, record(fake.GW2, fake.TAG2, HOST2), step="add_relay_gateway", result="relay_gateway_result"
    )
    assert res["step_id"] == "add_relay_gateway" and res["errors"] == {"base": "locked"}
    hass.config_entries.async_update_entry.assert_not_called()


# ----------------------------------------------------------------- key refresh (coordinator)
SUB1 = {
    **DEVICE_CONFIG,
    "device_id": C1,
    "protocol_version": "3.4",
    "node_id": "a4c101",
    "gateway_id": fake.GW1,
    "local_key": fake.KEY1,
    "friendly_name": "Bulb",
    "entities": [],
}
SUB2 = {**SUB1, "device_id": C2, "node_id": "a4c102", "friendly_name": "Switch"}
SUB3 = {**SUB1, "device_id": C3, "node_id": "a4c103", "gateway_id": fake.GW2, "local_key": fake.KEY2}
SWITCH_CONFIG = {
    DEVICE_NAME: {**DEVICE_CONFIG, "entities": [{"id": "1", "friendly_name": None, "platform": "switch", "icon": ""}]}
}


async def relay_devices(broker, *, relay=True, extra_data=None):
    """Three configured children on two gateways, wired like a loaded relay entry."""
    dump = await init(SWITCH_CONFIG, SWITCH, LocalTuyaSwitch)
    hass, entry = dump.hass, dump._entry
    data = {
        "cloud_mode": "relay" if relay else "tuya",
        "relay_url": URL,
        "no_cloud": False,
        "gateways": [record(), record(fake.GW2, fake.TAG2, HOST2)],
        "devices": {C1: dict(SUB1), C2: dict(SUB2), C3: dict(SUB3)},
        **(extra_data or {}),
    }
    object.__setattr__(entry, "data", data)
    hass.config_entries = Mock()
    hass.config_entries.async_update_entry.side_effect = lambda e, data: object.__setattr__(e, "data", data)
    api = fake.FakeRelayCloudApi(broker, URL, relay_support.gateway_records(data["gateways"]))
    hass.data[DOMAIN][entry.entry_id] = HassLocalTuyaData(api, {}, relay_support.RelayKeyRefresher(api))
    devices = {dev_id: coordinator.TuyaDevice(hass, entry, cfg) for dev_id, cfg in ((C1, SUB1), (C2, SUB2), (C3, SUB3))}
    return hass, entry, api, devices


async def test_a_repaired_gateway_key_reaches_all_its_children_in_one_update(broker):
    hass, entry, api, devices = await relay_devices(broker)
    broker.rotate_key(fake.GW1, "newgatewaykey001")

    await asyncio.gather(devices[C1]._update_local_key(), devices[C2]._update_local_key())

    assert api.refresh_calls == [fake.GW1]  # one broker call for two children
    hass.config_entries.async_update_entry.assert_called_once()
    saved = entry.data["devices"]
    assert saved[C1]["local_key"] == saved[C2]["local_key"] == "newgatewaykey001"
    assert saved[C3]["local_key"] == fake.KEY2  # another gateway: untouched
    assert devices[C1].local_key == devices[C2].local_key == "newgatewaykey001"
    # Account and tag are what the refresh used, and the call is the lightweight one.
    assert broker.calls == [("refresh", fake.GW1, fake.ACCOUNT, fake.TAG1)]


async def test_a_moved_child_gets_its_new_node_id(broker):
    hass, entry, api, devices = await relay_devices(broker)
    broker.rotate_key(fake.GW1, "newgatewaykey001")
    broker.gateways[fake.GW1]["children"][0]["node_id"] = "a4c999"
    await devices[C1]._update_local_key()
    assert entry.data["devices"][C1]["node_id"] == "a4c999"
    assert entry.data["devices"][C2]["node_id"] == "a4c102"


async def test_unchanged_key_writes_nothing(broker):
    hass, entry, api, devices = await relay_devices(broker)
    await devices[C1]._update_local_key()
    assert api.refresh_calls == [fake.GW1]
    hass.config_entries.async_update_entry.assert_not_called()


async def test_failed_verification_is_logged_not_raised_and_not_hammered(broker):
    hass, entry, api, devices = await relay_devices(broker)
    broker.fail_with = "verification_failed"
    await devices[C1]._update_local_key()
    await devices[C2]._update_local_key()
    await devices[C1]._update_local_key()
    assert api.refresh_calls == [fake.GW1]  # backs off: every failure counts toward the gateway's lockout
    hass.config_entries.async_update_entry.assert_not_called()


async def test_a_device_outside_every_relay_gateway_is_left_alone(broker):
    hass, entry, api, devices = await relay_devices(broker)
    stray = coordinator.TuyaDevice(hass, entry, {**SUB1, "device_id": "bfstray00000000009", "gateway_id": None})
    await stray._update_local_key()
    assert api.refresh_calls == [] and broker.calls == []


async def test_legacy_entries_still_refresh_through_the_cloud_api(broker):
    hass, entry, api, devices = await relay_devices(
        broker, relay=False, extra_data={"cloud_mode": None, "no_cloud": False}
    )
    cloud = Mock()
    cloud.async_get_devices_list = AsyncMock()
    cloud.device_list = {C1: {"local_key": "cloudnewkey00001", "node_id": "a4c101"}}
    hass.data[DOMAIN][entry.entry_id] = HassLocalTuyaData(cloud, {})
    device = coordinator.TuyaDevice(hass, entry, SUB1)

    await device._update_local_key()

    cloud.async_get_devices_list.assert_awaited_once_with(force_update=True)
    assert entry.data["devices"][C1]["local_key"] == "cloudnewkey00001"
    assert broker.calls == []


async def test_refresh_success_is_trusted_for_a_while(broker):
    api = fake.FakeRelayCloudApi(broker, URL, relay_support.gateway_records([record()]))
    refresher = relay_support.RelayKeyRefresher(api)
    assert await refresher.refresh(fake.GW1) == fake.KEY1
    broker.rotate_key(fake.GW1, "newgatewaykey001")
    assert await refresher.refresh(fake.GW1) == fake.KEY1  # inside the window: no broker call
    assert api.refresh_calls == [fake.GW1]
    assert await relay_support.RelayKeyRefresher(api, interval=0).refresh(fake.GW1) == "newgatewaykey001"


# ----------------------------------------------- sparing the shared key service
NEW_KEY = "newgatewaykey001"


def relay_refresher(broker):
    api = fake.FakeRelayCloudApi(broker, URL, relay_support.gateway_records([record()]))
    return relay_support.RelayKeyRefresher(api)


async def retry_every_minute(refresher, clock, minutes, **kwargs):
    """What a sub-device that keeps failing does: reconnect, ask for the key."""
    for _ in range(minutes):
        await refresher.refresh(fake.GW1, fake.KEY1, **kwargs)
        clock.now += 60


async def test_a_child_that_never_answers_costs_less_and_less(broker, clock):
    refresher = relay_refresher(broker)

    await retry_every_minute(refresher, clock, 24 * 60)
    first_day = len(broker.calls)
    await retry_every_minute(refresher, clock, 24 * 60)

    assert first_day == 10  # one every five minutes would be 288
    assert len(broker.calls) - first_day <= 5  # then one every six hours


async def test_a_flapping_child_cannot_undo_the_longer_wait(broker, clock):
    refresher = relay_refresher(broker)

    await retry_every_minute(refresher, clock, 24 * 60, was_working=True)

    assert len(broker.calls) <= 24 + 10  # at most one early question an hour


async def test_a_failing_upstream_is_asked_less_and_less(broker, clock):
    broker.fail_with = "upstream_error"
    refresher = relay_refresher(broker)

    await retry_every_minute(refresher, clock, 24 * 60, was_working=True)

    assert len(broker.calls) <= 28  # hourly in the end, whatever the devices say
    broker.fail_with = None
    clock.now += relay_support.UPSTREAM_BACKOFF_MAX
    assert await refresher.refresh(fake.GW1, fake.KEY1) == fake.KEY1


async def test_a_removed_tag_is_asked_about_less_and_less(broker, clock):
    """Taking the tag off the name after setup is the advice, so this is normal."""
    broker.fail_with = "verification_failed"
    refresher = relay_refresher(broker)

    await retry_every_minute(refresher, clock, 24 * 60, was_working=True)
    first_day = len(broker.calls)
    await retry_every_minute(refresher, clock, 24 * 60, was_working=True)

    assert first_day == 7  # one every half hour would be 48
    assert len(broker.calls) - first_day == 4  # then one every six hours


async def test_a_reload_waits_out_the_refusal_then_finds_the_tag(monkeypatch, broker, clock):
    """A reload makes a new client and a new refresher; only `refused` stays."""
    refused = {}

    def reloaded():
        api = real_api(monkeypatch, broker)
        api._now, api._refused = (lambda: clock.now), refused
        return relay_support.RelayKeyRefresher(api)

    broker.gateways[fake.GW1]["tag"] = "Nn2Bb3Vv4Cc5"
    await retry_every_minute(reloaded(), clock, 10)
    refresher = reloaded()
    await retry_every_minute(refresher, clock, 10)
    assert len(broker.calls) == 1

    broker.gateways[fake.GW1]["tag"] = fake.TAG1  # put back on the name
    broker.rotate_key(fake.GW1, NEW_KEY)
    await retry_every_minute(refresher, clock, 10)
    assert len(broker.calls) == 1
    # Half an hour after the refusal, not after the reload.
    assert await refresher.refresh(fake.GW1, fake.KEY1) == NEW_KEY


async def test_an_accepted_tag_starts_the_wait_over(broker, clock):
    broker.fail_with = "verification_failed"
    refresher = relay_refresher(broker)
    await retry_every_minute(refresher, clock, 24 * 60)
    broker.fail_with = None
    clock.now += relay_support.UNCHANGED_BACKOFF_MAX
    assert await refresher.refresh(fake.GW1) == fake.KEY1

    broker.fail_with = "verification_failed"
    clock.now += relay_support.REFRESH_INTERVAL_OK
    await refresher.refresh(fake.GW1)
    calls = len(broker.calls)
    clock.now += relay_support.REFRESH_BACKOFF["verification_failed"]
    await refresher.refresh(fake.GW1)

    assert len(broker.calls) == calls + 1  # half an hour again, not six hours


async def test_a_rotated_key_reaches_a_device_that_had_been_working(broker, clock):
    """The long wait caused by one dead child must not delay a re-paired gateway."""
    hass, entry, api, devices = await relay_devices(broker)
    for _ in range(3 * 60):  # C1 never answers; the key is not the reason
        await devices[C1]._update_local_key()
        clock.now += 60
    calls = len(broker.calls)
    broker.rotate_key(fake.GW1, NEW_KEY)

    await devices[C1]._update_local_key()
    assert len(broker.calls) == calls  # still waiting: C1 says nothing new

    devices[C2]._connected_since_key_refresh = True  # it worked until just now
    await devices[C2]._update_local_key()

    assert entry.data["devices"][C1]["local_key"] == NEW_KEY
    assert entry.data["devices"][C2]["local_key"] == NEW_KEY
    assert not devices[C2]._connected_since_key_refresh  # news only once


async def test_a_rotation_right_after_an_early_question_waits_at_most_an_hour(broker, clock):
    """The news must not be lost because the early question was already used."""
    refresher = relay_refresher(broker)
    await retry_every_minute(refresher, clock, 24 * 60)  # the wait is now hours long
    await refresher.refresh(fake.GW1, fake.KEY1, was_working=True)  # the early question
    clock.now += 600
    broker.rotate_key(fake.GW1, NEW_KEY)
    assert await refresher.refresh(fake.GW1, fake.KEY1, was_working=True) == fake.KEY1

    clock.now += relay_support.EARLY_REFRESH_INTERVAL
    # The device has not connected since, so it cannot say again that it was working.
    assert await refresher.refresh(fake.GW1, fake.KEY1) == NEW_KEY


async def test_a_rotated_key_resets_the_wait(broker, clock):
    refresher = relay_refresher(broker)
    await retry_every_minute(refresher, clock, 3 * 60)
    broker.rotate_key(fake.GW1, NEW_KEY)
    clock.now += relay_support.UNCHANGED_BACKOFF_MAX

    assert await refresher.refresh(fake.GW1, fake.KEY1) == NEW_KEY

    calls = len(broker.calls)
    clock.now += relay_support.REFRESH_INTERVAL_OK  # only the usual floor is left
    await refresher.refresh(fake.GW1, NEW_KEY)
    assert len(broker.calls) == calls + 1


async def call_times(refresher, broker, clock, minutes, key, **kwargs):
    """When the broker was called while a device kept failing every minute."""
    times = []
    for _ in range(minutes):
        before = len(broker.calls)
        await refresher.refresh(fake.GW1, key, **kwargs)
        if len(broker.calls) > before:
            times.append(clock.now)
        clock.now += 60
    return times


async def test_a_flapping_child_is_early_checked_less_and_less(broker, clock):
    """Hourly at first; six hours apart while the answer stays the same."""
    refresher = relay_refresher(broker)

    times = await call_times(
        refresher, broker, clock, 5 * 24 * 60, fake.KEY1, was_working=True
    )
    late = [b - a for a, b in zip(times, times[1:]) if a > times[0] + 2 * 86400]

    assert late and set(late) == {relay_support.UNCHANGED_BACKOFF_MAX}
    assert len([t for t in times if t <= times[0] + 86400]) < 20  # was 24 a day


async def test_a_changed_key_brings_the_early_check_back_to_an_hour(broker, clock):
    refresher = relay_refresher(broker)
    await call_times(refresher, broker, clock, 3 * 24 * 60, fake.KEY1, was_working=True)
    broker.rotate_key(fake.GW1, NEW_KEY)
    clock.now += relay_support.UNCHANGED_BACKOFF_MAX
    assert await refresher.refresh(fake.GW1, fake.KEY1) == NEW_KEY

    await call_times(refresher, broker, clock, 3 * 60, NEW_KEY)  # the wait grows
    await refresher.refresh(fake.GW1, NEW_KEY, was_working=True)  # early question
    clock.now += 600
    broker.rotate_key(fake.GW1, "newergatewaykey2")
    await refresher.refresh(fake.GW1, NEW_KEY, was_working=True)
    clock.now += relay_support.EARLY_REFRESH_INTERVAL

    assert await refresher.refresh(fake.GW1, NEW_KEY) == "newergatewaykey2"


# ----------------------------------------------------------------- entry setup
def setup_hass_and_entry(data):
    hass = SimpleNamespace(
        data={DOMAIN: {}},
        config_entries=SimpleNamespace(async_forward_entry_setups=AsyncMock()),
        bus=Mock(),
    )
    entry = Mock()
    entry.version = config_flow.ENTRIES_VERSION
    entry.entry_id = "e1"
    entry.title = "t"
    entry.data = data
    return hass, entry


async def test_setup_builds_the_broker_client_from_entry_data(monkeypatch, broker):
    # The registry needs a real Home Assistant: see test_gateway_device.py.
    monkeypatch.setattr(localtuya, "async_setup_gateway_devices", Mock())
    monkeypatch.setattr(localtuya, "TuyaCloudApi", Mock(side_effect=AssertionError("legacy client built")))
    hass, entry = setup_hass_and_entry(relay_entry_data({}))
    entry.data["gateways"] = [record(), record(fake.GW2, fake.TAG2, HOST2)]

    assert await localtuya.async_setup_entry(hass, entry) is True

    (api,) = broker.apis
    assert api.base_url == URL
    assert api.user_agent.startswith("WoowtechHome-LocalTuya/")
    # Only what the broker needs: the LAN IP stays in the entry.
    assert api.gateways == [
        {"gateway_id": fake.GW1, "account": fake.ACCOUNT, "tag": fake.TAG1},
        {"gateway_id": fake.GW2, "account": fake.ACCOUNT, "tag": fake.TAG2},
    ]
    runtime = hass.data[DOMAIN]["e1"]
    assert runtime.cloud_data is api and runtime.relay.api is api
    assert broker.calls == []  # the broker is not called at startup
    entry.async_create_background_task.assert_not_called()


async def test_setup_falls_back_to_the_default_broker_address(monkeypatch, broker):
    monkeypatch.setattr(localtuya, "async_setup_gateway_devices", Mock())
    data = relay_entry_data({})
    del data["relay_url"]
    hass, entry = setup_hass_and_entry(data)
    await localtuya.async_setup_entry(hass, entry)
    assert broker.apis[0].base_url == DEFAULT_RELAY_URL


async def test_discovery_keeps_the_gateway_address_in_step_with_its_children(monkeypatch, broker):
    captured = {}
    monkeypatch.setattr(localtuya, "async_setup_branding", Mock())

    class FakeDiscovery:
        devices = {}

        def __init__(self, callback):
            captured["announce"] = callback

        async def start(self):
            pass

    monkeypatch.setattr(localtuya, "TuyaDiscovery", FakeDiscovery)
    data = relay_entry_data()
    entry = SimpleNamespace(entry_id="e1", data=data, state=ConfigEntryState.LOADED)
    hass = SimpleNamespace(data={}, services=Mock(), bus=Mock(), config_entries=Mock())
    hass.config_entries.async_entries.return_value = [entry]
    await localtuya.async_setup(hass, {})
    api = fake.FakeRelayCloudApi(broker, URL)
    hass.data[DOMAIN]["e1"] = HassLocalTuyaData(api, {})

    captured["announce"]({"ip": "192.168.1.77", "gwId": fake.GW1, "productKey": "pk"})

    saved = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved["gateways"][0]["host"] == "192.168.1.77"
    assert saved["devices"][C1]["host"] == "192.168.1.77"
    assert saved["gateways"][0]["tag"] == fake.TAG1  # nothing else about the record changed


@pytest.mark.parametrize("no_cloud", [False, True])
async def test_setup_of_a_legacy_entry_is_unchanged(monkeypatch, broker, no_cloud):
    monkeypatch.setattr(localtuya, "async_setup_gateway_devices", Mock())
    cloud = Mock()
    cloud.async_connect = Mock(return_value="connect-coroutine")
    cloud_class = Mock(return_value=cloud)
    monkeypatch.setattr(localtuya, "TuyaCloudApi", cloud_class)
    data = {
        "region": "eu",
        "client_id": "cid",
        "client_secret": "sec",
        "user_id": "uid",
        "no_cloud": no_cloud,
        "devices": {},
    }
    hass, entry = setup_hass_and_entry(data)

    assert await localtuya.async_setup_entry(hass, entry) is True

    cloud_class.assert_called_once_with("eu", "cid", "sec", "uid")
    runtime = hass.data[DOMAIN]["e1"]
    assert runtime.cloud_data is cloud and runtime.relay is None
    assert broker.apis == []
    if no_cloud:
        entry.async_create_background_task.assert_not_called()
    else:
        entry.async_create_background_task.assert_called_once_with(hass, "connect-coroutine", "localtuya-cloudAPI")


def test_create_relay_api_is_the_single_construction_point(monkeypatch):
    client = Mock()
    monkeypatch.setattr(relay_support, "RelayCloudApi", client)
    monkeypatch.setattr(relay_support, "async_get_clientsession", Mock(return_value="SESSION"))
    hass = SimpleNamespace(data={})
    relay_support.create_relay_api(hass, URL, [record()])
    client.assert_called_once_with(
        "SESSION",
        URL,
        gateways=[{"gateway_id": fake.GW1, "account": fake.ACCOUNT, "tag": fake.TAG1}],
        user_agent=relay_support.USER_AGENT,
        refused=hass.data[relay_support.DATA_REFUSED],
        quota=hass.data[relay_support.DATA_QUOTA],
    )
    version = json.loads((LOCALTUYA_DIR / "manifest.json").read_text())["version"]
    assert relay_support.USER_AGENT == f"WoowtechHome-LocalTuya/{version}"


# ----------------------------------------------------------------- diagnostics
def diag_hass(api, entry_id="e1"):
    return SimpleNamespace(data={DOMAIN: {entry_id: HassLocalTuyaData(api, {})}})


async def test_relay_entry_diagnostics_redact_account_tag_and_keys(broker):
    data = relay_entry_data()
    data["gateways"].append(record(fake.GW2, fake.TAG2, HOST2))
    data["devices"][C3] = {"device_id": C3, "host": HOST2, "local_key": fake.KEY2, "gateway_id": fake.GW2}
    api = fake.FakeRelayCloudApi(broker, URL, relay_support.gateway_records(data["gateways"]))
    entry = SimpleNamespace(entry_id="e1", data=data)
    await api.async_get_devices_list()
    broker.calls.clear()

    out = await diagnostics.async_get_config_entry_diagnostics(diag_hass(api), entry)

    assert broker.calls == []  # a download does not spend the shared quota
    dump = json.dumps(out, ensure_ascii=False)
    for secret in (fake.ACCOUNT, fake.TAG1, fake.TAG2, fake.KEY1, fake.KEY2):
        assert secret not in dump
    assert [(g["account"], g["tag"]) for g in out["gateways"]] == [("**REDACTED**", "**REDACTED**")] * 2
    assert [(g["gateway_id"], g["host"]) for g in out["gateways"]] == [(fake.GW1, HOST1), (fake.GW2, HOST2)]
    assert out["devices"][C1]["local_key"] == "gat...ey1"
    assert out["cloud_devices"][fake.GW1]["local_key"] == "gat...ey1"
    assert out["cloud_devices"][C3]["local_key"] == "gat...ey2"
    # The stored entry is not touched by the redaction.
    assert data["gateways"][0]["account"] == fake.ACCOUNT and data["devices"][C1]["local_key"] == fake.KEY1


async def test_single_device_diagnostics_censor_the_local_key(broker):
    data = relay_entry_data()
    api = fake.FakeRelayCloudApi(broker, URL, relay_support.gateway_records(data["gateways"]))
    await api.async_get_devices_list()
    entry = SimpleNamespace(entry_id="e1", data=data)
    device = SimpleNamespace(identifiers={(DOMAIN, f"{HOST1}_{C1}")})

    out = await diagnostics.async_get_device_diagnostics(diag_hass(api), entry, device)

    assert out["device_config"]["local_key"] == "gat...ey1"
    assert out["device_cloud_info"]["local_key"] == "gat...ey1"
    assert fake.KEY1 not in json.dumps(out)
    assert data["devices"][C1]["local_key"] == fake.KEY1


async def test_legacy_entry_diagnostics_still_work_and_still_redact():
    cloud_dev = {"id": C1, "local_key": fake.KEY1, "uid": "eu1234567890abcdef", "ip": "203.0.113.7", "lat": 25.0}
    cloud = SimpleNamespace(device_list={C1: cloud_dev})
    data = {
        "region": "eu",
        "client_id": "legacyclientid12345",
        "client_secret": "legacysecret0987654321",
        "user_id": "legacyuserid5555555",
        "no_cloud": True,
        "devices": {C1: {"device_id": C1, "host": HOST1, "local_key": fake.KEY1}},
    }
    entry = SimpleNamespace(entry_id="e1", data=data)

    out = await diagnostics.async_get_config_entry_diagnostics(diag_hass(cloud), entry)

    dump = json.dumps(out)
    for secret in (data["client_id"], data["client_secret"], data["user_id"], fake.KEY1, "eu1234567890abcdef"):
        assert secret not in dump
    assert out["client_id"] == "leg...345" and out["devices"][C1]["local_key"] == "gat...ey1"

    device = SimpleNamespace(identifiers={(DOMAIN, f"{HOST1}_{C1}")})
    cloud.async_get_device_functions = AsyncMock()
    single = await diagnostics.async_get_device_diagnostics(diag_hass(cloud), entry, device)
    assert fake.KEY1 not in json.dumps(single)
    assert single["device_config"]["local_key"] == "gat...ey1"


def test_obfuscate_never_shows_all_of_a_short_value():
    assert diagnostics.obfuscate("gatewaylocalkey1") == "gat...ey1"
    assert diagnostics.obfuscate("abcdef") == ""
    assert diagnostics.obfuscate("abcdefghijkl") == ""
    assert diagnostics.obfuscate("anything", 0, 0) == ""


# ----------------------------------------------------------------- helpers and strings
def test_merge_relay_gateway_leaves_its_input_alone():
    data = relay_entry_data()
    result = {"local_key": "newgatewaykey001", "devices": {C2: {"device_id": C2}}}
    merged = relay_support.merge_relay_gateway(data, record(host=HOST2), result)
    assert data == relay_entry_data()
    assert merged["gateways"] == [record(host=HOST2)] and set(merged["devices"]) == {C1, C2}
    assert merged["devices"][C1]["local_key"] == "newgatewaykey001"


def test_normalize_relay_url():
    assert relay_support.normalize_relay_url(" https://a.example/ ") == "https://a.example"
    # Plain http only to this machine, for tests.
    for loopback in ("http://127.0.0.1:8787", "http://localhost:8787", "http://[::1]:8787"):
        assert relay_support.normalize_relay_url(loopback) == loopback
    for bad in (
        "",
        "a.example",
        "ftp://a.example",
        "https://",
        "https://a.example/?k=v",
        "https://a.example:port",
        "https://[::1",
        "http://a.example",
        "http://10.0.0.5:8787",
        "http://127.0.0.1.a.example",
        "http://localhost.a.example",
        "http://127.0.0.1@a.example",
    ):
        assert relay_support.normalize_relay_url(bad) is None, bad


def _json(path):
    return json.loads(path.read_text(encoding="utf-8"))


FLOW_ERRORS = set(relay_support._FORM_ERRORS.values()) | {
    "unknown",
    "invalid_host",
    "invalid_relay_url",
    "gateway_unreachable",
    "wrong_device_at_ip",
    "gateway_no_status",
    "gateway_no_status_specs",
    "children_in_other_entry",
    "no_devices_added",
    "no_devices_added_specs",
    "no_sub_devices",
}


@pytest.mark.parametrize("name", ["strings.json", "translations/en.json", "translations/zh-Hant.json"])
def test_every_flow_error_and_step_has_a_string(name):
    d = _json(LOCALTUYA_DIR / name)
    for section in ("config", "options"):
        assert FLOW_ERRORS <= set(d[section]["error"]), (name, section)
    steps = d["config"]["step"]
    assert {"user", "gateway", "gateway_added", "legacy_cloud"} <= set(steps)
    assert set(steps["gateway"]["data"]) == {"gateway_id", "account", "tag", "host"}
    assert set(steps["user"]["data"]) == {"relay_url", "legacy_cloud"}
    assert {"add_relay_gateway", "relay_gateway_confirm"} <= set(d["options"]["step"])
    assert "add_relay_gateway" in d["options"]["step"]["init"]["menu_options"]
    assert "onboard_gateway" in d["config"]["progress"]
    assert {"relay_already_configured", "already_in_progress"} <= set(d["config"]["abort"])


def test_traditional_chinese_strings_use_the_agreed_wording():
    zh = _json(LOCALTUYA_DIR / "translations/zh-Hant.json")
    for section in ("config", "options"):
        errors = zh[section]["error"]
        assert errors["verification_failed"] == "ID、帳號或標籤不符"
        assert errors["locked"] == "嘗試次數過多，請 15 分鐘後再試"
    assert zh["title"] == "woowtech home"
    assert "Tuya" not in json.dumps(zh, ensure_ascii=False)
    # Not a single non-Chinese-first fallback for the steps a new user sees.
    for step in ("user", "gateway", "gateway_added"):
        assert any("一" <= ch <= "鿿" for ch in json.dumps(zh["config"]["step"][step], ensure_ascii=False))


def _flat(node, key=""):
    if not isinstance(node, dict):
        return {key: node}
    return {k: v for name, value in node.items() for k, v in _flat(value, f"{key}.{name}").items()}


def test_traditional_chinese_has_every_english_string_with_the_same_placeholders():
    en = _flat(_json(LOCALTUYA_DIR / "translations/en.json"))
    zh = _flat(_json(LOCALTUYA_DIR / "translations/zh-Hant.json"))
    assert sorted(set(en) - set(zh)) == []
    # Home Assistant drops a translated string whose placeholders differ from the English ones.
    fields = lambda text: {part[1] for part in string.Formatter().parse(text) if part[1] is not None}
    assert [k for k in en if fields(en[k]) != fields(zh[k])] == []


def test_new_user_facing_english_avoids_the_word_tuya():
    en = _json(LOCALTUYA_DIR / "translations/en.json")
    new = [en["config"]["step"][s] for s in ("user", "gateway", "gateway_added")]
    new += [en["options"]["step"][s] for s in ("add_relay_gateway", "relay_gateway_confirm")]
    new += [en["config"]["error"][k] for k in FLOW_ERRORS if k in en["config"]["error"] and k not in ("unknown",)]
    assert "Tuya" not in json.dumps(new, ensure_ascii=False)


def test_the_zh_hant_confirm_step_does_not_name_a_button_that_is_not_there():
    """It said to press 「提交」; Home Assistant's own button reads differently."""
    zh = _json(LOCALTUYA_DIR / "translations/zh-Hant.json")
    text = zh["options"]["step"]["relay_gateway_confirm"]["description"]
    assert "提交" not in text and text.endswith("按下方按鈕儲存。")


def test_every_translation_file_parses_and_keeps_its_legacy_form():
    for path in sorted((LOCALTUYA_DIR / "translations").glob("*.json")):
        d = _json(path)
        steps = d.get("config", {}).get("step", {})
        if path.name not in ("en.json", "zh-Hant.json"):
            # The translated legacy form moved to its new step id; the new first step falls back to English.
            assert "user" not in steps and "legacy_cloud" in steps, path.name


# ------------------------------------ a re-paired 3.3 gateway that fails quietly
_CREATE_TASK = asyncio.create_task  # init() replaces it for the whole session

STALE_REPLIES = {
    "silent": [],  # not even a heartbeat
    "unvalid": [b"", b"json obj data unvalid"],  # beats fine, says so in the clear
    "garbled": [b"", b"\x8f" * 32],  # beats fine, answers under its new key
}


def lan_protocol(version=3.3):
    return pytuya.TuyaProtocol(C1, fake.KEY1, version, False, pytuya.EmptyListener())


def receive(protocol, *payloads):
    for payload in payloads:
        protocol.data_received(b"")  # the bytes themselves are parsed below
        if payload:
            protocol._decode_payload(payload)


@pytest.mark.parametrize("style", STALE_REPLIES)
async def test_a_connection_with_nothing_readable_puts_the_key_in_doubt(style):
    protocol = lan_protocol()
    if STALE_REPLIES[style]:
        receive(protocol, *STALE_REPLIES[style])
    assert protocol.key_in_doubt is True


async def test_one_readable_payload_proves_the_key():
    protocol = lan_protocol()
    cipher = AESCipher(fake.KEY1.encode())
    receive(protocol, b"json obj data unvalid", cipher.encrypt(b'{"dps":{"1":true},"cid":"a4c101"}', False))
    assert protocol.key_in_doubt is False


async def test_a_gateway_that_only_acks_heartbeats_so_far_is_not_in_doubt():
    """A sleeping child at the handshake says nothing about the key."""
    protocol = lan_protocol()
    receive(protocol, b"")
    assert protocol.key_in_doubt is False


@pytest.mark.parametrize("version", [3.4, 3.5])
async def test_the_session_handshake_already_proves_newer_keys(version):
    assert lan_protocol(version).key_in_doubt is False


def quiet_interface(*, heard, in_doubt):
    iface = Mock()
    iface.version = 3.3
    iface.is_connected = True
    iface.heard = heard
    iface.key_in_doubt = in_doubt
    iface.close = AsyncMock()
    iface.gateway_beat = AsyncMock()
    iface.status = AsyncMock(return_value={})
    return iface


async def hub_of(broker, monkeypatch, **kwargs):
    hass, entry, api, devices = await relay_devices(broker)
    monkeypatch.setattr(asyncio, "create_task", _CREATE_TASK)
    gateway = coordinator.TuyaDevice(hass, entry, {**SUB1, "protocol_version": "3.3"}, True)
    gateway._interface = quiet_interface(**kwargs)
    return entry, api, gateway


async def test_a_quietly_repaired_gateway_gets_its_new_key(broker, monkeypatch, caplog):
    """Every query is answered with something unreadable, so nothing else fails."""
    entry, api, gateway = await hub_of(broker, monkeypatch, heard=True, in_doubt=True)
    broker.rotate_key(fake.GW1, "newgatewaykey001")

    await gateway._connect_subdevices()  # a round with nobody left to ask
    assert gateway._task_key_check is None
    gateway.sub_devices = {"a4c101": Mock(async_connect=AsyncMock(), close=AsyncMock())}
    await gateway._connect_subdevices()
    await asyncio.sleep(0.05)

    assert entry.data["devices"][C1]["local_key"] == "newgatewaykey001"
    assert entry.data["devices"][C2]["local_key"] == "newgatewaykey001"
    assert "paired again" in caplog.text
    await gateway.close()
    assert gateway._task_key_check.done()


async def test_the_key_is_asked_again_while_the_doubt_lasts(broker, monkeypatch, clock):
    """Tuya may be out of quota at first; the connection itself never fails."""
    entry, api, gateway = await hub_of(broker, monkeypatch, heard=True, in_doubt=True)
    broker.rotate_key(fake.GW1, "newgatewaykey001")
    broker.fail_with = "upstream_error"
    real_sleep = asyncio.sleep

    async def later(delay):
        clock.now += delay
        broker.fail_with = None
        await real_sleep(0)
        gateway._interface.key_in_doubt = len(broker.calls) < 2

    monkeypatch.setattr(coordinator.asyncio, "sleep", later)

    await asyncio.wait_for(gateway._check_hub_key(gateway._interface), 1)

    assert len(broker.calls) == 2
    assert entry.data["devices"][C1]["local_key"] == "newgatewaykey001"


@pytest.mark.parametrize("heard, asks", [(False, 1), (True, 0)])
async def test_only_a_gateway_that_sent_nothing_is_checked_at_the_handshake(
    broker, monkeypatch, heard, asks
):
    entry, api, gateway = await hub_of(broker, monkeypatch, heard=heard, in_doubt=not heard)
    iface = gateway._interface
    gateway._interface = None
    iface.status = AsyncMock(side_effect=TimeoutError("no reply"))
    monkeypatch.setattr(coordinator, "pytuya_connect", AsyncMock(return_value=iface))

    await gateway._make_connection()
    await asyncio.sleep(0.05)

    assert gateway.connected
    assert len(api.refresh_calls) == asks
    # Silence is not a working connection, so it may not cut the longer wait short.
    assert gateway._connected_since_key_refresh is (heard is True)
    await gateway.close()


async def test_a_legacy_entry_does_not_watch_the_gateway_key(broker, monkeypatch):
    hass, entry, api, devices = await relay_devices(
        broker, relay=False, extra_data={"cloud_mode": None}
    )
    monkeypatch.setattr(asyncio, "create_task", _CREATE_TASK)
    gateway = coordinator.TuyaDevice(hass, entry, SUB1, True)
    gateway._start_key_check(quiet_interface(heard=False, in_doubt=True))
    assert gateway._task_key_check is None


# ------------------------------------ the cloud withholds DP specs (quota, plan)
# RelayCloudApi itself and the real per-device validation; only the HTTP request
# and the LAN socket are replaced.
CLOUD_REASON = config_flow.ONBOARDING_FAILURES["specs_unavailable"]


def real_client(monkeypatch, broker, lan, *, empty=(), flagged=True, detected=None):
    """A broker answer with no datapoints for `empty`, flagged or not; on the
    LAN every sub-device reports `detected` (nothing by default)."""

    async def post(self, path, gw):
        known = broker.check(path, gw["gateway_id"], gw["account"], gw["tag"])
        children = [dict(c, dps_data={}) if c["id"] in empty else c for c in known["children"]]
        gateway = {"id": gw["gateway_id"], "local_key": known["key"], "online": True}
        answer = {"ok": True, "gateway": gateway, "children": children}
        return dict(answer, specs_unavailable=True) if flagged else answer

    monkeypatch.setattr(RelayCloudApi, "_post", post)
    monkeypatch.setattr(
        relay_support,
        "create_relay_api",
        lambda hass, url, gateways=None: RelayCloudApi(Mock(), url, gateways),
    )
    monkeypatch.setattr(config_flow, "setup_localtuya_devices", _SETUP_DEVICES)
    monkeypatch.setattr(config_flow, "nudge_subdevice_dps", AsyncMock(return_value={}))
    lan.iface.detect_available_dps = AsyncMock(return_value=detected or {})


def empty_hass():
    hass = fake_hass()
    hass.config_entries.async_entries.return_value = []
    return hass


@pytest.mark.parametrize("detected", [None, {"1": False}], ids=["asleep", "answers"])
async def test_no_datapoints_from_the_cloud_is_not_blamed_on_the_sensor(
    monkeypatch, broker, lan, detected
):
    real_client(monkeypatch, broker, lan, empty=(C3,), detected=detected)
    flow = setup_flow(empty_hass())

    res = await submit_gateway(flow, record(fake.GW2, fake.TAG2, HOST2))

    assert res["errors"] == {"base": "no_devices_added_specs"}
    details = res["description_placeholders"]["details"]
    assert CLOUD_REASON in details and "operate the device" not in details
    assert flow._relay_data["gateways"] == []
    for name in ("strings.json", "translations/en.json", "translations/zh-Hant.json"):
        config = _json(LOCALTUYA_DIR / name)["config"]
        text = config["error"][res["errors"]["base"]]
        # The list is in the step's description; the error box is plain text.
        assert "{details}" not in text
        assert "{details}" in config["step"]["gateway"]["description"]
        assert "喚醒" not in text and "Press a button" not in text


@pytest.mark.parametrize(
    "detected, reason",
    [(None, "empty_dps"), ({"1": False}, "no_entity_mapping")],
    ids=["asleep", "answers"],
)
async def test_without_the_flag_the_devices_reasons_are_unchanged(
    monkeypatch, broker, lan, detected, reason
):
    real_client(monkeypatch, broker, lan, empty=(C3,), flagged=False, detected=detected)
    flow = setup_flow(empty_hass())

    res = await submit_gateway(flow, record(fake.GW2, fake.TAG2, HOST2))

    assert res["errors"] == {"base": "no_devices_added"}
    details = res["description_placeholders"]["details"]
    assert config_flow.ONBOARDING_FAILURES[reason] in details and CLOUD_REASON not in details


async def test_devices_whose_specs_did_arrive_are_added_the_others_say_why(
    monkeypatch, broker, lan
):
    real_client(monkeypatch, broker, lan, empty=(C2,), detected={"1": False})
    flow = setup_flow(empty_hass())

    res = await submit_gateway(flow, record())

    assert res["step_id"] == "gateway_added"
    assert set(flow._relay_data["devices"]) == {C1}
    assert f"Switch: {CLOUD_REASON}" in res["description_placeholders"]["details"]


async def test_adding_one_device_by_hand_says_why_it_has_no_datapoints(
    monkeypatch, broker, lan
):
    real_client(monkeypatch, broker, lan, empty=(C1,))
    api = RelayCloudApi(Mock(), URL, [record()])
    await api.async_onboard_gateway(fake.GW1, fake.ACCOUNT, fake.TAG1)
    handler, hass = make_options(monkeypatch, relay_entry_data(devices={}), api=api)
    hass.config_entries.async_entries.return_value = [handler.config_entry]
    on_lan = {"ip": HOST1, "gwId": fake.GW1, "version": "3.4"}
    hass.data[DOMAIN][DATA_DISCOVERY] = SimpleNamespace(devices={fake.GW1: on_lan})

    async def submit(dev_id, node_id):
        await handler.async_step_add_device()
        form = await handler.async_step_add_device(
            {"selected_device": dev_id, "mass_configure": False}
        )
        assert form["step_id"] == "configure_device"
        return await handler.async_step_configure_device(
            {
                "friendly_name": "Child",
                "host": HOST1,
                "device_id": dev_id,
                "local_key": fake.KEY1,
                "protocol_version": "3.4",
                "enable_debug": False,
                "node_id": node_id,
            }
        )

    res = await submit(C1, "a4c101")
    assert res["errors"] == {"base": "specs_unavailable"}
    lan.iface.key_proven = True
    res = await submit(C2, "a4c102")  # its specs did arrive: the device's own matter
    assert res["errors"] == {"base": "sub_device_silent"}
    for name in ("strings.json", "translations/en.json", "translations/zh-Hant.json"):
        assert "specs_unavailable" in _json(LOCALTUYA_DIR / name)["options"]["error"]

    # A device that answers gets further; auto configure then has no codes to go by.
    lan.iface.detect_available_dps = AsyncMock(return_value={"1": False})
    res = await submit(C1, "a4c101")
    assert res["step_id"] == "device_setup_method_no_specs"
    res = await handler.async_step_auto_configure_device()
    assert res["description_placeholders"]["err_msg"] == CLOUD_REASON.rstrip(".")


@pytest.mark.parametrize(
    "empty, flagged, error",
    [
        ((C1, C2), True, "gateway_no_status_specs"),
        ((C1, C2), False, "gateway_no_status"),
        ((C1,), True, "gateway_no_status"),
    ],
    ids=["withheld", "no-datapoints", "another-was-asked"],
)
async def test_a_3_3_data_unvalid_hub_without_specs_is_given_the_clouds_reason(
    monkeypatch, broker, lan, empty, flagged, error
):
    """Its key is proved through a sub-device, asked by DP id. Without the specs
    there is nobody to ask, which is not the hub's doing. If one could be asked
    and stayed silent, the advice about the hub stands."""
    real_client(monkeypatch, broker, lan, empty=empty, flagged=flagged)
    lan.iface.version = 3.3
    lan.iface.exchange = AsyncMock(return_value=None)
    lan.iface.data_unvalid_seen = True
    on_lan = {"ip": HOST1, "gwId": fake.GW1, "version": "3.3"}
    hass = fake_hass({fake.GW1: on_lan})
    hass.config_entries.async_entries.return_value = []
    flow = setup_flow(hass)

    res = await submit_gateway(flow, record())

    assert res["errors"] == {"base": error}, res
    assert flow._relay_data["gateways"] == []
    for name in ("strings.json", "translations/en.json", "translations/zh-Hant.json"):
        data = _json(LOCALTUYA_DIR / name)
        for section in ("config", "options"):
            assert data[section]["error"][error]


# ----------------------------------------------------------------- outages
def real_api(monkeypatch, broker, *, hang=None, delay=0, gateways=None):
    """RelayCloudApi itself, answered by `broker`; `hang` is an event to wait for."""

    async def post(self, path, gw):
        if hang:
            await hang.wait()
        await asyncio.sleep(delay)
        known = broker.check(path, gw["gateway_id"], gw["account"], gw["tag"])
        gateway = {"id": gw["gateway_id"], "local_key": known["key"], "online": True}
        return {"ok": True, "gateway": gateway, "children": known["children"]}

    monkeypatch.setattr(RelayCloudApi, "_post", post)
    return RelayCloudApi(Mock(), URL, gateways or [record()])


async def add_device_form(monkeypatch, api):
    handler, hass = make_options(monkeypatch, relay_entry_data(), api=api)
    hass.config_entries.async_entries.return_value = [handler.config_entry]
    on_lan = {"ip": HOST1, "gwId": fake.GW1, "version": "3.4"}
    hass.data[DOMAIN][DATA_DISCOVERY] = SimpleNamespace(devices={fake.GW1: on_lan})
    form = await handler.async_step_add_device()
    selector = next(
        v
        for k, v in form["data_schema"].schema.items()
        if str(k) == "selected_device"
    )
    return form["errors"], {option["value"] for option in selector.config["options"]}


@pytest.mark.parametrize(
    "code,shown",
    [
        ("upstream_error", "upstream_error"),
        ("network", "network_error"),
        ("locked", "locked"),
        ("verification_failed", "cloud_list_refused"),
        (None, None),
    ],
)
async def test_add_device_says_why_the_cloud_list_is_missing(
    monkeypatch, broker, code, shown
):
    broker.fail_with = code
    api = real_api(monkeypatch, broker)
    errors, listed = await add_device_form(monkeypatch, api)

    assert errors == ({"base": shown} if shown else {})
    assert (C2 in listed) is (code is None)


async def test_add_device_waits_for_a_list_that_is_on_its_way(monkeypatch, broker):
    api = real_api(monkeypatch, broker, delay=0.05)
    sync = asyncio.ensure_future(api.async_get_devices_list())
    await asyncio.sleep(0.01)

    errors, listed = await add_device_form(monkeypatch, api)

    assert errors == {} and C2 in listed
    await sync


async def test_add_device_says_so_when_the_key_service_hangs(monkeypatch, broker):
    monkeypatch.setattr(relay_support, "LIST_WAIT", 0.05)
    release = asyncio.Event()
    api = real_api(monkeypatch, broker, hang=release)
    sync = asyncio.ensure_future(api.async_get_devices_list())
    await asyncio.sleep(0.01)

    errors, _ = await add_device_form(monkeypatch, api)

    assert errors == {"base": "cloud_pending"}
    release.set()
    await sync
    assert len(broker.calls) == 1  # waiting asked nothing more


async def test_diagnostics_name_the_cloud_failure_of_each_gateway(monkeypatch, broker):
    release = asyncio.Event()
    release.set()
    gateways = [record(), record(fake.GW2, fake.TAG2, HOST2)]
    api = real_api(
        monkeypatch, broker, hang=release, gateways=relay_support.gateway_records(gateways)
    )
    data = relay_entry_data()
    data["gateways"] = gateways
    entry = SimpleNamespace(entry_id="e1", data=data)
    broker.fail_with = "upstream_error"
    await api.async_get_devices_list()

    out = await diagnostics.async_get_config_entry_diagnostics(diag_hass(api), entry)

    assert out["cloud_errors"] == {
        fake.GW1[:6]: "upstream_error",
        fake.GW2[:6]: "upstream_error",
    }
    assert fake.GW1 not in json.dumps(out["cloud_errors"])

    # A request still unanswered neither delays diagnostics nor goes unnamed.
    release.clear()
    api = real_api(monkeypatch, broker, hang=release)
    sync = asyncio.ensure_future(api.async_get_devices_list())
    await asyncio.sleep(0.01)
    async with asyncio.timeout(1):
        out = await diagnostics.async_get_config_entry_diagnostics(
            diag_hass(api), entry
        )
    assert out["cloud_errors"][fake.GW1[:6]] == "no_answer_yet"
    release.set()
    await sync


@pytest.mark.parametrize("code", ["upstream_error", "network"])
async def test_a_success_ends_the_wait_an_outage_built_up(broker, clock, code):
    gateways = [record(), record(fake.GW2, fake.TAG2, HOST2)]
    api = fake.FakeRelayCloudApi(broker, URL, relay_support.gateway_records(gateways))
    await api.async_get_devices_list()
    refresher = relay_support.RelayKeyRefresher(api)
    broker.fail_with = code

    async def outage(minutes):
        before = len(broker.calls)
        for _ in range(minutes):
            await refresher.refresh(fake.GW2, fake.KEY2)
            clock.now += 60
        return len(broker.calls) - before

    # The pace during the outage is the old one.
    assert await outage(17) == (3 if code == "upstream_error" else 17)
    broker.fail_with = None
    broker.rotate_key(fake.GW2, NEW_KEY)
    if code == "upstream_error":
        assert await refresher.refresh(fake.GW2, fake.KEY2) == fake.KEY2  # waiting
    await api.async_onboard_gateway(fake.GW1, fake.ACCOUNT, fake.TAG1)

    assert await refresher.refresh(fake.GW2, fake.KEY2) == NEW_KEY


async def test_one_gateway_failing_on_its_own_still_backs_off(
    monkeypatch, broker, clock
):
    gateways = [record(), record(fake.GW2, fake.TAG2, HOST2)]
    api = fake.FakeRelayCloudApi(broker, URL, relay_support.gateway_records(gateways))
    await api.async_get_devices_list()
    refresher = relay_support.RelayKeyRefresher(api)
    check = broker.check

    def check_all_but_gw2(endpoint, gateway_id, account, tag):
        answer = check(endpoint, gateway_id, account, tag)
        if gateway_id == fake.GW2:
            raise fake.relay_error("upstream_error")
        return answer

    monkeypatch.setattr(broker, "check", check_all_but_gw2)
    broker.calls.clear()
    for _ in range(24 * 60):  # the other gateway keeps succeeding meanwhile
        await refresher.refresh(fake.GW2, fake.KEY2)
        await refresher.refresh(fake.GW1, fake.KEY1, was_working=True)
        clock.now += 60

    assert len([c for c in broker.calls if c[1] == fake.GW2]) <= 29


async def test_a_refused_tag_is_not_asked_again_because_another_works(broker, clock):
    """Asking early would count toward the key service's lockout."""
    gateways = [record(), record(fake.GW2, fake.TAG2, HOST2)]
    api = fake.FakeRelayCloudApi(broker, URL, relay_support.gateway_records(gateways))
    await api.async_get_devices_list()
    refresher = relay_support.RelayKeyRefresher(api)
    broker.fail_with = "upstream_error"
    await refresher.refresh(fake.GW2, fake.KEY2)
    broker.fail_with = None
    broker.gateways[fake.GW2]["tag"] = "Nn2Bb3Vv4Cc5"
    clock.now += relay_support.REFRESH_INTERVAL_OK
    await refresher.refresh(fake.GW2, fake.KEY2)  # refused
    calls = len(broker.calls)

    await api.async_onboard_gateway(fake.GW1, fake.ACCOUNT, fake.TAG1)
    clock.now += 60
    await refresher.refresh(fake.GW2, fake.KEY2)

    assert len(broker.calls) == calls + 1  # the onboard of the other one only
