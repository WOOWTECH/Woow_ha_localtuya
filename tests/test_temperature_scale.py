"""Temperature sensors follow the scale the cloud gives; stored ones stay as they are.

Real Home Assistant flows (real_ha); the LAN and the broker's HTTP request are
stand-ins.
"""

import copy
import json

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.localtuya.core.ha_entities import gen_localtuya_entities

from .real_ha import C1, GW1, HOST1, KEY1, options_flow, running, settle, submit
from .test_flow_messages import NEW, NODE, onboard, one_gateway


def spec(dp, code, scale):
    values = {"unit": "℃", "min": -200, "max": 600, "step": 1}
    values |= {} if scale is None else {"scale": scale}
    values = json.dumps(values)
    return {dp: {"id": int(dp), "code": code, "type": "Integer", "values": values}}


def sensor_for(category, code, dps_data):
    data = {
        "friendly_name": "Room",
        "dps_strings": [f"3 ( code: {code} , value: 235 )"],
        "device_cloud_data": {"dps_data": dps_data},
    }
    entities = gen_localtuya_entities(data, category)
    return next(e for e in entities if e["platform"] == "sensor")


@pytest.mark.parametrize(
    "category, code",
    [("wk", "temp_current"), ("wsdcg", "va_temperature")],
)
@pytest.mark.parametrize("scale, factor", [(0, 1), (1, 0.1), (2, 0.01)])
def test_the_scale_is_the_clouds(category, code, scale, factor):
    sensor = sensor_for(category, code, spec("3", code, scale))
    assert sensor["scaling"] == factor
    assert sensor["unit_of_measurement"] == "°C"


@pytest.mark.parametrize(
    "category, code", [("wk", "temp_current"), ("wsdcg", "va_temperature")]
)
def test_without_cloud_data_the_value_is_left_alone(category, code):
    assert sensor_for(category, code, {})["scaling"] == 1


def thermostats(path, gateway):
    dps = spec("3", "temp_current", 1) | spec("2", "temp_set", 1)
    dps["1"] = {"id": 1, "code": "switch", "type": "Boolean", "values": "{}"}
    children = [
        {
            "id": dev_id,
            "node_id": node,
            "name": name,
            "category": "wk",
            "online": True,
            "dps_data": dps,
        }
        for dev_id, node, name in ((C1, "a4c101", "Hall"), (NEW, NODE, "Kitchen"))
    ]
    hub = {"id": GW1, "name": "Hub", "local_key": KEY1, "online": True}
    return {"ok": True, "gateway": hub, "children": children}


@pytest.mark.parametrize("stored, shown", [({}, 235), ({"scaling": 0.1}, 23.5)])
async def test_only_new_sensors_get_the_scale(tmp_path, monkeypatch, stored, shown):
    """An added sensor keeps its configuration, corrected by its user or not."""
    data = one_gateway()
    sensor = {"id": "3", "platform": "sensor", "friendly_name": "Floor", **stored}
    data["devices"][C1]["entities"] = [sensor]
    before = copy.deepcopy(sensor)
    async with running(tmp_path, monkeypatch, data, answer=thermostats) as (
        hass,
        entry,
        lan,
    ):
        lan.state["a4c101"] = {"1": True, "2": 240, "3": 235}
        lan.state[NODE] = {"1": True, "2": 240, "3": 235}
        confirm = await onboard(hass, entry)
        assert confirm["description_placeholders"]["added"] == "1", confirm
        done = await submit(hass, confirm, {})
        assert done["type"] == "create_entry", done
        await settle(hass)
        assert entry.data["devices"][C1]["entities"] == [before]

        for child in hass.data["localtuya"][entry.entry_id].devices.values():
            if child.id in (C1, NEW):
                child.status_updated({"1": True, "2": 240, "3": 235})
        await settle(hass)
        assert float(hass.states.get("sensor.hall_floor").state) == shown
        new = hass.states.get("sensor.kitchen_external_temperature")
        assert float(new.state) == 23.5
        assert new.attributes["unit_of_measurement"] == "°C"
        climate = next(iter(hass.states.async_all("climate")))
        assert climate.attributes["current_temperature"] == 23.5


async def test_the_correction_the_changelog_describes(tmp_path, monkeypatch):
    """ "Reconfigure" the device and fill in scaling and unit of the one sensor."""
    data = one_gateway()
    device = data["devices"][C1]
    device["dps_strings"].append("3 ( code: temp_current , value: 235 )")
    device["entities"] = [
        {"id": "1", "platform": "switch", "friendly_name": "Power"},
        {
            "id": "3",
            "platform": "sensor",
            "friendly_name": "External temperature",
            "device_class": "temperature",
            "state_class": "measurement",
        },
    ]
    async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
        registry = er.async_get(hass)
        ids = {e.unique_id: e.entity_id for e in registry.entities.values()}
        form = await options_flow(hass, entry, "edit_device")
        form = await submit(hass, form, {"selected_device": C1})
        assert form["step_id"] == "configure_device", form
        names = ["1: Power", "3: External temperature"]
        connection = {"friendly_name": "Hall", "host": HOST1, "local_key": KEY1}
        connection |= {"protocol_version": "3.5", "entities": names}
        form = await submit(hass, form, connection)
        assert form["description_placeholders"]["platform"] == "Switch", form
        switch = {"friendly_name": "Power", "restore_on_reconnect": False}
        form = await submit(hass, form, {**switch, "is_passive_entity": False})
        assert form["description_placeholders"]["platform"] == "Sensor", form
        shown = {
            str(key): (key.description or {}).get("suggested_value")
            for key in form["data_schema"].schema
        }
        assert shown["device_class"] == "temperature"
        assert {"scaling", "unit_of_measurement"} <= set(shown)
        kept = {"friendly_name": "External temperature"}
        kept |= {"device_class": "temperature", "state_class": "measurement"}
        fixed = {"scaling": 0.1, "unit_of_measurement": "°C"}
        done = await submit(hass, form, {**kept, **fixed})
        assert done["type"] == "create_entry", done
        await settle(hass)

        for child in hass.data["localtuya"][entry.entry_id].devices.values():
            if child.id == C1:
                child.status_updated({"1": True, "3": 235})
        await settle(hass)
        state = hass.states.get("sensor.hall_external_temperature")
        assert float(state.state) == 23.5
        assert state.attributes["unit_of_measurement"] == "°C"
        after = {e.unique_id: e.entity_id for e in registry.entities.values()}
        assert after == ids
