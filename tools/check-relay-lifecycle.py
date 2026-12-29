"""Exercise real HA entry/entity lifecycle with an offline broker and simulated LAN.

Run with the repository's HA test environment. Only temporary configuration is
created; no live HA instance, Tuya account, or physical device is contacted.
"""

import asyncio
import copy
import inspect
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import AsyncMock, patch

import aiohttp

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from homeassistant import bootstrap, loader
from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from custom_components import localtuya
from custom_components.localtuya import coordinator, relay_support
from custom_components.localtuya.config_flow import ENTRIES_VERSION
from custom_components.localtuya.core.relay_api import RelayCloudApi, RelayError


class SimulatedDiscovery:
    def __init__(self, callback):
        self.devices = {}

    async def start(self):
        pass

    def close(self):
        pass


class SimulatedLAN:
    def __init__(self):
        self.states = {"node1": {"1": False}, "node2": {"1": False}}
        self.sessions = []
        self.commands = []

    async def connect(self, host, device_id, key, version, debug, listener):
        assert host == "192.0.2.10" and key == "fixturekey123456"
        interface = SimulatedInterface(self, listener)
        self.sessions.append(interface)
        return interface


class SimulatedInterface:
    version = 3.5

    def __init__(self, lan, listener):
        self.lan, self.listener = lan, listener
        self.is_connected = True
        self.dispatched_dps = {}

    def enable_debug(self, *args):
        pass

    def add_dps_to_request(self, *args):
        pass

    def keep_alive(self, *args):
        pass

    async def gateway_beat(self, caps):
        pass

    async def status(self, cid=None):
        return dict(self.lan.states.get(cid, {}))

    async def set_dps(self, values, cid=None):
        assert cid in self.lan.states
        values = {str(k): v for k, v in values.items()}
        self.dispatched_dps = values
        self.lan.commands.append((cid, values))
        self.lan.states[cid].update(values)
        self.listener.sub_devices[cid].status_updated(dict(self.lan.states[cid]))

    async def close(self):
        self.is_connected = False


def entry_data():
    gateway = "fixturegateway0001"
    devices = {}
    for number in (1, 2):
        device_id = f"fixturechild0000{number}"
        devices[device_id] = {
            "device_id": device_id,
            "gateway_id": gateway,
            "node_id": f"node{number}",
            "host": "192.0.2.10",
            "local_key": "fixturekey123456",
            "protocol_version": "3.5",
            "friendly_name": f"Lifecycle switch {number}",
            "entities": [{"id": "1", "platform": "switch", "friendly_name": None}],
        }
    return {
        "cloud_mode": "relay",
        "relay_url": "https://broker.example.test",
        "gateways": [
            {
                "gateway_id": gateway,
                "account": "fixture@example.test",
                "tag": "RevokedTag1234",
                "host": "192.0.2.10",
            }
        ],
        "devices": devices,
    }


async def settle(hass):
    for _ in range(3):
        await hass.async_block_till_done()
        await asyncio.sleep(0.01)


def assert_linked_to_gateway(hass, entry):
    """The gateway has a device of its own and both children hang off it."""
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    (gateway,) = [d for d in devices if not d.via_device_id]
    assert ("localtuya", "local_fixturegateway0001") in gateway.identifiers, gateway
    linked = [d.via_device_id for d in devices if d is not gateway]
    assert linked == [gateway.id, gateway.id], devices


async def rename_entities(hass, entity_ids):
    """Rename as a user does in the UI: HA core removes and re-adds each entity."""
    registry = er.async_get(hass)
    renamed = []
    for entity_id in entity_ids:
        new_id = f"{entity_id}_renamed"
        registry.async_update_entity(entity_id, new_entity_id=new_id)
        await settle(hass)
        state = hass.states.get(new_id)
        assert state is not None, f"{new_id} vanished after the rename"
        assert state.state == "off", f"{new_id} is {state.state} after the rename"
        renamed.append(new_id)
    return renamed


async def run(config_dir, *, restarting=False):
    lan = SimulatedLAN()
    broker_calls = []

    async def offline_broker(self, path, gateway):
        broker_calls.append(path)
        raise RelayError("verification_failed", 403)

    hass = HomeAssistant(str(config_dir))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    # Use an isolated HTTP session so the harness never starts HA's system-wide
    # network discovery stack. All broker requests are rejected at _post below.
    session = aiohttp.ClientSession()
    with (
        patch.object(localtuya, "TuyaDiscovery", SimulatedDiscovery),
        patch.object(coordinator, "pytuya_connect", lan.connect),
        patch.object(relay_support, "async_get_clientsession", lambda hass: session),
        patch.object(RelayCloudApi, "_post", offline_broker),
    ):
        try:
            await bootstrap.async_load_base_functionality(hass)
            assert await async_setup_component(hass, "homeassistant", {})
            await hass.async_start()
            if restarting:
                entries = hass.config_entries.async_entries("localtuya")
                assert len(entries) == 1, "The config entry must survive shutdown"
                entry = entries[0]
                assert (
                    dict(entry.data) == entry_data()
                ), "Stored keys and gateway settings must survive restart"
                assert await hass.config_entries.async_setup(entry.entry_id)
            else:
                # HA 2025.1 has no subentries; newer versions require the field.
                extra = (
                    {"subentries_data": []}
                    if "subentries_data" in inspect.signature(ConfigEntry).parameters
                    else {}
                )
                entry = ConfigEntry(
                    domain="localtuya",
                    title="Offline lifecycle check",
                    version=ENTRIES_VERSION,
                    minor_version=1,
                    data=entry_data(),
                    options={},
                    source="user",
                    unique_id="offline-lifecycle",
                    discovery_keys={},
                    **extra,
                )
                await hass.config_entries.async_add(entry)
            await settle(hass)
            assert entry.state is ConfigEntryState.LOADED, entry.state
            switches = sorted(hass.states.async_entity_ids("switch"))
            assert len(switches) == 2, switches
            assert all(hass.states.get(e).state == "off" for e in switches)
            assert_linked_to_gateway(hass, entry)
            if not restarting:
                switches = await rename_entities(hass, switches)
                assert_linked_to_gateway(hass, entry)
            assert broker_calls == [], "Startup must use stored keys"
            assert len(lan.sessions) == 1, "Children must share one gateway connection"
            initial_data = copy.deepcopy(dict(entry.data))
            runtime = hass.data["localtuya"][entry.entry_id]
            # An explicit failed refresh must not remove stored keys or block LAN control.
            assert await runtime.relay.refresh("fixturegateway0001") is None
            assert len(broker_calls) == 1
            assert dict(entry.data) == initial_data
            for entity_id in switches:
                await hass.services.async_call(
                    "switch", "turn_on", {"entity_id": entity_id}, blocking=True
                )
            await settle(hass)
            assert all(hass.states.get(e).state == "on" for e in switches)
            assert {cid for cid, _ in lan.commands} == {"node1", "node2"}
            assert len(broker_calls) == 1
            assert await hass.config_entries.async_reload(entry.entry_id)
            await settle(hass)
            assert entry.state is ConfigEntryState.LOADED
            assert sorted(hass.states.async_entity_ids("switch")) == switches
            assert all(hass.states.get(e).state == "on" for e in switches)
            assert not lan.sessions[0].is_connected
            assert len(lan.sessions) == 2
            assert len(broker_calls) == 1, "Reload must use stored keys"
            for entity_id in switches:
                await hass.services.async_call(
                    "switch", "turn_off", {"entity_id": entity_id}, blocking=True
                )
            await settle(hass)
            assert all(hass.states.get(e).state == "off" for e in switches)
            assert await hass.config_entries.async_unload(entry.entry_id)
            await settle(hass)
            assert entry.entry_id not in hass.data["localtuya"]
            assert all(not s.is_connected for s in lan.sessions)

            assert await hass.config_entries.async_setup(entry.entry_id)
            await settle(hass)
            runtime = hass.data["localtuya"][entry.entry_id]
            with patch.object(
                hass.config_entries,
                "async_unload_platforms",
                AsyncMock(return_value=False),
            ):
                assert not await hass.config_entries.async_unload(
                    entry.entry_id
                ), "Failed platform unload must not report success"
            # Recent HA versions report FAILED_UNLOAD; older ones keep LOADED.
            assert entry.state in (
                ConfigEntryState.LOADED,
                ConfigEntryState.FAILED_UNLOAD,
            )
            assert hass.data["localtuya"][entry.entry_id] is runtime
            assert lan.sessions[-1].is_connected
            print(
                json.dumps(
                    {
                        "result": "passed",
                        "phase": "restart" if restarting else "initial",
                        "real_ha_lifecycle": True,
                        "simulated_devices": 2,
                        "startup_broker_calls": 0,
                        "linked_to_gateway_device": True,
                        "renamed_entities_survive": True,
                        "revoked_tag_preserves_keys": True,
                        "control_after_rejection": True,
                        "reload_preserves_entity_ids": True,
                        "reload_broker_calls": 0,
                        "failed_unload_preserves_runtime": True,
                        "unload_closes_sessions": True,
                        "physical_device_io": False,
                    }
                )
            )
            return switches
        finally:
            await hass.async_stop()
            await session.close()
            assert all(
                not s.is_connected for s in lan.sessions
            ), "Shutdown must close preserved sessions"


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    with tempfile.TemporaryDirectory(prefix="localtuya-offline-") as tmp:
        config_dir = Path(tmp)
        (config_dir / "custom_components").mkdir()
        (config_dir / "custom_components/localtuya").symlink_to(
            REPO / "custom_components/localtuya"
        )
        resource_path = os.environ.get("LOCALTUYA_TEST_RESOURCE_REPORT")
        resource = {
            "pid": os.getpid(),
            "config_dir": tmp,
            "new_environment": False,
            "finished": False,
        }
        if resource_path:
            Path(resource_path).write_text(json.dumps(resource, indent=2) + "\n")
        try:
            initial_ids = asyncio.run(run(config_dir))
            restarted_ids = asyncio.run(run(config_dir, restarting=True))
            assert (
                restarted_ids == initial_ids
            ), "Entity identifiers must survive a fresh HA instance"
        finally:
            if resource_path:
                resource["finished"] = True
                resource["cleanup"] = "TemporaryDirectory removes configuration on exit"
                Path(resource_path).write_text(json.dumps(resource, indent=2) + "\n")
