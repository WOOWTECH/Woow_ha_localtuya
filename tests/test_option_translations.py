"""In Traditional Chinese the option lists read in Traditional Chinese.

What the user sees for an option is strings.json "selector" for a list that
names a translation key (the frontend looks it up), else the label sent with it.
"""

import json
import re
import threading

from homeassistant.components.cover import CoverDeviceClass
from homeassistant.helpers.selector import SelectSelector
from homeassistant.helpers.translation import async_get_translations

from .real_ha import C1, LOCALTUYA_DIR, options_flow, running, settle, submit, two_gateways
from custom_components.localtuya import config_flow
from custom_components.localtuya.const import PLATFORMS

CHINESE = re.compile("[一-鿿]")
# Numbers, units and chemistry read the same in every language.
# (HA gives two VOC classes one name, so the stored value is added to each.)
NEUTRAL = re.compile(r"^(°C|°F|pH|PM[0-9.]+|VOC( \([a-z_]+\))?|[0-9.]+)$")
DPS = ["1 ( value: True )", "2 ( value: 10 )"]
DPS_VALUES = {"1", "2", "-1"}
TRANSLATIONS = ("strings.json", "translations/en.json", "translations/zh-Hant.json")


async def shown(hass, selector):
    """{stored value: label on screen} of one select field."""
    words = await async_get_translations(
        hass, hass.config.language, "selector", {"localtuya"}
    )
    key = selector.config.get("translation_key")
    return {
        o["value"]: words.get(
            f"component.localtuya.selector.{key}.options.{o['value']}", o["label"]
        )
        for o in selector.config["options"]
    }


def selects(schema):
    """The select fields of a form that are not lists of data points."""
    for marker, validator in schema.schema.items():
        for part in getattr(validator, "validators", [validator]):
            if not isinstance(part, SelectSelector):
                continue
            values = {o["value"] for o in part.config["options"]}
            if not values <= DPS_VALUES:
                yield str(marker), part


async def schemas(hass):
    found = {
        "pick": config_flow.PICK_ENTITY_SCHEMA,
        "cloud": config_flow.CLOUD_CONFIGURE_SCHEMA,
        "device": config_flow.DEVICE_SCHEMA,
    }
    for platform in PLATFORMS.values():
        found[str(platform)] = await config_flow.platform_schema(
            hass, str(platform), DPS
        )
    return found


async def test_every_option_list_is_chinese_in_traditional_chinese(
    tmp_path, monkeypatch
):
    async with running(
        tmp_path, monkeypatch, two_gateways(), language="zh-Hant"
    ) as (hass, entry, lan):
        english, checked = [], set()
        for name, schema in (await schemas(hass)).items():
            for field, selector in selects(schema):
                labels = await shown(hass, selector)
                checked.add(f"{name}.{field}")
                for value, label in labels.items():
                    if field == "protocol_version" and value != "auto":
                        continue
                    # HA itself has no Chinese name for some of its newer classes.
                    if field == "device_class" and label == value:
                        continue  # this HA has no name for the class yet
                    if not (CHINESE.search(label) or NEUTRAL.match(label)):
                        english.append(f"{name}.{field}: {label}")
        assert not english, english
        assert {
            "pick.platform_to_add",
            "cloud.region",
            "cover.commands_set",
            "cover.positioning_mode",
            "climate.temperature_unit",
            "water_heater.temperature_unit",
            "light.color_mode_set",
            "sensor.state_class",
            "sensor.device_class",
            "number.device_class",
            "binary_sensor.device_class",
            "cover.device_class",
            "humidifier.device_class",
            "switch.device_class",
        } <= checked


async def test_the_stored_values_and_the_english_words_stay(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, lan):
        found = await schemas(hass)
        cover = dict(selects(found["cover"]))
        assert (await shown(hass, cover["commands_set"]))["open_close_stop"] == (
            "Open, Close and Stop"
        )
        assert list(await shown(hass, cover["positioning_mode"])) == [
            "none",
            "position",
            "timed",
        ]
        assert set(await shown(hass, cover["device_class"])) == {
            c.value for c in CoverDeviceClass
        }
        climate = dict(selects(found["climate"]))["temperature_unit"]
        assert list(await shown(hass, climate)) == [
            "celsius",
            "fahrenheit",
            "celsius/fahrenheit",
            "fahrenheit/celsius",
        ]
        # A class written with capitals is still accepted, and stored in lower case.
        validator = next(
            v for k, v in found["cover"].schema.items() if str(k) == "device_class"
        )
        assert validator("Curtain") == "curtain"


async def test_entity_screen_through_the_options_flow(tmp_path, monkeypatch):
    async with running(
        tmp_path, monkeypatch, two_gateways(), language="zh-Hant"
    ) as (hass, entry, lan):
        form = await options_flow(hass, entry, "edit_device")
        form = await submit(hass, form, {"selected_device": C1})
        checklist = next(
            v for k, v in form["data_schema"].schema.items() if str(k) == "entities"
        )
        # The stored value stays; the words are the platform's, not "None".
        assert checklist.options == {"1: None": "1: 開關"}
        device = {
            "friendly_name": "Hall",
            "host": "192.0.2.11",
            "local_key": "gatewaylocalkey1",
            "protocol_version": "3.5",
            "enable_debug": False,
            "entities": ["1: None"],
            "add_entities": False,
        }
        form = await submit(hass, form, device)
        assert form["step_id"] == "configure_entity", form
        assert form["description_placeholders"]["platform"] == "開關"
        classes = dict(selects(form["data_schema"]))["device_class"]
        assert await shown(hass, classes) == {"outlet": "插座", "switch": "開關"}

        done = await submit(
            hass,
            form,
            {
                "device_class": "outlet",
                "entity_category": "None",
                "restore_on_reconnect": False,
                "is_passive_entity": False,
            },
        )
        assert done["type"] == "create_entry", done
        await settle(hass)
        assert entry.data["devices"][C1]["entities"][0]["device_class"] == "outlet"


def test_selector_translations_are_complete_and_well_formed():
    """hassfest's rule for translation keys, and the same options everywhere."""
    valid = re.compile(r"^(?!.+[_-]{2})(?![_-])[a-z0-9-_]+(?<![_-])$")
    shapes = []
    for name in TRANSLATIONS:
        words = json.loads((LOCALTUYA_DIR / name).read_text("utf-8"))["selector"]
        shapes.append({k: sorted(v["options"]) for k, v in words.items()})
        for key, value in words.items():
            assert valid.match(key), key
            assert all(valid.match(option) for option in value["options"]), key
    assert shapes[0] == shapes[1] == shapes[2]
    assert shapes[0]["platform"] == sorted(str(p) for p in PLATFORMS.values())


def test_chinese_steps_name_the_button_as_home_assistant_does():
    """The config flow's button reads 「傳送」 in Home Assistant's zh-Hant."""
    text = (LOCALTUYA_DIR / "translations/zh-Hant.json").read_text("utf-8")
    pressed = re.findall("按「([^」]+)」", text)
    assert pressed and set(pressed) == {"傳送"}, pressed


async def test_the_climate_form_imports_nothing_in_the_event_loop(
    tmp_path, monkeypatch
):
    """Home Assistant warns about an import_module call made in its event loop."""
    real = config_flow.import_module
    loop_thread = threading.current_thread()
    on_loop = []

    def spy(*args):
        if threading.current_thread() is loop_thread:
            on_loop.append(args)
        return real(*args)

    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, lan):
        monkeypatch.setattr(config_flow, "import_module", spy)
        schema = await config_flow.platform_schema(hass, "climate", DPS)

    assert "temperature_unit" in {str(marker) for marker in schema.schema}
    assert not on_loop
