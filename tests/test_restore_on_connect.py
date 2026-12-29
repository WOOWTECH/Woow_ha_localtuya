"""What is written to a device when it connects, on a running Home Assistant.

"Restore on reconnect" writes the state the entity had; a passive entity writes
only a DP the device does not return. Every device handles its own entities, and
an entity with neither option causes no write.
"""

import asyncio
import contextlib
import functools

import pytest
from homeassistant.helpers import entity_registry as er

from . import real_ha
from .loopback_hub import CONTROL, CONTROL_NEW, LoopbackHub
from .real_ha import C1, C2, C3, HOST1, HOST2, KEY1, device, running, two_gateways
from custom_components.localtuya import coordinator
from custom_components.localtuya.const import DOMAIN
from custom_components.localtuya.core import pytuya

LONE, HOST3 = "bf04lone00000000004", "192.0.2.13"
N1, N2, N3 = "a4c101", "a4c102", "a4c103"

PLAIN = {"restore_on_reconnect": False, "is_passive_entity": False}
RESTORE = {"restore_on_reconnect": True, "is_passive_entity": False}
PASSIVE = {"restore_on_reconnect": False, "is_passive_entity": True}


def switch(dp, options, **extra):
    name = f"Switch {dp}"
    return {"id": dp, "platform": "switch", "friendly_name": name, **options, **extra}


def number(dp, options, **extra):
    limits = {"min_value": 160.0, "max_value": 400.0, "step_size": 1.0, "scaling": 0.1}
    return {
        **switch(dp, options),
        "platform": "number",
        "friendly_name": f"Number {dp}",
        **limits,
        **extra,
    }


def home(*entities):
    """Two sub-devices on one gateway, one on another, and a device of its own."""
    data = two_gateways()
    data["devices"][LONE] = device(LONE, None, None, KEY1, HOST3, "Lone")
    for config in data["devices"].values():
        config["entities"] = [dict(entity) for entity in entities]
    return data


async def until(condition, seconds=5.0):
    for _ in range(int(seconds / 0.01)):
        if condition():
            return True
        await asyncio.sleep(0.01)
    return False


class Lan:
    """The devices: which hosts answer, what they hold and what they were told."""

    def __init__(self):
        self.off = set()
        self.initial = {}
        self.writes = []
        self.state = None

    def take(self):
        """The writes since the last call, per node id (None: the lone device)."""
        taken, self.writes = self.writes, []
        found = {}
        for node, dps in taken:
            found.setdefault(node, []).append(dps)
        return found


@contextlib.asynccontextmanager
async def running_lan(tmp_path, monkeypatch, data, initial, off=()):
    lan = Lan()
    lan.off, lan.initial = set(off), initial

    class Interface(real_ha.Interface):
        def __init__(self, state, listener):
            if listener._device_config.host in lan.off:
                raise OSError("no route")
            super().__init__(state, listener)
            if lan.state is None:
                lan.state = state
                for node in state:
                    state[node] = dict(lan.initial)

        async def set_dps(self, dps, cid=None):
            lan.writes.append((cid, dict(dps)))
            self.state[cid].update(dps)
            await asyncio.sleep(0.002)
            told = self.listener.sub_devices[cid] if cid else self.listener
            told.status_updated(dict(dps))

    monkeypatch.setattr(real_ha, "Interface", Interface)
    monkeypatch.setattr(coordinator, "reconnect_delay", lambda *a, **k: 0.01)
    monkeypatch.setattr(coordinator, "CONNECT_RETRY_DELAY", 0)
    monkeypatch.setattr(coordinator, "TIMEOUT_CONNECT", 0.05)
    async with running(tmp_path, monkeypatch, data) as (hass, entry, _):
        await asyncio.sleep(0.1)
        yield hass, entry, lan


def devices_of(hass, entry):
    return hass.data[DOMAIN][entry.entry_id].devices


async def all_connected(hass, entry):
    devices = devices_of(hass, entry)
    assert await until(lambda: all(dev.connected for dev in devices.values()))
    await hass.async_block_till_done()
    await asyncio.sleep(0.15)


async def drop(hass, entry, *hosts):
    """The connection to these hosts breaks, and they are back at once."""
    devices = devices_of(hass, entry)
    for host in hosts:
        devices[host]._interface.is_connected = False
        devices[host].disconnected("lost")
    await all_connected(hass, entry)


async def test_without_the_options_nothing_is_written(tmp_path, monkeypatch):
    data = home(switch("1", PLAIN), switch("2", PLAIN), number("3", PLAIN))
    async with running_lan(
        tmp_path, monkeypatch, data, {"1": True, "3": 250}, off={HOST2}
    ) as (hass, entry, lan):
        lan.off.clear()
        await all_connected(hass, entry)
        await drop(hass, entry, HOST1, HOST2, HOST3)
        for state in lan.state.values():
            state.clear()
        lan.off = {HOST1}
        devices_of(hass, entry)[HOST1]._interface.is_connected = False
        devices_of(hass, entry)[HOST1].disconnected("lost")
        await asyncio.sleep(0.2)  # long enough to be shown unavailable
        lan.off.clear()
        await all_connected(hass, entry)
        devices_of(hass, entry)[f"{HOST1}_{N1}"].disconnected("off")
        await all_connected(hass, entry)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await all_connected(hass, entry)
        assert lan.take() == {}


async def test_each_device_gets_its_own_state_back(tmp_path, monkeypatch):
    """All of them were reset; every switch of a device is restored, not just one."""
    data = home(switch("1", RESTORE), switch("2", RESTORE), number("3", RESTORE))
    before = {"1": True, "2": True, "3": 250}
    written = [{"3": 250}, {"1": True}, {"2": True}]
    async with running_lan(tmp_path, monkeypatch, data, before) as (hass, entry, lan):
        await all_connected(hass, entry)
        assert lan.take() == {}  # Home Assistant has no state yet

        for host, nodes in ((HOST1, (N1, N2)), (HOST2, (N3,)), (HOST3, (None,))):
            for node in nodes:
                lan.state[node].update({"1": False, "2": False, "3": 160})
            await drop(hass, entry, host)
            taken = lan.take()
            assert set(taken) == set(nodes), host
            for writes in taken.values():
                assert sorted(writes, key=str) == sorted(written, key=str)
            assert all(lan.state[node] == before for node in nodes)


async def test_one_sub_device_coming_back(tmp_path, monkeypatch):
    data = home(switch("1", RESTORE))
    async with running_lan(tmp_path, monkeypatch, data, {"1": True}) as (
        hass,
        entry,
        lan,
    ):
        await all_connected(hass, entry)
        lan.state[N1]["1"] = False
        devices_of(hass, entry)[f"{HOST1}_{N1}"].disconnected("off")
        await all_connected(hass, entry)
        assert lan.take() == {N1: [{"1": True}]}


async def test_a_late_device_does_not_write_to_the_others(tmp_path, monkeypatch):
    data = home(switch("1", RESTORE))
    async with running_lan(
        tmp_path, monkeypatch, data, {"1": True}, off={HOST2, HOST3}
    ) as (hass, entry, lan):
        lan.off.clear()
        await all_connected(hass, entry)
        assert lan.take() == {}
        # Home Assistant restarts while the second gateway is away.
        lan.off = {HOST2}
        assert await hass.config_entries.async_reload(entry.entry_id)
        await asyncio.sleep(0.2)
        assert lan.take() == {N1: [{"1": True}], N2: [{"1": True}], None: [{"1": True}]}
        lan.off.clear()
        await all_connected(hass, entry)
        assert lan.take() == {N3: [{"1": True}]}


async def test_passive_writes_only_what_the_device_did_not_return(
    tmp_path, monkeypatch
):
    """DP 1 and 3 are returned, 2 and 4 are not: these get a value to start from."""
    data = home(
        switch("1", PASSIVE),
        switch("2", PASSIVE),
        number("3", PASSIVE),
        number("4", PASSIVE),
    )
    initial = {"1": True, "3": 250}
    async with running_lan(tmp_path, monkeypatch, data, initial) as (hass, entry, lan):
        await all_connected(hass, entry)
        taken = lan.take()
        assert set(taken) == {N1, N2, N3, None}
        for writes in taken.values():
            assert sorted(writes, key=str) == [{"2": False}, {"4": 160}]

        await drop(hass, entry, HOST1, HOST2, HOST3)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await all_connected(hass, entry)
        assert lan.take() == {}  # the devices return all of them now


async def test_passive_after_the_device_lost_its_values(tmp_path, monkeypatch):
    data = home(switch("1", PASSIVE), switch("2", PASSIVE))
    async with running_lan(tmp_path, monkeypatch, data, {"1": True, "2": True}) as (
        hass,
        entry,
        lan,
    ):
        await all_connected(hass, entry)
        lan.state[N1].clear()
        with monkeypatch.context() as patch:
            patch.setattr(coordinator, "TIMEOUT_CONNECT", 60)
            await drop(hass, entry, HOST1)
        assert lan.take() == {}  # too short to have lost sight of the state

        lan.off = {HOST1}
        devices_of(hass, entry)[HOST1]._interface.is_connected = False
        devices_of(hass, entry)[HOST1].disconnected("lost")
        await asyncio.sleep(0.2)
        lan.off.clear()
        await all_connected(hass, entry)
        taken = lan.take()
        assert set(taken) == {N1}
        assert sorted(taken[N1], key=str) == [{"1": True}, {"2": True}]


async def test_a_disabled_entity_writes_nothing(tmp_path, monkeypatch):
    data = home(switch("1", PASSIVE), switch("2", PASSIVE))
    async with running_lan(tmp_path, monkeypatch, data, {"1": True, "2": True}) as (
        hass,
        entry,
        lan,
    ):
        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id("switch", DOMAIN, f"local_{C1}_1")
        registry.async_update_entity(
            entity_id, disabled_by=er.RegistryEntryDisabler.USER
        )
        lan.state[N1].clear()
        assert await hass.config_entries.async_reload(entry.entry_id)
        await all_connected(hass, entry)
        assert lan.take() == {N1: [{"2": True}]}


async def test_a_command_given_to_a_sleeping_device_is_kept(tmp_path, monkeypatch):
    data = home(switch("1", RESTORE))
    for config in data["devices"].values():
        config["device_sleep_time"] = 3600
    async with running_lan(tmp_path, monkeypatch, data, {"1": False}) as (
        hass,
        entry,
        lan,
    ):
        await all_connected(hass, entry)
        lan.take()
        lan.off = {HOST3}
        lone = devices_of(hass, entry)[HOST3]
        lone._interface.is_connected = False
        lone.disconnected("asleep")
        await lone.set_dp(True, "1")
        lan.off.clear()
        await all_connected(hass, entry)
        assert lan.take() == {None: [{"1": True}]}

        # Shown as "on" until the device is reached; that text is not sent to it.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await all_connected(hass, entry)
        assert lan.take()[None] == [{"1": True}]


@pytest.mark.parametrize(
    ("stored", "written"),
    [
        (25.0, 250),  # stored scaled, by earlier releases
        (250, 250),
        ("unknown", None),
    ],
)
async def test_a_scaled_number_is_restored_in_the_units_of_the_device(
    tmp_path, monkeypatch, stored, written
):
    data = home(number("3", RESTORE))
    async with running_lan(tmp_path, monkeypatch, data, {"3": 160}) as (
        hass,
        entry,
        lan,
    ):
        await all_connected(hass, entry)
        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id("number", DOMAIN, f"local_{C1}_3")
        assert hass.states.get(entity_id).state == "16.0"
        assert hass.states.get(entity_id).attributes["raw_state"] == 160

        # HA keeps the state shown when the entity is unloaded.
        hass.states.async_set(entity_id, "25.0", {"raw_state": stored})
        assert await hass.config_entries.async_unload(entry.entry_id)
        lan.take()
        await hass.config_entries.async_setup(entry.entry_id)
        await all_connected(hass, entry)
        assert lan.take().get(N1) == (None if written is None else [{"3": written}])
        # Again and again the same value, not a tenth of it every time.
        for _ in range(2):
            assert await hass.config_entries.async_reload(entry.entry_id)
            await all_connected(hass, entry)
        assert lan.take()[N1] == [{"3": written or 160}] * 2


async def test_defaults_are_values_the_device_takes(tmp_path, monkeypatch):
    options = {"slow": "Slow speed", "fast": "Fast speed"}
    select = {**switch("5", PASSIVE), "platform": "select"}
    data = home(
        switch("1", PASSIVE, dps_default_value="True"),
        switch("2", PASSIVE, dps_default_value="False"),
        number("3", PASSIVE, dps_default_value="200"),
        {**select, "select_options": options},
        {**select, "id": "6", "select_options": {}},
    )
    async with running_lan(tmp_path, monkeypatch, data, {}) as (hass, entry, lan):
        await all_connected(hass, entry)  # the empty list of options is no obstacle
        writes = lan.take()[N1]
        assert sorted(writes, key=str) == [
            {"1": True},
            {"2": False},
            {"3": 200},
            {"5": "slow"},
        ]
        assert type(next(w["3"] for w in writes if "3" in w)) is int


@pytest.mark.parametrize("version", ["3.3", "3.4", "3.5"])
async def test_over_the_real_protocol(tmp_path, monkeypatch, version):
    """A gateway on the loopback address, reached only after the start."""
    data = home(switch("1", PASSIVE), switch("2", PASSIVE), switch("3", PLAIN))
    del data["devices"][C3], data["devices"][LONE]
    for config in data["devices"].values():
        config["protocol_version"] = version
    children = {N1: {"1": True, "3": True}, N2: {"1": False, "3": True}}
    async with LoopbackHub(KEY1, version, children, plain_child_queries=True) as hub:
        connect = functools.partial(pytuya.connect, port=hub.port)

        async def to_the_hub(host, *args):
            return await connect("127.0.0.1", *args)

        async with running_lan(tmp_path, monkeypatch, data, {}, off={HOST1}) as (
            hass,
            entry,
            _,
        ):
            monkeypatch.setattr(coordinator, "pytuya_connect", to_the_hub)

            def writes():
                return sorted(
                    (body["cid"], dp, value)
                    for command in (CONTROL, CONTROL_NEW)
                    for request in hub.sent(command)
                    for body in [request.get("data", request)]
                    for dp, value in body["dps"].items()
                    if value is not None  # a query by DP id
                )

            expected = [(N1, "2", False), (N2, "2", False)]
            assert await until(lambda: writes() == expected), hub.received
            await asyncio.sleep(0.3)
            assert writes() == expected
