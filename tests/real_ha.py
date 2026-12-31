"""A real Home Assistant core running this integration, for flow and registry tests.

The LAN, UDP discovery and the broker's HTTP request are stand-ins; the config
entry, the options flow manager, the registries and translations are HA's own.
"""

import asyncio
import contextlib
import copy
import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from homeassistant import bootstrap, loader
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components import localtuya
from custom_components.localtuya import config_flow, coordinator, relay_support
from custom_components.localtuya.config_flow import ENTRIES_VERSION
from custom_components.localtuya.const import DOMAIN
from custom_components.localtuya.core.relay_api import RelayCloudApi, RelayError

# The shared test harness replaces these once a test calls init().
_CREATE_TASK = asyncio.create_task
_RUNNING_LOOP = asyncio.get_running_loop

REPO = Path(__file__).resolve().parents[1]
LOCALTUYA_DIR = REPO / "custom_components" / "localtuya"

GW1, GW2 = "bf00gateway000000001", "bf00gateway000000002"
KEY1, KEY2 = "gatewaylocalkey1", "gatewaylocalkey2"
TAG1, TAG2 = "7Kq9mP2xLd4Z", "Zx3Vb8NcQw1T"
ACCOUNT1, ACCOUNT2 = "first@example.com", "second@example.com"
HOST1, HOST2 = "192.0.2.11", "192.0.2.12"
C1, C2, C3 = "bf01bulb000000001", "bf02sw00000000002", "bf03sw00000000003"


class Interface:
    """One LAN connection; `state` is {node id: {dp: value}}."""

    version = 3.5
    # A negotiated session key differs from the device key (probe_gateway).
    local_key, real_local_key = b"session", b"device"

    def __init__(self, state, listener):
        self.state, self.listener = state, listener
        self.is_connected = True
        self.dispatched_dps = {}

    def enable_debug(self, *args):
        pass

    def add_dps_to_request(self, *args):
        pass

    def keep_alive(self, *args):
        pass

    async def heartbeat(self):
        pass

    async def subdevices_query(self):
        return None

    async def gateway_beat(self, caps):
        pass

    async def status(self, cid=None):
        return dict(self.state.get(cid, {}))

    async def detect_available_dps(self, cid=None):
        return dict(self.state.get(cid, {}))

    async def update_dps(self, dps=None, cid=None):
        pass

    async def close(self):
        self.is_connected = False


class Discovery:
    seed: dict = {}

    def __init__(self, callback):
        self.devices = dict(Discovery.seed)

    async def start(self):
        pass

    def close(self):
        pass


def device(dev_id, node, gateway, key, host, name):
    config = {
        "device_id": dev_id,
        "node_id": node,
        "host": host,
        "local_key": key,
        "protocol_version": "3.5",
        "friendly_name": name,
        "dps_strings": ["1 ( value: False )"],
        "entities": [{"id": "1", "platform": "switch", "friendly_name": None}],
    }
    if gateway:
        config["gateway_id"] = gateway
    return config


def gateway_record(gw_id, account, tag, host):
    return {"gateway_id": gw_id, "account": account, "tag": tag, "host": host}


def two_gateways():
    """Two sub-devices on the first gateway, one on the second."""
    return {
        "cloud_mode": "relay",
        "relay_url": "https://broker.example.test",
        "no_cloud": False,
        "gateways": [
            gateway_record(GW1, ACCOUNT1, TAG1, HOST1),
            gateway_record(GW2, ACCOUNT2, TAG2, HOST2),
        ],
        "devices": {
            C1: device(C1, "a4c101", GW1, KEY1, HOST1, "Hall"),
            C2: device(C2, "a4c102", GW1, KEY1, HOST1, "Stairs"),
            C3: device(C3, "a4c103", GW2, KEY2, HOST2, "Bedroom"),
        },
    }


async def settle(hass):
    for _ in range(3):
        await hass.async_block_till_done()
        await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def running(tmp_path, monkeypatch, data, *, language="en", answer=None):
    """Yield (hass, entry, lan) with the entry loaded.

    `answer(path, gateway)` is the broker's reply; by default it refuses.
    """
    monkeypatch.setattr(asyncio, "create_task", _CREATE_TASK)
    monkeypatch.setattr(asyncio, "get_running_loop", _RUNNING_LOOP)
    lan = SimpleNamespace(state={}, sessions=[], asked=[])
    for config in data["devices"].values():
        # A gateway that is a device of its own has no node id.
        lan.state[config.get("node_id")] = {"1": False}

    async def connect(host, dev_id, key, version, debug, listener=None):
        lan.sessions.append(Interface(lan.state, listener))
        lan.asked.append((host, version))
        return lan.sessions[-1]

    async def post(self, path, gateway):
        if answer is None:
            raise RelayError("verification_failed", 403)
        return answer(path, gateway)

    monkeypatch.setattr(localtuya, "TuyaDiscovery", Discovery)
    monkeypatch.setattr(coordinator, "pytuya_connect", connect)
    monkeypatch.setattr(localtuya.config_flow.pytuya, "connect", connect)
    monkeypatch.setattr(relay_support, "async_get_clientsession", lambda h: Mock())
    monkeypatch.setattr(RelayCloudApi, "_post", post)
    # No browser to wait for; test_progress_dialog.py puts the real value back.
    monkeypatch.setattr(config_flow, "PROGRESS_MIN_SECONDS", 0)

    (tmp_path / "custom_components").mkdir()
    (tmp_path / "custom_components" / DOMAIN).symlink_to(
        REPO / "custom_components" / DOMAIN
    )
    hass = HomeAssistant(str(tmp_path))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    try:
        await bootstrap.async_load_base_functionality(hass)
        assert await async_setup_component(hass, "homeassistant", {})
        await hass.async_start()
        hass.config.language = language
        # HA 2025.1 has no subentries; newer versions require the field.
        extra = (
            {"subentries_data": []}
            if "subentries_data" in inspect.signature(ConfigEntry).parameters
            else {}
        )
        entry = ConfigEntry(
            domain=DOMAIN,
            title="woowtech home",
            version=ENTRIES_VERSION,
            minor_version=1,
            data=copy.deepcopy(data),
            options={},
            source="user",
            unique_id="relay",
            discovery_keys={},
            **extra,
        )
        await hass.config_entries.async_add(entry)
        await settle(hass)
        yield hass, entry, lan
    finally:
        await hass.async_stop()


async def options_flow(hass, entry, step):
    """Open the integration's options and pick `step` from the menu."""
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    assert step in menu["menu_options"], menu["menu_options"]
    return await hass.config_entries.options.async_configure(
        menu["flow_id"], {"next_step_id": step}
    )


async def submit(hass, form, user_input):
    return await hass.config_entries.options.async_configure(
        form["flow_id"], user_input
    )
