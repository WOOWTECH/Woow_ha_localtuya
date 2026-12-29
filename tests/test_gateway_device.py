"""Relay mode: every gateway is a device, and its sub-devices sit under it."""

import json
import logging
import sys

from homeassistant.helpers import device_registry as dr, entity_registry as er

from .real_ha import (
    ACCOUNT1,
    C1,
    C2,
    C3,
    GW1,
    GW2,
    HOST1,
    HOST2,
    KEY1,
    TAG1,
    device,
    options_flow,
    running,
    settle,
    submit,
    two_gateways,
)
from custom_components import localtuya
from custom_components.localtuya import diagnostics
from custom_components.localtuya.const import DOMAIN


def devices_of(hass, entry):
    """{Tuya id: device} of the entry."""
    return {
        next(iter(dev.identifiers))[1].removeprefix("local_"): dev
        for dev in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    }


def parents(hass, entry):
    """{Tuya id: Tuya id of the device it is shown under, or None}."""
    devices = devices_of(hass, entry)
    by_id = {dev.id: tuya_id for tuya_id, dev in devices.items()}
    return {
        tuya_id: by_id.get(dev.via_device_id) for tuya_id, dev in devices.items()
    }


def entities_of(hass, entry):
    """{unique id: (entity id, registry id, device id)}."""
    return {
        ent.unique_id: (ent.entity_id, ent.id, ent.device_id)
        for ent in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


EXPECTED = {GW1: None, GW2: None, C1: GW1, C2: GW1, C3: GW2}


async def test_each_gateway_is_a_device_above_its_sub_devices(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, lan):
        assert parents(hass, entry) == EXPECTED
        gateway = devices_of(hass, entry)[GW1]
        assert gateway.name == f"Gateway {HOST1}"
        assert gateway.model == f"Gateway ({GW1})"
        assert gateway.manufacturer == "Tuya"

        ids = {k: v.id for k, v in devices_of(hass, entry).items()}
        assert await hass.config_entries.async_reload(entry.entry_id)
        await settle(hass)
        assert parents(hass, entry) == EXPECTED
        assert {k: v.id for k, v in devices_of(hass, entry).items()} == ids


async def test_the_gateway_name_follows_the_language(tmp_path, monkeypatch):
    async with running(
        tmp_path, monkeypatch, two_gateways(), language="zh-Hant"
    ) as (hass, entry, lan):
        assert devices_of(hass, entry)[GW2].name == f"網關 {HOST2}"


async def test_upgrade_corrects_sibling_links_and_keeps_the_registries(
    tmp_path, monkeypatch
):
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, lan):
        registry = dr.async_get(hass)
        # What 2026.12.0+woow.3 left behind: no gateway devices, and the
        # sub-devices "connected via" whichever of them lent the connection.
        now = devices_of(hass, entry)
        registry.async_remove_device(now[GW1].id)
        registry.async_remove_device(now[GW2].id)
        registry.async_update_device(now[C2].id, via_device_id=now[C1].id)
        registry.async_update_device(now[C1].id, name_by_user="My curtain")
        entities = er.async_get(hass)
        renamed = entities_of(hass, entry)[f"local_{C2}_1"][0]
        entities.async_update_entity(renamed, new_entity_id="switch.my_stairs")
        await settle(hass)
        assert parents(hass, entry) == {C1: None, C2: C1, C3: None}
        before_entities = entities_of(hass, entry)
        before_devices = {k: v.id for k, v in devices_of(hass, entry).items()}

        assert await hass.config_entries.async_reload(entry.entry_id)
        await settle(hass)

        assert parents(hass, entry) == EXPECTED
        assert entities_of(hass, entry) == before_entities
        after = devices_of(hass, entry)
        assert {k: after[k].id for k in before_devices} == before_devices
        assert after[C1].name_by_user == "My curtain"


async def test_a_hand_added_sub_device_sits_under_the_gateway_at_its_address(
    tmp_path, monkeypatch
):
    data = two_gateways()
    data["devices"][C3] = device(C3, "a4c103", None, KEY1, HOST1, "By hand")
    async with running(tmp_path, monkeypatch, data) as (hass, entry, lan):
        assert parents(hass, entry)[C3] == GW1


async def test_without_a_gateway_device_nothing_is_shown_under_a_sibling(
    tmp_path, monkeypatch
):
    """A cloud-key entry whose gateway is not itself a configured device."""
    data = {
        "region": "eu",
        "client_id": "c",
        "client_secret": "s",
        "user_id": "u",
        "no_cloud": True,
        "devices": {
            C1: device(C1, "a4c101", None, KEY1, HOST1, "Hall"),
            C2: device(C2, "a4c102", None, KEY1, HOST1, "Stairs"),
        },
    }
    async with running(tmp_path, monkeypatch, data) as (hass, entry, lan):
        assert parents(hass, entry) == {C1: None, C2: None}

        now = devices_of(hass, entry)
        dr.async_get(hass).async_update_device(now[C2].id, via_device_id=now[C1].id)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await settle(hass)
        assert parents(hass, entry) == {C1: None, C2: None}


async def test_a_gateway_that_is_a_configured_device_is_still_the_parent(
    tmp_path, monkeypatch
):
    hub = device(GW1, None, None, KEY1, HOST1, "Hub")
    del hub["node_id"]
    data = {
        "region": "eu",
        "client_id": "c",
        "client_secret": "s",
        "user_id": "u",
        "no_cloud": True,
        "devices": {C1: device(C1, "a4c101", GW1, KEY1, HOST1, "Hall"), GW1: hub},
    }
    async with running(tmp_path, monkeypatch, data) as (hass, entry, lan):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await settle(hass)
        assert parents(hass, entry) == {GW1: None, C1: GW1}
        assert devices_of(hass, entry)[GW1].name == "Hub"


async def test_removing_a_gateway_removes_its_device(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, lan):
        form = await options_flow(hass, entry, "remove_relay_gateway")
        summary = await submit(hass, form, {"gateway_id": GW1})
        done = await submit(hass, summary, {})
        assert done["type"] == "create_entry"
        await settle(hass)
        assert parents(hass, entry) == {GW2: None, C3: GW2}


async def test_the_gateway_device_page(tmp_path, monkeypatch, caplog):
    """Delete is refused, disabling it breaks nothing, diagnostics are redacted."""
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, lan):
        gateway = devices_of(hass, entry)[GW1]
        assert not await localtuya.async_remove_config_entry_device(
            hass, entry, gateway
        )
        child = devices_of(hass, entry)[C1]

        report = await diagnostics.async_get_device_diagnostics(hass, entry, gateway)
        text = json.dumps(report, default=str)
        assert GW1 in text and HOST1 in text
        assert not any(secret in text for secret in (ACCOUNT1, TAG1, KEY1, GW2))

        caplog.clear()
        dr.async_get(hass).async_update_device(
            gateway.id, disabled_by=dr.DeviceEntryDisabler.USER
        )
        await settle(hass)
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert devices_of(hass, entry)[C1].id == child.id
        assert hass.states.get(f"switch.hall").state == "off"


async def test_a_disabled_sub_device_is_closed_without_deprecated_calls(
    tmp_path, monkeypatch
):
    callers = []
    if hasattr(dr.DeviceEntry, "config_entry_id"):  # HA 2026.12 deprecates the set
        old = dr.DeviceEntry.config_entries

        def spy(device):
            callers.append(sys._getframe(1).f_code.co_filename)
            return old.__get__(device)

        monkeypatch.setattr(dr.DeviceEntry, "config_entries", property(spy))

    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, lan):
        devices = hass.data[DOMAIN][entry.entry_id].devices
        child = devices[f"{HOST1}_a4c102"]
        assert not child.is_closing
        registry = dr.async_get(hass)
        found = next(
            d
            for d in dr.async_entries_for_config_entry(registry, entry.entry_id)
            if (DOMAIN, f"local_{C2}") in d.identifiers
        )

        registry.async_update_device(found.id, disabled_by=dr.DeviceEntryDisabler.USER)
        await settle(hass)

        assert child.is_closing
    assert not [name for name in callers if "custom_components" in name]
