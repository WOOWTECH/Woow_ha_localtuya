"""Sensors follow the scale the cloud gives; stored ones stay as they are.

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


CELSIUS = [
    ("wk", "temp_current"),
    ("wk", "TempFloor"),
    ("wsdcg", "va_temperature"),
    ("wnykq", "va_temperature"),
    ("wnykq", "temp_current"),
    ("jqbj", "va_temperature"),
    ("kj", "temp"),
    *(
        (category, "temp_current")
        for category in (
            "bh co2bj dgnbj hjjcy jsq ldcg mzj pm2.5 sj voc wkcz zwjcy".split()
        )
    ),
]
# Always °C, also before the others were corrected.
FIXED = ("wk", "wsdcg")
PERCENT = [
    *(
        (category, "humidity_value")
        for category in "co2bj dgnbj hjjcy ldcg pm2.5 qxj voc wkcz wnykq".split()
    ),
    ("jqbj", "va_humidity"),
    ("jsq", "humidity_current"),
    ("kj", "humidity"),
    ("wnykq", "va_humidity"),
    ("zwjcy", "humidity"),
]
LUX = [("dgnbj", "bright_value"), ("ldcg", "bright_value")]
SCALED = [
    (*definition, unit)
    for definitions, unit in ((CELSIUS, "°C"), (PERCENT, "%"), (LUX, "lx"))
    for definition in definitions
]


def spec(dp, code, scale, kind="Integer"):
    """What the cloud says of a number. It names the type "Integer" where a user
    can set it and "value" where not, as for a sensor; or not at all."""
    values = {"type": "value", "unit": "℃", "min": -200, "max": 600, "step": 1}
    values |= {} if scale is None else {"scale": scale}
    values = json.dumps(values)
    entry = {"id": int(dp), "code": code, "values": values}
    return {dp: entry | ({"type": kind} if kind else {})}


def sensors_for(category, *codes, dps_data):
    data = {
        "friendly_name": "Room",
        "dps_strings": [
            f"{dp} ( code: {code} , value: 235 )" for dp, code in enumerate(codes, 3)
        ],
        "device_cloud_data": {"dps_data": dps_data},
    }
    entities = gen_localtuya_entities(data, category)
    return [e for e in entities if e["platform"] == "sensor"]


@pytest.mark.parametrize("kind", ["Integer", "value", None])
@pytest.mark.parametrize("category, code, unit", SCALED)
def test_the_scale_is_the_clouds(category, code, unit, kind):
    for scale, factor in ((0, 1), (1, 0.1), (2, 0.01)):
        dps_data = spec("3", code, scale, kind)
        (sensor,) = sensors_for(category, code, dps_data=dps_data)
        assert sensor["id"] == "3"
        assert sensor["scaling"] == factor
        assert sensor["unit_of_measurement"] == unit


@pytest.mark.parametrize("category, code, unit", SCALED)
def test_without_cloud_data_the_value_is_left_alone(category, code, unit):
    unspecified = {"3": {"id": 3, "code": code, "type": "value"}}
    for dps_data in ({}, unspecified):
        (sensor,) = sensors_for(category, code, dps_data=dps_data)
        assert sensor["scaling"] == 1
        assert sensor["unit_of_measurement"] == unit


@pytest.mark.parametrize("category, code, unit", SCALED)
def test_a_cloud_answer_without_scale(category, code, unit):
    """One decimal for an "Integer", as every other definition has it; a "value"
    that does not say its scale is left alone."""
    for kind, factor in (("Integer", 0.1), ("value", 1)):
        dps_data = spec("3", code, None, kind)
        (sensor,) = sensors_for(category, code, dps_data=dps_data)
        assert sensor["scaling"] == factor


@pytest.mark.parametrize("left_out", ["min", "max", "step", "scale"])
def test_an_incomplete_value_keeps_the_definitions_own_factor(left_out):
    dps_data = spec("3", "temp_current", 1, "value")
    values = json.loads(dps_data["3"]["values"])
    del values[left_out]
    dps_data["3"]["values"] = json.dumps(values)
    (sensor,) = sensors_for("wsdcg", "temp_current", dps_data=dps_data)
    assert sensor["scaling"] == 0.01


@pytest.mark.parametrize("part", ["min", "max", "scale", "step", None])
@pytest.mark.parametrize("bad", [None, "", "1", [1]])
def test_a_value_that_is_not_numeric_keeps_the_definitions_own_factor(part, bad):
    dps_data = spec("3", "temp_current", 1, "value")
    values = json.loads(dps_data["3"]["values"]) | {part: bad} if part else [bad]
    dps_data["3"]["values"] = json.dumps(values)
    (sensor,) = sensors_for("wsdcg", "temp_current", dps_data=dps_data)
    assert sensor["scaling"] == 0.01


@pytest.mark.parametrize("category", ["sj", "wnykq"])
def test_fahrenheit_is_not_called_celsius(category):
    codes = ("temp_current", "temp_current_f")
    dps_data = spec("3", codes[0], 1) | spec("4", codes[1], 1)
    celsius, fahrenheit = sensors_for(category, *codes, dps_data=dps_data)
    assert (celsius["id"], celsius["unit_of_measurement"]) == ("3", "°C")
    assert fahrenheit["id"] == "4"
    assert "unit_of_measurement" not in fahrenheit and "scaling" not in fahrenheit


@pytest.mark.parametrize("unit", ["℉", "°F", "F"])
@pytest.mark.parametrize("kind", ["Integer", "value", None])
@pytest.mark.parametrize("category, code", [c for c in CELSIUS if c[0] not in FIXED])
def test_a_number_in_fahrenheit_is_not_called_celsius(category, code, kind, unit):
    """As before these definitions had a unit: the raw number, without one."""
    dps_data = spec("3", code, 1, kind)
    dps_data["3"]["values"] = dps_data["3"]["values"].replace("\\u2103", unit)
    assert json.loads(dps_data["3"]["values"])["unit"] == unit
    (sensor,) = sensors_for(category, code, dps_data=dps_data)
    assert sensor["device_class"] == "temperature"
    assert "unit_of_measurement" not in sensor and "scaling" not in sensor


def test_a_thermostat_with_both_temperatures_keeps_one_sensor():
    codes = ("TempFloor", "temp_current")
    dps_data = spec("3", codes[0], 1) | spec("4", codes[1], 1)
    (sensor,) = sensors_for("wk", *codes, dps_data=dps_data)
    assert sensor["id"] == "4"


def thermostats(path, gateway):
    dps = spec("3", "temp_current", 1, "value") | spec("2", "temp_set", 1)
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


def air_monitors(path, gateway):
    """Two "voc" devices; the second kind of answer says nothing of the scale."""
    dps = spec("1", "temp_current", 1, "value") | spec(
        "2", "humidity_value", 1, "value"
    )
    dps["3"] = {"id": 3, "code": "co2_value", "type": "value"}
    children = [
        {
            "id": dev_id,
            "node_id": node,
            "name": name,
            "category": "voc",
            "online": True,
            "dps_data": dps,
        }
        for dev_id, node, name in ((C1, "a4c101", "Hall"), (NEW, NODE, "Kitchen"))
    ]
    hub = {"id": GW1, "name": "Hub", "local_key": KEY1, "online": True}
    return {"ok": True, "gateway": hub, "children": children}


async def test_an_air_monitor_added_with_its_gateway(tmp_path, monkeypatch):
    """The one already there keeps its raw numbers and its configuration."""
    data = one_gateway()
    stored = [
        {"id": "1", "platform": "sensor", "friendly_name": "Temperature"},
        {"id": "2", "platform": "sensor", "friendly_name": "Humidity"},
    ]
    data["devices"][C1]["entities"] = stored
    before = copy.deepcopy(stored)
    state = {"1": 235, "2": 456, "3": 800}
    async with running(tmp_path, monkeypatch, data, answer=air_monitors) as (
        hass,
        entry,
        lan,
    ):
        registry = er.async_get(hass)
        ids = {e.unique_id: e.entity_id for e in registry.entities.values()}
        lan.state["a4c101"] = lan.state[NODE] = state
        confirm = await onboard(hass, entry)
        assert confirm["description_placeholders"]["added"] == "1", confirm
        done = await submit(hass, confirm, {})
        assert done["type"] == "create_entry", done
        await settle(hass)
        assert entry.data["devices"][C1]["entities"] == before
        after = {e.unique_id: e.entity_id for e in registry.entities.values()}
        assert ids.items() <= after.items() and len(after) == len(ids) + 3

        for child in hass.data["localtuya"][entry.entry_id].devices.values():
            if child.id in (C1, NEW):
                child.status_updated(state)
        await settle(hass)
        assert float(hass.states.get("sensor.hall_temperature").state) == 235
        assert float(hass.states.get("sensor.hall_humidity").state) == 456
        new = {
            s.attributes.get("device_class"): (
                float(s.state),
                s.attributes.get("unit_of_measurement"),
            )
            for s in hass.states.async_all("sensor")
            if s.entity_id.startswith("sensor.kitchen")
        }
        assert new["temperature"] == (23.5, "°C")
        assert new["humidity"] == (45.6, "%")
        assert new["carbon_dioxide"] == (800, None)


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
