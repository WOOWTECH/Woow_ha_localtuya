"""Relay mode, 3.3: a gateway that answers every status query "data unvalid".

The real onboarding, broker client, protocol and coordinator talk to the hub in
loopback_hub over TCP; only the broker's HTTP request is replaced.
"""

import asyncio
import functools
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.core import HomeAssistant

from .loopback_hub import CONTROL, CONTROL_NEW, DP_QUERY, LoopbackHub
from custom_components.localtuya import config_flow, coordinator, relay_support
from custom_components.localtuya.const import DATA_DISCOVERY, DOMAIN
from custom_components.localtuya.coordinator import HassLocalTuyaData
from custom_components.localtuya.core import pytuya
from custom_components.localtuya.core.relay_api import RelayCloudApi

_CREATE_TASK = asyncio.create_task
_RUNNING_LOOP = asyncio.get_running_loop

GW = "bf00gateway000000001"
KEY, OTHER_KEY = "gatewaylocalkey1", "anothergatewaykey"[:16]
CHILD, NODE = "bf01switch0000001", "a4c101"
SENSOR, SENSOR_NODE = "bf02sensor0000002", "a4c102"
ACCOUNT, TAG = "owner@example.com", "7Kq9mP2xLd4Z"
HOST = "127.0.0.1"


def row(dev_id, node, category="kg", code="switch_1"):
    spec = {
        "id": 1,
        "code": code,
        "type": "Boolean",
        "values": "{}",
        "accessMode": "rw",
    }
    return {
        "id": dev_id,
        "node_id": node,
        "name": "Kitchen",
        "category": category,
        "product_name": "Switch",
        "product_id": "pid1",
        "online": True,
        "dps_data": {"1": spec},
    }


@pytest.fixture(autouse=True)
def real_loop(monkeypatch):
    monkeypatch.setattr(asyncio, "create_task", _CREATE_TASK)
    monkeypatch.setattr(asyncio, "get_running_loop", _RUNNING_LOOP)
    monkeypatch.setattr(pytuya, "TIMEOUT_REPLY", 0.3)
    monkeypatch.setattr(pytuya, "TIMEOUT_REPLY_SUBDEVICE", 0.3)
    monkeypatch.setattr(config_flow, "GATEWAY_CONNECT_RETRY_DELAY", 0)


@pytest.fixture
def broker(monkeypatch):
    """The key service: the real client, with its HTTP request answered here."""
    state = SimpleNamespace(rows=[row(CHILD, NODE)])

    async def post(self, path, gw):
        gateway = {"id": GW, "name": "Hub", "local_key": KEY, "online": True}
        return {"ok": True, "gateway": gateway, "children": state.rows}

    monkeypatch.setattr(RelayCloudApi, "_post", post)
    monkeypatch.setattr(
        relay_support,
        "create_relay_api",
        lambda hass, url, gateways=None: RelayCloudApi(Mock(), url, gateways or []),
    )
    return state


def aim_at(monkeypatch, hub):
    connect = functools.partial(pytuya.connect, port=hub.port)
    monkeypatch.setattr(config_flow.pytuya, "connect", connect)
    monkeypatch.setattr(coordinator, "pytuya_connect", connect)


async def onboard():
    hass = SimpleNamespace(data={DOMAIN: {}}, config_entries=Mock())
    hass.config_entries.async_entries.return_value = []
    announced = {GW: {"ip": HOST, "gwId": GW, "version": "3.3"}}
    hass.data[DOMAIN][DATA_DISCOVERY] = SimpleNamespace(devices=announced)
    record = {"gateway_id": GW, "account": ACCOUNT, "tag": TAG, "host": HOST}
    return await config_flow.onboard_relay_gateway(
        hass, "https://broker.example.test", record, {}
    )


def loaded(device):
    """The entry as Home Assistant runs it: the hub connection and one child."""
    hass = HomeAssistant("")
    data = {"cloud_mode": "relay", "gateways": [], "devices": {CHILD: device}}
    entry = SimpleNamespace(entry_id="e1", data=data, title="t")
    api = RelayCloudApi(Mock(), "https://broker.example.test", [])
    hass.data[DOMAIN] = {"e1": HassLocalTuyaData(api, {}, None)}
    gateway = coordinator.TuyaDevice(hass, entry, device, True)
    child = coordinator.TuyaDevice(hass, entry, device)
    child.gateway = gateway
    gateway.sub_devices[NODE] = child
    return gateway, child


def only_queries(hub):
    """Nothing was set: no CONTROL, and every DP named in a query had no value."""
    assert hub.sent(CONTROL) == []
    for request in hub.sent(CONTROL_NEW):
        assert set(request["dps"].values()) <= {None}


def child_queries(hub):
    return [r for r in hub.sent(CONTROL_NEW) if "cid" in r]


@pytest.mark.parametrize("reply", ["status", "control_new"])
async def test_the_gateway_is_added_and_its_sub_device_read(monkeypatch, broker, reply):
    async with LoopbackHub(KEY, children={NODE: {"1": True}}, reply=reply) as hub:
        aim_at(monkeypatch, hub)
        result = await onboard()
        assert "error" not in result, result
        device = result["devices"][CHILD]
        assert device["protocol_version"] == "3.3" and device["node_id"] == NODE
        assert [e["platform"] for e in device["entities"]] == ["switch"]
        assert result["fails"] == {}
        only_queries(hub)

        # The loaded integration reads the state the same way, without the broker.
        gateway, child = loaded(device)
        try:
            await gateway.async_connect()
            for _ in range(100):
                if child._status:
                    break
                await asyncio.sleep(0.02)
            assert gateway.connected and child._status == {"1": True}
            only_queries(hub)
        finally:
            await gateway.close()


async def test_a_write_only_sub_device_is_never_asked_by_dp_id(monkeypatch, broker):
    """An IR sender has no state; naming its send DPs could only do harm."""
    async with LoopbackHub(KEY, children={NODE: {"1": True}}) as hub:
        aim_at(monkeypatch, hub)
        device = (await onboard())["devices"][CHILD]
        # Neither the child nor the hub holder that borrows its config.
        gateway, child = loaded({**device, "manual_dps_strings": "0"})
        try:
            await gateway.async_connect()
            await asyncio.sleep(0.5)
            assert gateway.connected
            assert gateway._interface._cid_dps == {}
        finally:
            await gateway.close()


@pytest.mark.parametrize("reply", ["echo", "nothing", "silent"])
async def test_no_value_from_a_sub_device_is_no_proof(monkeypatch, broker, reply):
    """An echo of the query, "data unvalid" again, or nothing at all."""
    async with LoopbackHub(KEY, reply=reply) as hub:
        aim_at(monkeypatch, hub)
        result = await onboard()
        assert result == {"error": "gateway_no_status", "gw_id": GW}
        only_queries(hub)


async def test_a_hub_that_answers_plain_child_queries_needs_no_dp_ids(
    monkeypatch, broker
):
    async with LoopbackHub(KEY, plain_child_queries=True, reply="silent") as hub:
        aim_at(monkeypatch, hub)
        result = await onboard()
        assert set(result["devices"]) == {CHILD}
        assert child_queries(hub) == []


@pytest.mark.parametrize("reply", ["silent", "nothing"])
async def test_an_ir_sender_listed_first_does_not_change_how_others_are_asked(
    monkeypatch, broker, reply
):
    """It is never queried, so the hub is asked for the proof of its key first.

    "data unvalid" to that must not switch the shared connection to queries by
    DP id: this hub answers only the plain ones.
    """
    broker.rows = [
        row(SENSOR, SENSOR_NODE, "wnykq", "ir_send"),
        row(CHILD, NODE),
    ]
    async with LoopbackHub(KEY, plain_child_queries=True, reply=reply) as hub:
        aim_at(monkeypatch, hub)
        result = await onboard()
        assert CHILD in result["devices"], result
        assert child_queries(hub) == []


async def test_a_sleeping_child_does_not_block_an_awake_one(monkeypatch, broker):
    broker.rows = [
        row(SENSOR, SENSOR_NODE, "pir", "switch_1"),  # listed first, asleep
        row(CHILD, NODE),
    ]
    async with LoopbackHub(KEY, children={NODE: {"1": False}}) as hub:
        aim_at(monkeypatch, hub)
        result = await onboard()
        assert CHILD in result["devices"], result
        asked = [r["cid"] for r in child_queries(hub)]
        assert asked[0] == NODE  # awake sub-devices are asked first
        only_queries(hub)


async def test_another_key_is_still_the_wrong_device(monkeypatch, broker):
    async with LoopbackHub(OTHER_KEY) as hub:
        aim_at(monkeypatch, hub)
        assert await onboard() == {"error": "wrong_device_at_ip", "gw_id": GW}
        assert child_queries(hub) == []


async def test_without_dp_ids_nothing_more_is_sent(monkeypatch):
    """A cloud-key or manual entry registers no DP ids: behaviour as before."""
    async with LoopbackHub(KEY) as hub:
        iface = await pytuya.connect(HOST, GW, KEY, 3.3, False, port=hub.port)
        try:
            iface.add_dps_to_request(["1"])
            assert await iface.status(cid=NODE) == {}
            assert hub.sent(CONTROL_NEW) == [] and len(hub.sent(DP_QUERY)) == 1
        finally:
            await iface.close()


async def test_the_dp_ids_of_one_sub_device_are_not_asked_of_another():
    async with LoopbackHub(
        KEY, children={NODE: {"1": True}, SENSOR_NODE: {"7": 3}}
    ) as hub:
        iface = await pytuya.connect(HOST, GW, KEY, 3.3, False, port=hub.port)
        try:
            iface.add_dps_to_request(["1", "0"], NODE)  # "0" marks write-only
            iface.add_dps_to_request({"7": None}, SENSOR_NODE)
            assert await iface.status(cid=NODE) == {"1": True}
            assert await iface.status(cid=SENSOR_NODE) == {"7": 3}
            assert [r["dps"] for r in hub.sent(CONTROL_NEW)] == [
                {"1": None},
                {"7": None},
            ]
        finally:
            await iface.close()


async def test_an_unreadable_frame_nobody_asked_for_is_ignored():
    async with LoopbackHub(KEY, children={NODE: {"1": True}}) as hub:
        iface = await pytuya.connect(HOST, GW, KEY, 3.3, False, port=hub.port)
        try:
            payload = pytuya.AESCipher(KEY.encode()).encrypt(
                b"json obj data unvalid", False
            )
            frame = pytuya.TuyaMessage(0, pytuya.CMDType.STATUS, 0, payload, 0)
            iface.dispatcher.callback_status_update(frame)  # raised TypeError
            assert iface.data_unvalid_seen
        finally:
            await iface.close()
