"""Test for localtuya."""

import json
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import State
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from . import *
from .real_ha import (
    _CREATE_TASK,
    _RUNNING_LOOP,
    C1,
    C2,
    Interface,
    running,
    two_gateways,
)
from custom_components.localtuya.core.pytuya import CMDType, TuyaMessage, TuyaProtocol
from custom_components.localtuya.remote import (
    LocalTuyaRemote,
    DOMAIN as PLATFORM_DOMAIN,
)

STATE_ON = "activated"
CONFIG = {
    DEVICE_NAME: {
        **DEVICE_CONFIG,
        "entities": [
            {
                "entity_category": "None",
                "friendly_name": f"{PLATFORM_DOMAIN} 1",
                "icon": "",
                "id": "1",
                "platform": PLATFORM_DOMAIN,
                "restore_on_reconnect": False,
            }
        ],
    }
}

DPS_STATUS = {
    "201": "",
    "202": "",
}


async def test_lock():
    device = await init(CONFIG, PLATFORM_DOMAIN, LocalTuyaRemote)
    entities: list[LocalTuyaRemote] = get_entites(device)

    assert len(entities) > 0
    entity_1, *_ = entities
    assert type(entity_1) is LocalTuyaRemote

    # device.status_updated(DPS_STATUS)


@pytest.fixture
async def new_hass(tmp_path, monkeypatch):
    """Home Assistant cores sharing one config folder: each call is a restart."""
    # init() of the other tests leaves these replaced.
    monkeypatch.setattr(asyncio, "create_task", _CREATE_TASK)
    monkeypatch.setattr(asyncio, "get_running_loop", _RUNNING_LOOP)
    started = []

    def start():
        started.append(HomeAssistant(str(tmp_path)))
        return started[-1]

    yield start
    for hass in started:
        await hass.async_stop(force=True)


def ir_remote(hass, device_id):
    """An IR remote; `remote.press` is what the user presses when asked to."""
    remote = None

    async def set_dps(dps):
        if json.loads(dps["1"])["control"] == "study" and remote.press:
            report(remote, remote.press)

    device = Mock(hass=hass, set_dps=AsyncMock(side_effect=set_dps))
    config = {**CONFIG[DEVICE_NAME], "device_id": device_id}
    remote = LocalTuyaRemote(device, config, "1")
    remote.entity_id = f"remote.{device_id}"
    remote.press = None
    return remote


def report(remote, code):
    """The blaster reports a code on DP 202."""
    remote._status = {"202": code}
    remote.status_updated()


def codes_file(tmp_path):
    return json.loads((tmp_path / ".storage" / "localtuya_remotes_codes").read_text())


def sent(remote):
    return json.loads(remote._device.set_dps.call_args.args[0]["1"])["key1"]


async def test_remotes_do_not_overwrite_each_others_codes(tmp_path, new_hass):
    # The file as 2026.12.0+woow.3 wrote it.
    (tmp_path / ".storage").mkdir()
    old = {"version": 1, "minor_version": 1, "key": "localtuya_remotes_codes"}
    old["data"] = {"ir1": {"tv": {"power": "OLD"}}}
    (tmp_path / ".storage" / old["key"]).write_text(json.dumps(old))

    hass = new_hass()
    first, second, third = (ir_remote(hass, f"ir{n}") for n in (1, 2, 3))
    # All three have read the file before anyone writes to it.
    for remote in (first, second, third):
        await remote.async_send_command(["power"], device="tv")
        assert sent(remote) == "1OLD"

    await asyncio.gather(
        second.save_new_command("ac", "power", "AC"),
        third.save_new_command("fan", "power", "FAN"),
    )
    await first.save_new_command("tv", "mute", "MUTE")

    assert codes_file(tmp_path) == {
        **old,
        "data": {
            "ir1": {"tv": {"power": "OLD", "mute": "MUTE"}},
            "ir2": {"ac": {"power": "AC"}},
            "ir3": {"fan": {"power": "FAN"}},
        },
    }
    restarted = ir_remote(new_hass(), "ir1")
    for name, command, code in (("tv", "power", "OLD"), ("ac", "power", "AC")):
        await restarted.async_send_command([command], device=name)
        assert sent(restarted) == "1" + code


async def test_delete_keeps_the_other_commands_of_the_name(tmp_path, new_hass):
    hass = new_hass()
    learned_on, other = ir_remote(hass, "ir1"), ir_remote(hass, "ir2")
    await learned_on.save_new_command("tv", "power", "POWER")
    await learned_on.save_new_command("tv", "mute", "MUTE")

    await other.async_delete_command(device="tv", command=["power"])

    await other.async_send_command(["mute"], device="tv")
    assert sent(other) == "1MUTE"
    assert codes_file(tmp_path)["data"] == {"ir1": {"tv": {"mute": "MUTE"}}}


async def test_new_remote_sends_and_learns_without_turn_on(tmp_path, new_hass):
    remote = ir_remote(new_hass(), "ir1")

    assert remote.is_on is True
    await remote.async_send_command(["AAAA"], device="raw_b64")
    assert sent(remote) == "1AAAA"
    remote.press = "CODE"
    await remote.async_learn_command(device="tv", command=["power"], timeout=1)
    assert codes_file(tmp_path)["data"] == {"ir1": {"tv": {"power": "CODE"}}}

    remote.status_restored(State(remote.entity_id, "off"))
    with pytest.raises(ServiceValidationError, match="turned off"):
        await remote.async_send_command(["AAAA"], device="raw_b64")


async def test_learn_ignores_codes_reported_before_it(tmp_path, new_hass):
    remote = ir_remote(new_hass(), "ir1")

    # While idle, or what the blaster still held when HA connected.
    report(remote, "STALE")
    with pytest.raises(ServiceValidationError, match="Failed to learn"):
        await remote.async_learn_command(device="tv", command=["a"], timeout=0.05)
    # After that learn gave up.
    report(remote, "LATE")
    remote.press = "PRESSED"
    await remote.async_learn_command(device="tv", command=["b"], timeout=1)

    assert codes_file(tmp_path)["data"] == {"ir1": {"tv": {"b": "PRESSED"}}}


async def test_a_second_learn_while_one_runs_is_an_error(tmp_path, new_hass):
    remote = ir_remote(new_hass(), "ir1")
    first = asyncio.ensure_future(
        remote.async_learn_command(device="tv", command=["a"], timeout=1)
    )
    while not remote._device.set_dps.called:
        await asyncio.sleep(0.01)

    with pytest.raises(ServiceValidationError, match="already learning"):
        await remote.async_learn_command(device="tv", command=["b"], timeout=1)

    report(remote, "CODE")
    await first
    assert codes_file(tmp_path)["data"] == {"ir1": {"tv": {"a": "CODE"}}}


async def test_the_same_code_twice_is_learned_twice(tmp_path, monkeypatch):
    """From the blaster's frame to the file, in a running Home Assistant, on a
    blaster that is not the last device of the entry."""
    data = two_gateways()
    for dev_id in (C1, C2):
        data["devices"][dev_id]["entities"] = [
            {"platform": "remote", "id": "201", "receive_dp": "202"}
            | {"friendly_name": dev_id, "entity_category": "None"}
        ]
    async with running(tmp_path, monkeypatch, data) as (hass, entry, lan):
        gateway = next(
            session.listener
            for session in lan.sessions
            if "a4c101" in session.listener.sub_devices
        )
        proto = TuyaProtocol("bf00", "0123456789abcdef", 3.5, False, gateway)

        async def press(self, dps, cid=None):
            if cid == "a4c101" and json.loads(dps["201"])["control"] == "study":
                body = {"cid": cid, "dps": {"202": "SAME"}}
                body = json.dumps(body).encode()
                frame = TuyaMessage(0, CMDType.STATUS, 0, body, 0, True, 0x6699, None)
                proto.dispatcher._dispatch(frame)

        monkeypatch.setattr(Interface, "set_dps", press, raising=False)
        ent_reg = er.async_get(hass)
        entity_id = ent_reg.async_get_entity_id("remote", DOMAIN, f"local_{C1}_201")
        for command in ("a", "b"):
            await hass.services.async_call(
                "remote",
                "learn_command",
                {"entity_id": entity_id, "device": "tv", "command": command}
                | {"timeout": 1},
                blocking=True,
            )

        assert codes_file(tmp_path)["data"] == {C1: {"tv": {"a": "SAME", "b": "SAME"}}}
