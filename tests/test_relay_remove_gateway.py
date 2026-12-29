"""Relay mode: remove one gateway from the entry, through HA's own options flow."""

import copy
import json

from homeassistant.helpers import device_registry as dr, entity_registry as er

from .real_ha import (
    ACCOUNT1,
    C1,
    C2,
    C3,
    GW1,
    GW2,
    HOST1,
    KEY1,
    TAG1,
    device,
    options_flow,
    running,
    settle,
    submit,
    two_gateways,
)


def registered(hass, entry):
    """{Tuya id: entity id} and the Tuya ids that have a device."""
    entities = {
        ent.unique_id.split("_")[1]: ent.entity_id
        for ent in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }
    devices = {
        next(iter(dev.identifiers))[1].split("_")[-1]
        for dev in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    }
    return entities, devices


async def remove(hass, entry, gw_id):
    form = await options_flow(hass, entry, "remove_relay_gateway")
    assert form["step_id"] == "remove_relay_gateway"
    summary = await submit(hass, form, {"gateway_id": gw_id})
    assert summary["step_id"] == "relay_gateway_remove"
    return summary


async def test_removing_one_gateway_leaves_the_other_alone(tmp_path, monkeypatch):
    data = two_gateways()
    original = copy.deepcopy(data)
    async with running(tmp_path, monkeypatch, data) as (hass, entry, lan):
        before, devices = registered(hass, entry)
        assert set(before) == {C1, C2, C3}
        assert devices == {GW1, GW2, C1, C2, C3}
        # A renamed and a disabled entity go with their gateway as well.
        registry = er.async_get(hass)
        registry.async_update_entity(before[C1], new_entity_id="switch.my_hall")
        registry.async_update_entity(
            before[C2], disabled_by=er.RegistryEntryDisabler.USER
        )
        await settle(hass)

        summary = await remove(hass, entry, GW1)
        placeholders = summary["description_placeholders"]
        assert placeholders["count"] == "2" and HOST1 in placeholders["gateway"]
        assert "Hall" in placeholders["details"] and "Stairs" in placeholders["details"]
        assert "Bedroom" not in placeholders["details"]
        assert dict(entry.data) == original  # nothing happens before Submit

        done = await submit(hass, summary, {})
        assert done["type"] == "create_entry"
        await settle(hass)

        saved = dict(entry.data)
        saved.pop("updated_at")
        assert saved["gateways"] == [original["gateways"][1]]
        assert saved["devices"] == {C3: original["devices"][C3]}
        text = json.dumps(saved)
        assert not any(s in text for s in (GW1, TAG1, ACCOUNT1, KEY1, HOST1))

        after, devices = registered(hass, entry)
        assert after == {C3: before[C3]} and devices == {GW2, C3}
        assert hass.states.get("switch.my_hall") is None
        assert hass.states.get(before[C3]).state == "off"
        runtime = hass.data["localtuya"][entry.entry_id]
        assert [d.id for d in runtime.devices.values()] == [C3, C3]  # hub + child
        assert [g["gateway_id"] for g in runtime.cloud_data.gateways] == [GW2]


async def test_the_last_gateway_can_be_removed(tmp_path, monkeypatch):
    data = two_gateways()
    async with running(tmp_path, monkeypatch, data) as (hass, entry, lan):
        for gw_id in (GW1, GW2):
            await submit(hass, await remove(hass, entry, gw_id), {})
            await settle(hass)

        assert entry.data["gateways"] == [] and entry.data["devices"] == {}
        assert registered(hass, entry) == ({}, set())
        assert all(not session.is_connected for session in lan.sessions)
        menu = await hass.config_entries.options.async_init(entry.entry_id)
        assert menu["menu_options"] == ["add_device", "add_relay_gateway"]


async def test_a_hand_added_sub_device_goes_with_the_gateway_at_its_ip(
    tmp_path, monkeypatch
):
    data = two_gateways()
    by_hand = "bf04manual0000004"
    data["devices"][by_hand] = device(by_hand, "a4c104", None, KEY1, HOST1, "Porch")
    async with running(tmp_path, monkeypatch, data) as (hass, entry, lan):
        summary = await remove(hass, entry, GW1)
        assert summary["description_placeholders"]["count"] == "3"
        await submit(hass, summary, {})
        await settle(hass)

        assert set(entry.data["devices"]) == {C3}
        assert set(registered(hass, entry)[0]) == {C3}
