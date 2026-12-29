"""Options: type a gateway's new key by hand, without the key service or a cloud.

Home Assistant's own options flow; the key is tried with the real protocol on the
hub in loopback_hub over TCP.
"""

import copy
import logging
from unittest.mock import Mock

import pytest
from homeassistant.helpers.translation import async_get_translations

from .loopback_hub import LoopbackHub
from .real_ha import (
    C1,
    C2,
    C3,
    GW1,
    GW2,
    HOST1,
    HOST2,
    KEY1,
    KEY2,
    Discovery,
    device,
    options_flow,
    running,
    settle,
    submit,
    two_gateways,
)
from custom_components.localtuya import config_flow, relay_support
from custom_components.localtuya.core import pytuya
from custom_components.localtuya.discovery import TuyaDiscovery

NEW_KEY = "Brand<New>Key$16"
WRONG_KEY = "Wrong<Old>Key$16"
BY_HAND = "bf04manual0000004"
_CONNECT = pytuya.connect


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    wait_for = pytuya.MessageDispatcher.wait_for

    async def soon(self, seqno, cmd, timeout=0.3):
        return await wait_for(self, seqno, cmd, timeout)

    monkeypatch.setattr(pytuya.MessageDispatcher, "wait_for", soon)
    monkeypatch.setattr(pytuya, "TIMEOUT_REPLY", 0.3)
    monkeypatch.setattr(pytuya, "TIMEOUT_REPLY_SUBDEVICE", 0.3)
    monkeypatch.setattr(config_flow, "GATEWAY_CONNECT_RETRY_DELAY", 0)


def entry_data(kind):
    """Two gateways; one sub-device of the first was added without its gateway id."""
    data = two_gateways()
    data["devices"][BY_HAND] = device(BY_HAND, "a4c104", None, KEY1, HOST1, "Porch")
    if kind != "relay":
        for key in ("cloud_mode", "relay_url", "gateways"):
            del data[key]
        data.update(
            region="eu", client_id="", client_secret="", user_id="", no_cloud=True
        )
        # Here the first gateway is a device of its own, as by-hand setups have it.
        data["devices"][GW1] = device(GW1, None, None, KEY1, HOST1, "Hub")
    return data


def aim_at(monkeypatch, hub):
    """The check talks to `hub`; the running entry keeps its stand-in connection."""
    tried = []

    async def connect(host, dev_id, key, version, debug, listener=None):
        tried.append(host)
        return await _CONNECT(
            "127.0.0.1", dev_id, key, version, debug, listener, port=hub.port
        )

    monkeypatch.setattr(config_flow.pytuya, "connect", connect)
    return tried


def choices(form):
    selector = next(
        v for k, v in form["data_schema"].schema.items() if str(k) == "gateway_id"
    )
    return {o["value"]: o["label"] for o in selector.config["options"]}


async def type_key(hass, entry, gateway, key, form=None):
    if form is None:
        form = await options_flow(hass, entry, "gateway_key")
    assert gateway in choices(form), choices(form)
    step = await submit(hass, form, {"gateway_id": gateway, "local_key": key})
    if step["type"] != "progress":
        return step
    assert step["progress_action"] == "check_gateway_key"
    await hass.config_entries.options._progress[form["flow_id"]]._gateway_task
    await settle(hass)
    return await hass.config_entries.options.async_configure(form["flow_id"])


def relay_calls(monkeypatch):
    calls = []

    def answer(path, gateway):
        calls.append(path)
        raise relay_support.RelayError("network")

    return calls, answer


@pytest.mark.parametrize("version", ["3.3", "3.4", "3.5"])
@pytest.mark.parametrize("kind", ["relay", "no cloud"])
async def test_a_proved_key_is_stored_for_the_whole_gateway_at_once(
    tmp_path, monkeypatch, caplog, kind, version
):
    caplog.set_level(logging.DEBUG)
    calls, answer = relay_calls(monkeypatch)
    data = entry_data(kind)
    async with (
        LoopbackHub(NEW_KEY, version) as hub,
        running(tmp_path, monkeypatch, data, answer=answer) as (hass, entry, lan),
    ):
        aim_at(monkeypatch, hub)
        form = await options_flow(hass, entry, "gateway_key")
        await settle(hass)
        calls.clear()  # opening the settings asks for the device list
        update = Mock(wraps=hass.config_entries.async_update_entry)
        monkeypatch.setattr(hass.config_entries, "async_update_entry", update)

        gateway = GW1 if kind == "relay" else HOST1
        done = await type_key(hass, entry, gateway, NEW_KEY, form)
        assert done["type"] == "create_entry", done
        await settle(hass)

        saved = copy.deepcopy(dict(entry.data))
        saved.pop("updated_at")
        for dev_id in {C1, C2, BY_HAND, GW1} & set(data["devices"]):
            data["devices"][dev_id]["local_key"] = NEW_KEY
        assert saved == data  # and nothing else changed: C3 is on the other gateway
        assert saved["devices"][C3]["local_key"] == KEY2
        assert len([c for c in update.mock_calls if "data" in c.kwargs]) == 1
        assert calls == []  # neither the form nor the reload asks the key service
        # The reloaded entry talks to the gateway with the new key.
        runtime = hass.data["localtuya"][entry.entry_id]
        assert runtime.devices[HOST1].local_key == NEW_KEY
    assert NEW_KEY not in caplog.text and KEY1 not in caplog.text


@pytest.mark.parametrize("version", ["3.3", "3.4", "3.5"])
async def test_a_key_the_gateway_refuses_is_not_stored(
    tmp_path, monkeypatch, caplog, version
):
    caplog.set_level(logging.DEBUG)
    async with (
        LoopbackHub(NEW_KEY, version) as hub,
        running(tmp_path, monkeypatch, entry_data("relay")) as (hass, entry, lan),
    ):
        aim_at(monkeypatch, hub)
        before = copy.deepcopy(dict(entry.data))
        form = await type_key(hass, entry, GW1, WRONG_KEY)
        assert form["step_id"] == "gateway_key"
        assert form["errors"] == {"base": "key_not_accepted"}
        assert dict(entry.data) == before
        # The gateway stays chosen; the key is not sent back to the browser.
        suggested = {
            str(k): (k.description or {}).get("suggested_value")
            for k in form["data_schema"].schema
        }
        assert suggested == {"gateway_id": GW1, "local_key": None}
        assert WRONG_KEY not in str(form)

        # The form is ready for another try.
        done = await type_key(hass, entry, GW1, NEW_KEY, form)
        assert done["type"] == "create_entry", done
        await settle(hass)
        assert entry.data["devices"][C1]["local_key"] == NEW_KEY
    assert WRONG_KEY not in caplog.text and NEW_KEY not in caplog.text


async def test_other_reasons_not_to_store_a_key(tmp_path, monkeypatch):
    async with (
        LoopbackHub(NEW_KEY, "3.3", reply="nothing") as hub,
        running(tmp_path, monkeypatch, entry_data("relay")) as (hass, entry, lan),
    ):
        tried = aim_at(monkeypatch, hub)
        before = copy.deepcopy(dict(entry.data))

        async def error(key):
            return (await type_key(hass, entry, GW1, key))["errors"]["base"]

        assert await error("tooshort") == "invalid_key"
        assert await error("金鑰金鑰金鑰金鑰金鑰金鑰金鑰金鑰") == "invalid_key"
        assert await error(f" {KEY1} ") == "key_unchanged"
        assert tried == []  # the gateway was not bothered with any of these
        assert await error(NEW_KEY) == "key_not_checked"
        monkeypatch.setattr(
            hass.data["localtuya"]["discovery"],
            "devices",
            {GW2: {"ip": HOST1, "gwId": GW2, "version": "3.3"}},
        )
        assert await error(NEW_KEY) == "wrong_device_at_ip"
        hass.data["localtuya"]["discovery"].devices = {}
        hub.port = 1  # nothing listens there
        assert await error(NEW_KEY) == "gateway_unreachable"
        assert dict(entry.data) == before


def heard(monkeypatch, hass, *gateways):
    """`gateways` announced themselves from the first address, in this order."""
    discovery = TuyaDiscovery()
    for gateway in gateways:
        discovery.device_found({"ip": HOST1, "gwId": gateway, "version": "3.3"})
    monkeypatch.setattr(
        hass.data["localtuya"]["discovery"], "devices", discovery.devices
    )


@pytest.mark.parametrize("kind", ["relay", "no cloud"])
async def test_the_key_of_a_gateway_that_took_over_the_address_is_refused(
    tmp_path, monkeypatch, kind
):
    async with (
        LoopbackHub(NEW_KEY, "3.3") as hub,
        running(tmp_path, monkeypatch, entry_data(kind)) as (hass, entry, lan),
    ):
        tried = aim_at(monkeypatch, hub)
        heard(monkeypatch, hass, GW1, GW2)
        before = copy.deepcopy(dict(entry.data))
        form = await type_key(hass, entry, GW1 if kind == "relay" else HOST1, NEW_KEY)
        assert form["type"] == "form", form
        assert form["errors"] == {"base": "wrong_device_at_ip"}
        assert tried == []
        assert dict(entry.data) == before


async def test_a_gateway_back_at_its_address_gets_its_key(tmp_path, monkeypatch):
    async with (
        LoopbackHub(NEW_KEY, "3.3") as hub,
        running(tmp_path, monkeypatch, entry_data("relay")) as (hass, entry, lan),
    ):
        aim_at(monkeypatch, hub)
        heard(monkeypatch, hass, GW2, GW1)
        done = await type_key(hass, entry, GW1, NEW_KEY)
        assert done["type"] == "create_entry", done
        await settle(hass)
        assert entry.data["devices"][C1]["local_key"] == NEW_KEY


async def test_a_key_half_stored_by_hand_is_still_tried(tmp_path, monkeypatch):
    """The gateway's own device has the typed key and is "connected": no proof."""
    data = entry_data("no cloud")
    data["devices"][GW1]["local_key"] = WRONG_KEY
    async with (
        LoopbackHub(NEW_KEY, "3.3") as hub,
        running(tmp_path, monkeypatch, data) as (hass, entry, lan),
    ):
        aim_at(monkeypatch, hub)
        assert hass.data["localtuya"][entry.entry_id].devices[HOST1].connected
        form = await type_key(hass, entry, HOST1, WRONG_KEY)
        assert form["errors"] == {"base": "key_not_accepted"}
        assert entry.data["devices"][C1]["local_key"] == KEY1


async def test_the_menu_and_the_words(tmp_path, monkeypatch):
    async with running(
        tmp_path, monkeypatch, entry_data("no cloud"), language="zh-Hant"
    ) as (hass, entry, lan):
        form = await options_flow(hass, entry, "gateway_key")
        assert choices(form) == {
            HOST1: f"{HOST1} ({GW1})",
            HOST2: f"{HOST2} ({GW2})",
        }
        for language in ("en", "zh-Hant"):
            words = await async_get_translations(
                hass, language, "options", {"localtuya"}
            )
            keys = ["step.init.menu_options.gateway_key", "progress.check_gateway_key"]
            keys += [f"step.gateway_key.{k}" for k in ("title", "description")]
            keys += [f"step.gateway_key.data.{k}" for k in ("gateway_id", "local_key")]
            keys += ["error.invalid_key", "error.key_unchanged"]
            keys += ["error.key_not_accepted", "error.key_not_checked"]
            for key in keys:
                assert words[f"component.localtuya.options.{key}"], key


async def test_without_sub_devices_there_is_nothing_to_type(tmp_path, monkeypatch):
    data = entry_data("no cloud")
    data["devices"] = {GW1: data["devices"][GW1]}  # a Wi-Fi device, say
    async with running(tmp_path, monkeypatch, data) as (hass, entry, lan):
        menu = await hass.config_entries.options.async_init(entry.entry_id)
        assert "gateway_key" not in menu["menu_options"]


def test_who_shares_a_typed_key():
    data = entry_data("no cloud")
    moved, other = "bf05moved00000005", "bf06other00000006"
    old_ip = "192.0.2.99"
    # Same gateway and key, but its stored IP address is outdated.
    data["devices"][moved] = device(moved, "a4c105", GW1, KEY1, old_ip, "Moved")
    # Same gateway id and another key: not shown to be the same gateway.
    data["devices"][other] = device(other, "a4c106", GW1, KEY2, old_ip, "Other")
    targets = relay_support.typed_key_targets(data)
    assert set(targets[HOST1]["members"]) == {C1, C2, BY_HAND, GW1, moved}
    assert targets[HOST2]["members"] == [C3]

    # A relay entry: a sub-device of none of its gateways is offered on its own.
    relay = entry_data("relay")
    relay["devices"][other] = device(other, "a4c106", None, KEY2, old_ip, "Other")
    targets = relay_support.typed_key_targets(relay)
    assert set(targets) == {GW1, GW2, old_ip}
    assert set(targets[GW1]["members"]) == {C1, C2, BY_HAND}
    assert targets[old_ip] == {
        "host": old_ip,
        "gateway_id": None,
        "members": [other],
    }
