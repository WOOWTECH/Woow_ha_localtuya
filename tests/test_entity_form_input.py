"""Entity settings that would keep the entity from loading stop at the form."""

import copy
from contextlib import suppress
from types import SimpleNamespace

import pytest
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.data_entry_flow import InvalidData
from homeassistant.helpers import entity_registry as er

from custom_components.localtuya import config_flow
from custom_components.localtuya.config_flow import tidy_entity_input
from custom_components.localtuya.core.ha_entities import (
    DATA_PLATFORMS,
    gen_localtuya_entities,
)
from custom_components.localtuya.fan import LocalTuyaFan
from custom_components.localtuya.sensor import LocalTuyaSensor

from .real_ha import C1, running, settle, submit, two_gateways
from .test_flow_messages import text_of
from .test_form_input import open_device
from .test_setup_screens import as_sent, filled_in

LINES = "key_value_lines"
MODES = {"cool": "cold", "heat": "hot"}


async def open_new_entity(hass, entry, platform):
    """The form of a new entity of C1, at DP 2."""
    form, values = await open_device(hass, entry)
    values |= {"entities": [], "add_entities": True, "manual_dps_strings": "2,4"}
    form = await submit(hass, form, values)
    assert form["step_id"] == "pick_entity_type", form
    form = await submit(hass, form, {"platform_to_add": platform})
    assert form["step_id"] == "configure_entity", form
    return form, filled_in(as_sent(form)) | {"id": "2", "friendly_name": "Part"}


# ------------------------------------------------------------- what is refused
@pytest.mark.parametrize(
    ("platform", "typed", "error"),
    [
        ("climate", {"hvac_mode_set": "cool,heat"}, LINES),
        ("climate", {"hvac_mode_set": "cool：cold"}, LINES),
        ("climate", {"hvac_mode_set": ["cool", "heat"]}, LINES),
        ("climate", {"hvac_mode_set": {"cool": ["cold"]}}, LINES),
        ("climate", {"hvac_action_set": "heating"}, LINES),
        ("climate", {"preset_set": "eco", "hvac_mode_set": {"turbo": "t"}}, LINES),
        ("climate", {"preset_set": ["eco"], "preset_dp": "5"}, LINES),
        ("climate", {"preset_set": ["eco"], "eco_dp": "5"}, LINES),
        ("climate", {"fan_speed_list": [1, 2], "fan_speed_dp": "5"}, LINES),
        ("climate", {"swing_modes": ["up"], "swing_mode_dp": "5"}, LINES),
        (
            "climate",
            {"swing_horizontal_modes": 5, "swing_horizontal_dp": "5"},
            LINES,
        ),
        ("water_heater", {"modes": ["eco"], "mode_dp": "5"}, LINES),
        (
            "humidifier",
            {"humidifier_available_modes": "auto,high", "humidifier_mode_dp": "5"},
            LINES,
        ),
        ("humidifier", {"humidifier_available_modes": ["auto"]}, LINES),
        ("light", {"scene_values": "a,b", "scene": "5"}, LINES),
        ("alarm_control_panel", {"alarm_supported_states": ["disarmed"]}, LINES),
        ("number", {"dps_default_value": "25度"}, "not_a_number"),
        ("number", {"dps_default_value": "inf"}, "not_a_number"),
        (
            "fan",
            {"fan_speed_max": 0, "fan_speed_min": 1, "fan_speed_control": "5"},
            "max_not_above_min",
        ),
        (
            "light",
            {"brightness_upper": 10, "brightness_lower": 10, "brightness": "5"},
            "max_not_above_min",
        ),
        ("sensor", {"entity_category": "config"}, "sensor_not_configuration"),
        ("binary_sensor", {"entity_category": "config"}, "sensor_not_configuration"),
        (
            "sensor",
            {"unit_of_measurement": "s", "device_class": "enum"},
            "unit_without_number",
        ),
        ("sensor", {"device_class": "timestamp"}, "device_class_needs_date"),
        (
            "sensor",
            {"device_class": "date", "unit_of_measurement": "s"},
            "device_class_needs_date",
        ),
        (
            "sensor",
            {"unit_of_measurement": "kWh", "state_class": "measurement_angle"},
            "angle_needs_degree",
        ),
        (
            "sensor",
            {"unit_of_measurement": "", "state_class": "measurement_angle"},
            "angle_needs_degree",
        ),
    ],
)
def test_refused(platform, typed, error):
    entity = {"fan_speed_ordered_list": "disabled", **typed}
    before = copy.deepcopy(entity)
    _, errors = tidy_entity_input(platform, entity)
    assert errors == {next(iter(typed)): error}
    assert entity == before


# ------------------------------------------------------------ what is accepted
@pytest.mark.parametrize(
    ("platform", "typed"),
    [
        ("climate", {"hvac_mode_set": MODES, "hvac_mode_dp": "4"}),
        ("climate", {"hvac_mode_set": {"Cool": "cold", "Turbo": True, "off": None}}),
        ("climate", {"fan_speed_list": "low,high", "fan_speed_dp": "5"}),
        ("climate", {"fan_speed_list": ["low"]}),  # no DP: not used
        ("climate", {"swing_modes": "up,down", "swing_mode_dp": "5"}),
        ("climate", {"preset_set": "eco,away", "preset_dp": "5"}),
        ("water_heater", {"modes": "eco,boost", "mode_dp": "5"}),
        ("humidifier", {"humidifier_available_modes": "auto,high"}),
        ("light", {"scene_values": "a,b"}),  # no DP: not used
        ("light", {"brightness_lower": 10, "brightness_upper": 10}),
        ("alarm_control_panel", {"alarm_supported_states": "disarmed,triggered"}),
        ("select", {"select_options": ["a", "b"]}),  # loads, with a warning
        ("number", {"dps_default_value": "25"}),
        ("number", {"dps_default_value": " 25.5 "}),
        ("number", {"dps_default_value": "２５"}),
        ("number", {}),
        ("switch", {"dps_default_value": "開"}),
        ("fan", {"fan_speed_control": "5", "fan_speed_min": 1, "fan_speed_max": 1}),
        ("fan", {"fan_speed_min": 1, "fan_speed_max": 0}),
        ("sensor", {"unit_of_measurement": "s", "device_class": "duration"}),
        ("sensor", {"entity_category": "diagnostic", "device_class": "enum"}),
        ("number", {"entity_category": "config"}),
    ],
)
async def test_accepted_as_typed_and_loads(tmp_path, monkeypatch, platform, typed):
    """Through the form with the defaults of the others, then loaded by HA."""
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, _lan):
        schema = await config_flow.platform_schema(
            hass, platform, ["2 (value: 1)", "4 (value: 1)", "5 (value: 1)"]
        )
        required = {"id": "2", "friendly_name": "Part"}
        for name, field in as_sent({"data_schema": schema, "type": "form"}).items():
            if field.get("required") and field.get("type") == "boolean":
                required[name] = False
        entity, errors = tidy_entity_input(platform, schema(required | typed))
        assert not errors
        assert typed.items() <= entity.items()

        data = copy.deepcopy(dict(entry.data))
        data["devices"][C1]["entities"].append(entity | {"platform": platform})
        hass.config_entries.async_update_entry(entry, data=data)
        await hass.config_entries.async_reload(entry.entry_id)
        await settle(hass)
        assert hass.states.async_entity_ids(platform), entity
        registry = er.async_get(hass)
        name = registry.async_get_entity_id(platform, "localtuya", f"local_{C1}_2")
        assert hass.states.get(name) is not None


@pytest.mark.parametrize("empty", [None, "", [], {}])
def test_an_empty_field_is_no_lines(empty):
    for platform, fields in config_flow.KEY_VALUE_FIELDS.items():
        typed = dict.fromkeys(fields, empty)
        assert tidy_entity_input(platform, typed) == (dict.fromkeys(fields, {}), {})


def test_an_emptied_number_default_is_not_stored():
    assert tidy_entity_input("number", {"dps_default_value": " "}) == ({}, {})


async def test_the_defaults_of_every_platform_are_accepted(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, _entry, _lan):
        for platform in config_flow.PLATFORMS.values():
            schema = await config_flow.platform_schema(hass, platform, ["2 (value: 1)"])
            values = filled_in(as_sent({"data_schema": schema, "type": "form"}))
            assert tidy_entity_input(platform, values) == (values, {}), platform


@pytest.mark.parametrize("unit", [None, "°", "kWh"])
def test_a_sensor_is_refused_exactly_when_it_cannot_show_a_state(unit):
    """Home Assistant's own check of the state, for every choice in the form."""
    unit = {"unit_of_measurement": unit} if unit else {}
    for device_class in (None, *SensorDeviceClass):
        for state_class in (None, *SensorStateClass):
            entity = {"id": "2", "friendly_name": "Part", **unit}
            entity |= {"device_class": device_class.value} if device_class else {}
            entity |= {"state_class": state_class.value} if state_class else {}
            _, errors = tidy_entity_input("sensor", entity)
            config = two_gateways()["devices"][C1] | {"entities": [entity]}
            sensor = LocalTuyaSensor(SimpleNamespace(hass=None), config, "2")
            sensor.entity_id = "sensor.part"
            shown = []
            for value in (5, "5", "2026-12-31", "2026-12-31T08:00:00+00:00"):
                sensor._state = value
                with suppress(ValueError):
                    shown.append(sensor.state)
            assert bool(shown) is not bool(errors), entity


# --------------------------------------------------------------- the real forms
@pytest.mark.parametrize(
    ("language", "platform", "typed", "error", "words"),
    [
        ("zh-Hant", "climate", {"hvac_mode_set": "cool,heat"}, LINES, "每行只寫一組"),
        ("en", "climate", {"hvac_mode_set": ["cool"]}, LINES, "per line"),
        (
            "zh-Hant",
            "number",
            {"dps_default_value": "25度"},
            "not_a_number",
            "不要加單位",
        ),
        (
            "zh-Hant",
            "sensor",
            {"entity_category": "config"},
            "sensor_not_configuration",
            "請改選",
        ),
        (
            "zh-Hant",
            "sensor",
            {"device_class": "timestamp"},
            "device_class_needs_date",
            "留空",
        ),
        (
            "en",
            "sensor",
            {"device_class": "date"},
            "device_class_needs_date",
            "leave it empty",
        ),
    ],
)
async def test_adding_says_why_and_keeps_what_was_typed(
    tmp_path, monkeypatch, language, platform, typed, error, words
):
    async with running(tmp_path, monkeypatch, two_gateways(), language=language) as (
        hass,
        entry,
        _lan,
    ):
        form, values = await open_new_entity(hass, entry, platform)
        form = await submit(hass, form, values | typed)
        assert form["step_id"] == "configure_entity", form
        assert form["errors"] == {next(iter(typed)): error}
        assert words in await text_of(hass, f"error.{error}", form)
        kept = filled_in(as_sent(form))
        assert kept == values | typed

        form = await submit(hass, form, values)
        assert form["step_id"] == "pick_entity_type", form
        done = await submit(
            hass, form, {"platform_to_add": platform, "no_additional_entities": True}
        )
        assert done["type"] == "create_entry", done
        await settle(hass)
        added = entry.data["devices"][C1]["entities"][-1]
        assert (added["id"], added["platform"]) == ("2", platform)
        assert added["friendly_name"] == "Part"


@pytest.mark.parametrize(
    ("platform", "bad", "error", "good"),
    [
        ("climate", {"hvac_mode_set": "cool,heat"}, LINES, MODES),
        ("climate", {"hvac_mode_set": ["cool", "heat"]}, LINES, MODES),
        ("number", {"dps_default_value": "25度"}, "not_a_number", "25"),
    ],
)
async def test_a_stored_bad_value_can_be_corrected(
    tmp_path, monkeypatch, platform, bad, error, good
):
    data = two_gateways()
    (field, stored) = next(iter(bad.items()))
    data["devices"][C1]["entities"].append(
        {"id": "2", "platform": platform, "friendly_name": "Part", **bad}
    )
    async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
        await settle(hass)
        assert not hass.states.async_entity_ids(platform)
        form, values = await open_device(hass, entry)
        form = await submit(hass, form, values)
        form = await submit(hass, form, filled_in(as_sent(form)))  # the switch
        assert form["description_placeholders"]["entity"].endswith("2"), form
        values = filled_in(as_sent(form))
        assert values[field] == stored
        renamed = values | {"friendly_name": "Better"}
        form = await submit(hass, form, renamed)
        assert form["errors"] == {field: error}
        assert filled_in(as_sent(form)) == renamed

        done = await submit(hass, form, renamed | {field: good})
        assert done["type"] == "create_entry", done
        await settle(hass)
        assert hass.states.async_entity_ids(platform) == [f"{platform}.hall_better"]
        switch, entity = entry.data["devices"][C1]["entities"]
        assert switch["platform"] == "switch"
        assert (entity["id"], entity[field]) == ("2", good)


@pytest.mark.skipif(
    "measurement_angle" not in list(SensorStateClass),
    reason="this Home Assistant does not offer the state class",
)
async def test_an_angle_needs_the_degree_sign(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, two_gateways(), language="zh-Hant") as (
        hass,
        entry,
        _lan,
    ):
        form, values = await open_new_entity(hass, entry, "sensor")
        values |= {"state_class": "measurement_angle"}
        form = await submit(hass, form, values)
        assert form["errors"] == {"unit_of_measurement": "angle_needs_degree"}
        assert "「°」" in await text_of(hass, "error.angle_needs_degree", form)
        form = await submit(hass, form, values | {"unit_of_measurement": "°"})
        assert form["step_id"] == "pick_entity_type", form


async def test_a_stored_date_sensor_works_once_the_class_is_cleared(
    tmp_path, monkeypatch
):
    data = two_gateways()
    data["devices"][C1]["entities"].append(
        {
            "id": "2",
            "platform": "sensor",
            "friendly_name": "Part",
            "device_class": "timestamp",
        }
    )
    async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
        form, values = await open_device(hass, entry)
        form = await submit(hass, form, values)
        form = await submit(hass, form, filled_in(as_sent(form)))  # the switch
        values = filled_in(as_sent(form))
        form = await submit(hass, form, values)
        assert form["errors"] == {"device_class": "device_class_needs_date"}
        values.pop("device_class")
        done = await submit(hass, form, values)
        assert done["type"] == "create_entry", done
        assert "device_class" not in entry.data["devices"][C1]["entities"][1]


async def test_home_assistant_itself_refuses_a_temperature_that_is_no_number(
    tmp_path, monkeypatch
):
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, _lan):
        form, values = await open_new_entity(hass, entry, "climate")
        with pytest.raises(InvalidData) as refused:
            await submit(hass, form, values | {"max_temperature": "abc"})
        assert list(refused.value.schema_errors) == ["max_temperature"]


# ------------------------------------------------------ automatic configuration
def test_the_automatic_settings_are_accepted():
    """Every built-in description, with what it holds when the cloud adds nothing."""
    for platform, categories in DATA_PLATFORMS.items():
        for category, descriptions in categories.items():
            for each in descriptions:
                entity = {"brightness_lower": 10, "brightness_upper": 1000}
                entity |= {
                    key: getattr(value, "default_value", value)
                    for key, value in each.entity_configs.items()
                }
                entity |= {k: str(dp) for dp, k in enumerate(each.localtuya_conf, 1)}
                entity |= each.data
                _, errors = tidy_entity_input(str(platform), entity)
                assert not errors, (platform, category, each.localtuya_conf)


def fan(values):
    spec = {"code": "fan_speed_enum", "type": "Enum", "values": values}
    data = {
        "dps_strings": ["1 ( code: switch , value: True )"]
        + ["3 ( code: fan_speed_enum , value: low )"],
        "friendly_name": "Fan",
        "device_cloud_data": {"dps_data": {"3": spec}},
    }
    found = gen_localtuya_entities(data, "fs")
    return next(e for e in found if e["platform"] == "fan")


@pytest.mark.parametrize(
    ("values", "low", "high", "speeds"),
    [
        ('{"range": ["low", "high"]}', 1, 100, "low,high"),
        ('{"range": ["1", "2", "3"]}', 1, 3, "1,2,3"),
        ('{"range": []}', 1, 100, "disabled"),
    ],
)
def test_an_automatic_fan_with_named_speeds_loads(values, low, high, speeds):
    entity = fan(values)
    assert (entity["fan_speed_min"], entity["fan_speed_max"]) == (low, high)
    assert entity["fan_speed_ordered_list"] == speeds
    config = two_gateways()["devices"][C1] | {"entities": [entity]}
    LocalTuyaFan(SimpleNamespace(hass=None), config, "1")
