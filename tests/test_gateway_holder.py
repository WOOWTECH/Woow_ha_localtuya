"""Which child's config holds a hub's shared connection.

On a Zemismart M1, a battery temperature sensor ended up lending its config
to the hub connection after a reload, and the connection dropped every one
to two minutes; a mains-powered switch holding it was stable.
"""

import inspect

import pytest
from homeassistant.config_entries import ConfigEntry, ConfigEntryDisabler

from custom_components.localtuya import (
    config_flow,
    device_setup_order,
    gateway_config_from_subdevice,
)

from .real_ha import (
    C1,
    C2,
    C3,
    GW1,
    HOST1,
    HOST2,
    Discovery,
    options_flow,
    running,
    settle,
    two_gateways,
)

HOST = "192.168.1.50"


def _child(name, **extra):
    return {"friendly_name": name, "host": HOST, "node_id": name, "protocol_version": "3.5", **extra}


def test_mains_powered_child_holds_the_connection():
    devices = {
        "sensor": _child("sensor", device_sleep_time=1800),
        "ir": _child("ir", manual_dps_strings="0"),
        "wifi_plug": {"friendly_name": "plug", "host": "192.168.1.10"},
        "light": _child("light"),
    }

    order = [dev_id for dev_id, _ in sorted(devices.items(), key=device_setup_order)]

    assert order[0] == "wifi_plug"  # parents still come first
    assert order[1] == "light"  # first sub-device of the hub = connection holder
    assert set(order[2:]) == {"sensor", "ir"}


def test_gateway_config_drops_the_donor_quirks():
    donor = _child("sensor", device_sleep_time=1800, manual_dps_strings="0,4")

    cfg = gateway_config_from_subdevice(donor, None)

    assert cfg["device_sleep_time"] == 0
    assert cfg["manual_dps_strings"] == "4"
    # The donor's own config is untouched.
    assert donor["device_sleep_time"] == 1800
    assert donor["manual_dps_strings"] == "0,4"


@pytest.mark.parametrize(
    "known, version",
    [("broadcast", 3.4), ("sibling", 3.1), ("nothing", 3.3)],
)
async def test_a_stored_auto_does_not_stop_the_gateway(
    tmp_path, monkeypatch, known, version
):
    """Earlier releases stored it; float("auto") failed at every attempt."""
    announced = {GW1: {"ip": HOST1, "gwId": GW1, "version": "3.4"}}
    if known == "broadcast":
        monkeypatch.setattr(Discovery, "seed", announced)
    data = two_gateways()
    del data["devices"][C3]
    data["devices"][C1]["protocol_version"] = "auto"
    data["devices"][C2]["protocol_version"] = "3.1" if known == "sibling" else "auto"
    async with running(tmp_path, monkeypatch, data) as (hass, entry, lan):
        gateway = hass.data["localtuya"][entry.entry_id].devices[HOST1]
        assert gateway.connected
        assert lan.asked == [(HOST1, version)]
        assert entry.data["devices"][C1]["protocol_version"] == "auto"

        # An announcement that comes later counts at the next attempt.
        hass.data["localtuya"]["discovery"].devices = announced
        await gateway.abort_connect()
        await gateway.async_connect()
        assert gateway.connected
        assert lan.asked[1:] == [(HOST1, 3.4)]


async def test_a_wifi_device_stored_with_auto_connects(tmp_path, monkeypatch):
    data = two_gateways()
    wifi = data["devices"][C3]
    del wifi["node_id"], wifi["gateway_id"]
    wifi["protocol_version"] = "auto"
    data["devices"] = {C3: wifi}
    async with running(tmp_path, monkeypatch, data) as (hass, entry, lan):
        assert hass.data["localtuya"][entry.entry_id].devices[HOST2].connected
        assert lan.asked == [(HOST2, 3.3)]
        assert entry.data["devices"][C3]["protocol_version"] == "auto"


async def test_an_entry_without_devices_does_not_stop_adding_one(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, _lan):
        extra = (
            {"subentries_data": []}
            if "subentries_data" in inspect.signature(ConfigEntry).parameters
            else {}
        )
        other = ConfigEntry(
            domain="localtuya",
            title="other",
            version=entry.version,
            minor_version=1,
            data={},
            options={},
            source="user",
            unique_id="other",
            discovery_keys={},
            disabled_by=ConfigEntryDisabler.USER,
            **extra,
        )
        await hass.config_entries.async_add(other)
        await settle(hass)
        form = await options_flow(hass, entry, "add_device")
        assert form["step_id"] == "add_device", form
        runtime = hass.data["localtuya"][entry.entry_id]
        added = await config_flow.setup_localtuya_devices(hass, runtime, {}, {})
        assert added == ({}, {})
