"""Relay (key broker) mode: setup flow, options flow, key refresh, entry setup, diagnostics.

The broker and its client are the fakes in fake_relay_api (installed through the
integration's single seam); the LAN is stubbed at pytuya.connect. No network.
"""

import asyncio
import json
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
from custom_components.localtuya.switch import LocalTuyaSwitch, DOMAIN as SWITCH

HOST1 = "192.168.1.50"
HOST2 = "192.168.1.51"
URL = "https://broker.example.test"
C1, C2, C3 = "bf01bulb000000001", "bf02sw0000000002", "bf03sens00000003"
LOCALTUYA_DIR = Path(config_flow.__file__).parent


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
    return state


def fake_hass(discovered=None):
    hass = SimpleNamespace(data={DOMAIN: {}}, config_entries=Mock())
    # The test harness stubs asyncio.create_task out, so give hass a real one.
    hass.async_create_task = lambda coro, *a, **k: asyncio.ensure_future(coro)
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


def make_options(monkeypatch, data, broker=None, live=None):
    hass = fake_hass()
    entry = SimpleNamespace(entry_id="e1", data=data, title=PRODUCT_NAME)
    gateways = relay_support.gateway_records(data.get("gateways", []))
    api = fake.FakeRelayCloudApi(broker or fake.FakeBroker(), URL, gateways)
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
    assert menu["menu_options"] == ["add_device", "add_relay_gateway", "edit_device"]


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


async def test_options_opening_refreshes_the_list_from_the_broker_without_raising(monkeypatch, broker):
    handler, hass = make_options(monkeypatch, relay_entry_data(), broker)
    await handler.async_step_init()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    api = hass.data[DOMAIN]["e1"].cloud_data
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


async def test_refresh_falls_back_to_a_full_onboard_when_nothing_is_known_yet(broker):
    """The broker is not called at startup, so the first refresh may have nothing to update."""

    class RefreshOnlyUpdates(fake.FakeRelayCloudApi):
        async def async_refresh_gateway(self, gateway_id):
            self.refresh_calls.append(gateway_id)  # updates what it knows; knows nothing

    api = RefreshOnlyUpdates(broker, URL, relay_support.gateway_records([record()]))
    assert await relay_support.RelayKeyRefresher(api).refresh(fake.GW1) == fake.KEY1
    assert api.refresh_calls == [fake.GW1]
    assert broker.calls == [("onboard", fake.GW1, fake.ACCOUNT, fake.TAG1)]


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
    relay_support.create_relay_api("HASS", URL, [record()])
    client.assert_called_once_with(
        "SESSION",
        URL,
        gateways=[{"gateway_id": fake.GW1, "account": fake.ACCOUNT, "tag": fake.TAG1}],
        user_agent=relay_support.USER_AGENT,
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

    out = await diagnostics.async_get_config_entry_diagnostics(diag_hass(api), entry)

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
    assert relay_support.normalize_relay_url("http://10.0.0.5:8787") == "http://10.0.0.5:8787"
    for bad in ("", "a.example", "ftp://a.example", "https://", "https://a.example/?k=v"):
        assert relay_support.normalize_relay_url(bad) is None


def _json(path):
    return json.loads(path.read_text(encoding="utf-8"))


FLOW_ERRORS = set(relay_support._FORM_ERRORS.values()) | {
    "unknown",
    "invalid_host",
    "invalid_relay_url",
    "gateway_unreachable",
    "wrong_device_at_ip",
    "no_devices_added",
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
    assert "relay_already_configured" in d["config"]["abort"]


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


def test_new_user_facing_english_avoids_the_word_tuya():
    en = _json(LOCALTUYA_DIR / "translations/en.json")
    new = [en["config"]["step"][s] for s in ("user", "gateway", "gateway_added")]
    new += [en["options"]["step"][s] for s in ("add_relay_gateway", "relay_gateway_confirm")]
    new += [en["config"]["error"][k] for k in FLOW_ERRORS if k in en["config"]["error"] and k not in ("unknown",)]
    assert "Tuya" not in json.dumps(new, ensure_ascii=False)


def test_every_translation_file_parses_and_keeps_its_legacy_form():
    for path in sorted((LOCALTUYA_DIR / "translations").glob("*.json")):
        d = _json(path)
        steps = d.get("config", {}).get("step", {})
        if path.name not in ("en.json", "zh-Hant.json"):
            # The translated legacy form moved to its new step id; the new first step falls back to English.
            assert "user" not in steps and "legacy_cloud" in steps, path.name
