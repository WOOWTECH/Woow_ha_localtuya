"""Starting the first setup again after its page was reloaded or closed.

Home Assistant keeps such a flow until it restarts: only the dialog's cross ends
it. The flows, their manager and the entries here are Home Assistant's own.
"""

import asyncio
import contextlib

import pytest
from homeassistant.data_entry_flow import UnknownFlow

from custom_components.localtuya import config_flow
from custom_components.localtuya.config_flow import failure_lines
from custom_components.localtuya.coordinator import HassLocalTuyaData

from .real_ha import (
    ACCOUNT1,
    C1,
    C2,
    GW1,
    HOST1,
    KEY1,
    TAG1,
    Interface,
    device,
    running,
    settle,
    two_gateways,
)
from .test_flow_translations import broker_answer

FOUR = {"gateway_id": GW1, "account": ACCOUNT1, "tag": TAG1, "host": HOST1}
OWN_CLOUD = {
    "region": "eu",
    "client_id": "client",
    "client_secret": "secret",
    "user_id": "user",
    "username": "Mine",
    "no_cloud": False,
}


def answer(path, gateway):
    reply = broker_answer(path, gateway)
    reply["children"] = [c for c in reply["children"] if c["id"] in (C1, C2)]
    return reply


@contextlib.asynccontextmanager
async def not_set_up(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, two_gateways(), answer=answer) as (
        hass,
        entry,
        lan,
    ):
        await hass.config_entries.async_remove(entry.entry_id)
        await settle(hass)
        lan.sessions.clear()
        yield hass, hass.config_entries.flow, lan


async def start(flows):
    return await flows.async_init("localtuya", context={"source": "user"})


async def outcome(flows, flow_id):
    """What the dialog shows once the work behind the progress step is over."""
    for _ in range(500):
        step = flows._progress[flow_id].cur_step
        if step["type"] == "progress_done":
            step = await flows.async_configure(flow_id)
        if step["type"] != "progress":
            return step
        await asyncio.sleep(0.01)
    raise AssertionError("the progress step does not end")


async def with_gateway(flows):
    """A new flow that has added the gateway and only has to be finished."""
    form = await start(flows)
    assert form["type"] == "form", form
    step = await flows.async_configure(form["flow_id"], FOUR)
    assert step["type"] == "progress"
    menu = await outcome(flows, form["flow_id"])
    assert menu["step_id"] == "gateway_added", menu
    return menu["flow_id"]


def finish(flows, flow_id):
    return flows.async_configure(flow_id, {"next_step_id": "finish"})


def entries(hass):
    return hass.config_entries.async_entries("localtuya")


async def until(condition):
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it did not happen")


async def test_setup_starts_again_after_the_page_was_reloaded(tmp_path, monkeypatch):
    async with not_set_up(tmp_path, monkeypatch) as (hass, flows, _lan):
        for _ in range(2):
            assert (await start(flows))["step_id"] == "gateway"  # left behind
        done = await finish(flows, await with_gateway(flows))
        assert done["type"] == "create_entry"
        await settle(hass)
        (entry,) = entries(hass)
        assert set(entry.data["devices"]) == {C1, C2}
        assert entry.unique_id == config_flow.RELAY_UNIQUE_ID
        assert flows.async_progress(include_uninitialized=True) == []

        again = await start(flows)
        assert (again["type"], again["reason"]) == ("abort", "relay_already_configured")


async def test_setup_starts_again_while_the_old_one_talks_to_the_gateway(
    tmp_path, monkeypatch
):
    """The old one is not disturbed, and the gateway has one client at a time."""
    async with not_set_up(tmp_path, monkeypatch) as (hass, flows, lan):
        hold = asyncio.Event()

        async def slow(self):
            await hold.wait()

        monkeypatch.setattr(Interface, "subdevices_query", slow)
        old = (await start(flows))["flow_id"]
        await flows.async_configure(old, FOUR)
        await until(lambda: lan.sessions)

        new = (await start(flows))["flow_id"]
        assert (await flows.async_configure(new, FOUR))["type"] == "progress"
        await asyncio.sleep(0.1)
        assert len(lan.sessions) == 1

        hold.set()
        for flow_id in (old, new):
            menu = await outcome(flows, flow_id)
            assert menu["description_placeholders"]["added"] == "2"
        assert not any(s.is_connected for s in lan.sessions)
        assert (await finish(flows, new))["type"] == "create_entry"
        await settle(hass)
        assert len(entries(hass)) == 1


async def test_two_setups_finished_one_after_the_other_make_one_entry(
    tmp_path, monkeypatch
):
    async with not_set_up(tmp_path, monkeypatch) as (hass, flows, _lan):
        first, second = await with_gateway(flows), await with_gateway(flows)
        late = flows._progress[second]
        assert (await finish(flows, first))["type"] == "create_entry"
        await settle(hass)
        (entry,) = entries(hass)
        with pytest.raises(UnknownFlow):
            await finish(flows, second)
        # Even a step that was already on its way does not replace the entry.
        step = await late.async_step_finish()
        assert (step["type"], step["reason"]) == ("abort", "relay_already_configured")
        assert entries(hass) == [entry]


async def test_two_setups_finished_at_the_same_time_make_one_entry(
    tmp_path, monkeypatch
):
    async with not_set_up(tmp_path, monkeypatch) as (hass, flows, _lan):
        ids = [await with_gateway(flows), await with_gateway(flows)]
        results = await asyncio.gather(
            *(finish(flows, i) for i in ids), return_exceptions=True
        )
        await settle(hass)
        created = [
            r for r in results if isinstance(r, dict) and r["type"] == "create_entry"
        ]
        assert len(created) == 1, results
        assert entries(hass) == [created[0]["result"]]


async def test_own_cloud_setup_still_waiting_adds_no_second_entry(
    tmp_path, monkeypatch
):
    asked, reply = asyncio.Event(), asyncio.Event()

    async def cloud(user_input):
        asked.set()
        await reply.wait()
        return None, {}

    monkeypatch.setattr(config_flow, "attempt_cloud_connection", cloud)
    async with not_set_up(tmp_path, monkeypatch) as (hass, flows, _lan):
        old = (await start(flows))["flow_id"]
        form = await flows.async_configure(old, {"advanced": {"legacy_cloud": True}})
        assert form["step_id"] == "legacy_cloud"
        waiting = asyncio.ensure_future(flows.async_configure(old, dict(OWN_CLOUD)))
        await asked.wait()
        await finish(flows, await with_gateway(flows))
        reply.set()
        await asyncio.gather(waiting, return_exceptions=True)
        await settle(hass)
        assert [e.unique_id for e in entries(hass)] == [config_flow.RELAY_UNIQUE_ID]


@pytest.mark.parametrize("nth", [1, 2], ids=["proving the key", "shared session"])
async def test_an_ended_setup_leaves_no_connection_open(tmp_path, monkeypatch, nth):
    async with not_set_up(tmp_path, monkeypatch) as (_hass, flows, lan):

        async def hangs(self):
            if len(lan.sessions) == nth:
                await asyncio.Event().wait()

        monkeypatch.setattr(Interface, "subdevices_query", hangs)
        flow_id = (await start(flows))["flow_id"]
        await flows.async_configure(flow_id, FOUR)
        await until(lambda: len(lan.sessions) == nth)
        await asyncio.sleep(0.05)
        flows.async_abort(flow_id)
        await asyncio.sleep(0.05)
        assert [s.is_connected for s in lan.sessions] == [False] * nth


async def test_an_ended_check_of_a_sub_device_closes_its_own_connection(
    tmp_path, monkeypatch
):
    """Without a shared session each sub-device opens a connection itself."""
    async with not_set_up(tmp_path, monkeypatch) as (_hass, _flows, lan):

        async def hangs(self, cid=None):
            if len(lan.sessions) == 1:
                await asyncio.Event().wait()
            return {}

        monkeypatch.setattr(Interface, "detect_available_dps", hangs)
        cloud = type("Cloud", (), {"device_list": {}})()
        config = device(C1, "a4c101", GW1, KEY1, HOST1, "Hall")
        config = {**config, "protocol_version": "auto", "enable_debug": False}
        check = asyncio.ensure_future(
            config_flow.validate_input(HassLocalTuyaData(cloud, {}), config)
        )
        await until(lambda: lan.sessions)
        check.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(check, 5)
        assert [s.is_connected for s in lan.sessions] == [False]


def failure(name, node=None):
    return {"name": name, "node_id": node, "reason": "silent", "reason_code": "x"}


def test_failed_devices_of_the_same_name_can_be_told_apart():
    fails = {
        "bf01lamp0000000001": failure("Lamp", "a4c101"),
        "bf02lamp0000000002": failure("Lamp ", "a4c102"),
        "bf03fan00000000003": failure("Fan", "a4c103"),
        "bf04plug0000000004": failure("Plug"),
        "bf05plug0000000005": failure("Plug"),
    }
    assert failure_lines(fails, {"node": "節點"}) == [
        "Lamp (節點 a4c101): silent",
        "Lamp (節點 a4c102): silent",
        "Fan: silent",
        "Plug (000004): silent",
        "Plug (000005): silent",
    ]


async def test_the_gateway_summary_marks_failed_devices_of_the_same_name(
    tmp_path, monkeypatch
):
    def same_names(path, gateway):
        reply = answer(path, gateway)
        for child in reply["children"]:
            child["name"] = "Lamp"
        return reply

    async def silent(*args):
        raise config_flow.EmptyDpsList

    monkeypatch.setattr(config_flow, "validate_input", silent)
    async with running(tmp_path, monkeypatch, two_gateways(), answer=same_names) as (
        hass,
        entry,
        _lan,
    ):
        await hass.config_entries.async_remove(entry.entry_id)
        flows = hass.config_entries.flow
        flow_id = (await start(flows))["flow_id"]
        await flows.async_configure(flow_id, FOUR)
        details = (await outcome(flows, flow_id))["description_placeholders"]["details"]
        assert "Lamp (node a4c101): " in details and "Lamp (node a4c102): " in details
