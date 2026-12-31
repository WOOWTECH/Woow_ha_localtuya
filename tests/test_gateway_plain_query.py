"""3.3 hubs that say "data unvalid" to the sub-device list and to queries by DP id.

The loaded integration (real coordinator and protocol) against the hub in
loopback_hub: such a hub may still answer a plain status query. An earlier fix
(27ab2f1, withdrawn) tried both ways while connecting, which could keep a
sub-device that stays silent from connecting at all.
"""

import asyncio
import contextlib
import functools
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import HomeAssistant, callback

from .loopback_hub import CONTROL, CONTROL_NEW, DP_QUERY, LoopbackHub
from custom_components.localtuya import coordinator
from custom_components.localtuya.const import DOMAIN
from custom_components.localtuya.coordinator import HassLocalTuyaData
from custom_components.localtuya.core import pytuya
from custom_components.localtuya.core.relay_api import RelayCloudApi

_CREATE_TASK = asyncio.create_task
_RUNNING_LOOP = asyncio.get_running_loop

KEY = "gatewaylocalkey1"
A, B, C = "a4c101", "a4c102", "a4c103"
STATES = {A: {"1": True}, B: {"1": False}, C: {"1": True}}
SLEEPS = {"device_sleep_time": 3600}
PLAIN_ONLY = {"plain_child_queries": True, "reply": "nothing"}


@pytest.fixture(autouse=True)
def real_loop(monkeypatch):
    monkeypatch.setattr(asyncio, "create_task", _CREATE_TASK)
    monkeypatch.setattr(asyncio, "get_running_loop", _RUNNING_LOOP)
    monkeypatch.setattr(pytuya, "TIMEOUT_REPLY", 0.3)
    monkeypatch.setattr(pytuya, "TIMEOUT_REPLY_SUBDEVICE", 0.3)
    monkeypatch.setattr(coordinator, "SUBDEVICE_CONNECT_STAGGER", 0.05)


def config(cid, **more):
    return {
        "friendly_name": cid,
        "device_id": f"bf{cid}",
        "host": "127.0.0.1",
        "local_key": KEY,
        "protocol_version": "3.3",
        "enable_debug": False,
        "node_id": cid,
        "entities": [],
        "dps_strings": ["1 (value: True)"],
        **more,
    }


@contextlib.asynccontextmanager
async def running(monkeypatch, hub, relay=True, **configs):
    """The hub connection and its sub-devices, after the round that connects them."""
    connect = functools.partial(pytuya.connect, port=hub.port)
    monkeypatch.setattr(coordinator, "pytuya_connect", connect)
    done = asyncio.Event()
    real_round = coordinator.TuyaDevice._connect_subdevices

    async def round_(self):
        await real_round(self)
        done.set()

    monkeypatch.setattr(coordinator.TuyaDevice, "_connect_subdevices", round_)
    hass = HomeAssistant("")
    data = {"cloud_mode": "relay" if relay else "legacy", "gateways": [], "devices": {}}
    entry = SimpleNamespace(entry_id="e1", data=data, title="t")
    api = SimpleNamespace(device_list={})
    if relay:
        api = RelayCloudApi(Mock(), "https://broker.example.test", [])
    hass.data[DOMAIN] = {"e1": HassLocalTuyaData(api, {}, None)}
    first = config(next(iter(hub.children)))
    gateway = coordinator.TuyaDevice(hass, entry, first, True)
    for cid in hub.children:
        child = coordinator.TuyaDevice(
            hass, entry, config(cid, **configs.get(cid, {}))
        )
        child.gateway = gateway
        child._update_local_key = AsyncMock()
        gateway.sub_devices[cid] = child
    try:
        await gateway.async_connect()
        await asyncio.wait_for(done.wait(), 5)
        yield SimpleNamespace(gateway=gateway, kids=gateway.sub_devices, round=done)
    finally:
        await gateway.close()


def plainly_asked(hub):
    return [r["cid"] for r in hub.sent(DP_QUERY) if "cid" in r]


def nothing_was_set(hub):
    assert hub.sent(CONTROL) == []
    for request in hub.sent(CONTROL_NEW):
        assert set(request["dps"].values()) <= {None}


async def test_a_hub_that_takes_plain_queries_only_is_read(monkeypatch):
    async with LoopbackHub(KEY, children=STATES, **PLAIN_ONLY) as hub:
        async with running(monkeypatch, hub) as ha:
            assert {c: k._status for c, k in ha.kids.items()} == STATES
            assert plainly_asked(hub) == [A, B, C]  # once each, in turn
            assert ha.gateway._interface.dev_type == "type_0d"  # unchanged
            nothing_was_set(hub)


@pytest.mark.parametrize("asleep", [A, B, C])
async def test_a_silent_sub_device_still_connects(monkeypatch, asleep):
    """What 27ab2f1 broke: in relay mode it never connected."""
    async with LoopbackHub(KEY, children=STATES, mute=[asleep], **PLAIN_ONLY) as hub:
        async with running(monkeypatch, hub) as ha:
            assert all(kid.connected for kid in ha.kids.values())
            for kid in ha.kids.values():
                kid._update_local_key.assert_not_awaited()
            assert hub.connections == 1
            assert asleep not in plainly_asked(hub)  # not waited for again
            for cid, kid in ha.kids.items():
                assert kid._status == ({} if cid == asleep else STATES[cid])


@pytest.mark.parametrize("relay", [True, False])
@pytest.mark.parametrize("asleep", [(), (A,), (B,)])
@pytest.mark.parametrize("reply", ["status", "control_new"])
async def test_a_hub_that_answers_by_dp_id_gets_no_plain_query(
    monkeypatch, reply, asleep, relay
):
    async with LoopbackHub(KEY, children=STATES, mute=asleep, reply=reply) as hub:
        async with running(monkeypatch, hub, relay) as ha:
            if relay or reply == "status":  # otherwise not understood, as before
                assert ha.kids[C]._status == STATES[C]
            assert plainly_asked(hub) == []


async def test_one_refusal_on_a_hub_that_answers_by_dp_id(monkeypatch):
    """The hub refuses the first one only; the others prove it takes DP ids."""
    async with LoopbackHub(KEY, children={A: None, **{B: STATES[B]}}) as hub:
        async with running(monkeypatch, hub) as ha:
            assert A in ha.gateway._interface._dp_id_refused
            assert ha.kids[B]._status == STATES[B]
            assert plainly_asked(hub) == []


@pytest.mark.parametrize("on_plain", [None, "hang_up"])
async def test_no_plain_query_while_a_sleeping_one_still_connects(
    monkeypatch, on_plain
):
    """The round that connects them does not wait for one with a sleep time."""
    states = {A: None, B: STATES[B]}
    async with LoopbackHub(
        KEY, children=states, slow={B: 0.15}, on_plain=on_plain
    ) as hub:
        async with running(monkeypatch, hub, **{B: SLEEPS}) as ha:
            assert A in ha.gateway._interface._dp_id_refused
            assert ha.kids[B]._status["1"] == STATES[B]["1"]
            assert plainly_asked(hub) == []
            assert hub.connections == 1


@pytest.mark.parametrize("asleep", [(), (B,)])
async def test_sub_devices_with_a_sleep_time_are_read_too(monkeypatch, asleep):
    async with LoopbackHub(KEY, children=STATES, mute=asleep, **PLAIN_ONLY) as hub:
        async with running(monkeypatch, hub, **{c: SLEEPS for c in STATES}) as ha:
            read = [cid for cid in STATES if cid not in asleep]
            assert plainly_asked(hub) == read
            for cid in read:
                assert ha.kids[cid]._status["1"] == STATES[cid]["1"]


def triggered(gateway):
    """The values of localtuya_device_dp_triggered events, as they come."""
    values = []
    gateway.hass.bus.async_listen(
        "localtuya_device_dp_triggered",
        callback(lambda event: values.append(event.data["value"])),
    )
    return values


@pytest.mark.parametrize("plain_only", [True, False])
async def test_a_button_is_not_pressed_by_a_reconnect(monkeypatch, plain_only):
    """The hub keeps the last press. By DP id it is an event, as it was before."""
    monkeypatch.setattr(coordinator, "reconnect_delay", lambda *a, **k: 0)
    behaviour = PLAIN_ONLY if plain_only else {}
    async with LoopbackHub(KEY, children={A: {"1": "click"}}, **behaviour) as hub:
        async with running(monkeypatch, hub) as ha:
            events = triggered(ha.gateway)
            hub.report(A, {"1": "click"})
            await asyncio.sleep(0.1)
            assert events == ["click"]
            ha.round.clear()
            for writer in list(hub._writers):
                writer.close()
            await asyncio.wait_for(ha.round.wait(), 5)
            await asyncio.sleep(0.1)
            assert ha.kids[A]._status == {"1": "click"}
            assert plainly_asked(hub) == ([A, A] if plain_only else [])
            assert (events == ["click"]) is plain_only
            del events[:]
            hub.report(A, {"1": "click"})
            await asyncio.sleep(0.1)
            assert events == ["click"]


async def test_a_late_answer_to_a_plain_query_is_no_event(monkeypatch):
    states = {A: {"1": "click"}}
    async with LoopbackHub(
        KEY, children=states, reply="nothing", on_plain="ignore"
    ) as hub:
        async with running(monkeypatch, hub) as ha:
            events = triggered(ha.gateway)
            hub.report(A, {"1": "hold"})  # its first value is no event
            hub.report(A, {"1": "hold"})
            await asyncio.sleep(0.1)
            assert events == ["hold"]
            hub.report(A, {"1": "click"}, cmd=DP_QUERY, seqno=1)
            await asyncio.sleep(0.1)
            assert ha.kids[A]._status == {"1": "click"}
            assert events == ["hold"]


async def test_outside_relay_mode_nothing_more_is_asked(monkeypatch):
    """Setup did not ask such a hub plainly first, so nothing is known of it."""
    async with LoopbackHub(KEY, children=STATES, **PLAIN_ONLY) as hub:
        async with running(monkeypatch, hub, relay=False):
            assert plainly_asked(hub) == []


@pytest.mark.parametrize("reply", ["silent", "echo"])
async def test_only_a_refusal_leads_to_a_plain_query(monkeypatch, reply):
    """No answer to a query by DP id is not enough: it may just be asleep."""
    async with LoopbackHub(
        KEY, children=STATES, plain_child_queries=True, reply=reply
    ) as hub:
        async with running(monkeypatch, hub) as ha:
            assert all(kid.connected for kid in ha.kids.values())
            assert plainly_asked(hub) == []


@pytest.mark.parametrize(
    "on_plain, asked", [("ignore", [A]), ("hang_up", [A]), (None, [A, B, C])]
)
async def test_a_hub_with_no_use_for_plain_queries_is_asked_once(
    monkeypatch, on_plain, asked
):
    """Unanswered or hung up: one query. Refused: one each. Never again."""
    monkeypatch.setattr(coordinator, "reconnect_delay", lambda *a, **k: 0)
    async with LoopbackHub(
        KEY, children=STATES, reply="nothing", on_plain=on_plain
    ) as hub:
        async with running(monkeypatch, hub) as ha:
            assert plainly_asked(hub) == asked
            ha.round.clear()
            if on_plain != "hang_up":
                assert hub.connections == 1
                for writer in list(hub._writers):
                    writer.close()
            await asyncio.wait_for(ha.round.wait(), 5)  # connected again
            assert hub.connections == 2
            assert all(kid.connected for kid in ha.kids.values())
            assert plainly_asked(hub) == asked


async def test_the_state_is_read_again_after_a_reconnect(monkeypatch):
    monkeypatch.setattr(coordinator, "reconnect_delay", lambda *a, **k: 0)
    states = {A: {"1": True}, B: {"1": False}}
    async with LoopbackHub(KEY, children=states, **PLAIN_ONLY) as hub:
        async with running(monkeypatch, hub) as ha:
            ha.round.clear()
            states[A]["1"] = False
            for writer in list(hub._writers):
                writer.close()
            await asyncio.wait_for(ha.round.wait(), 5)
            assert ha.kids[A]._status == {"1": False}


async def test_a_write_only_sub_device_is_left_alone(monkeypatch):
    async with LoopbackHub(KEY, children=STATES, **PLAIN_ONLY) as hub:
        write_only = {"manual_dps_strings": "0"}
        async with running(monkeypatch, hub, **{B: write_only}) as ha:
            assert plainly_asked(hub) == [A, C]
            assert ha.kids[C]._status == STATES[C]


async def test_a_report_during_the_plain_query_wins():
    """The reply fills in what is missing; it does not undo a report."""
    async with LoopbackHub(KEY, children={A: {"1": True, "2": 5}}, **PLAIN_ONLY) as hub:
        iface = await pytuya.connect(
            "127.0.0.1", "gw", KEY, 3.3, False, port=hub.port
        )
        try:
            iface.add_dps_to_request(["1", "2"], A)
            await iface.subdevices_query()
            assert await iface.status(cid=A) == {}
            assert iface.may_ask_plainly(A) and not iface.may_ask_plainly(B)
            query = asyncio.create_task(iface.plain_status(A))
            await asyncio.sleep(0)
            iface.dps_cache[A] = {"1": False}
            assert await query == {"1": False, "2": 5}
            assert not iface.may_ask_plainly(A)
        finally:
            await iface.close()


@pytest.mark.parametrize("version", ["3.4", "3.5"])
async def test_later_protocols_never_get_there(monkeypatch, version):
    async with LoopbackHub(KEY, version, children=STATES) as hub:
        iface = await pytuya.connect(
            "127.0.0.1", "gw", KEY, float(version), False, port=hub.port
        )
        try:
            await iface.subdevices_query()
            assert await iface.status(cid=A) == STATES[A]
            assert not iface.may_ask_plainly(A)
        finally:
            await iface.close()
