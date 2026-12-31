"""A sub-device without data: the cloud lists no data points, the gateway returns none.

Real Home Assistant flows and translations (real_ha); the LAN and the broker's
HTTP request are stand-ins.
"""

import json
from pathlib import Path

import pytest

from custom_components.localtuya.config_flow import (
    InvalidManualDps,
    parse_manual_dps,
)

from .real_ha import (
    C1,
    GW1,
    HOST1,
    KEY1,
    Interface,
    options_flow,
    running,
    settle,
    submit,
)
from .test_flow_messages import (
    NEW,
    NODE,
    description,
    lan_sees_gateway,
    onboard,
    one_gateway,
    open_add_device,
    text_of,
)


def nothing_known(online):
    """The broker's complete answer, for a product the cloud has no data points of."""

    def answer(path, gateway):
        children = [
            {
                "id": dev_id,
                "node_id": node,
                "name": name,
                "category": "kg",
                "online": state,
                "dps_data": {},
            }
            for dev_id, node, name, state in (
                (C1, "a4c101", "Hall", True),
                (NEW, NODE, "Kitchen", online),
            )
        ]
        hub = {"id": GW1, "name": "Hub", "local_key": KEY1, "online": True}
        return {"ok": True, "gateway": hub, "children": children}

    return answer


@pytest.mark.parametrize(
    "language, online, words",
    [
        ("en", False, "the cloud lists this device as offline"),
        ("en", True, "operate the device once"),
        ("en", None, "operate the device once"),
        ("zh-Hant", False, "雲端顯示這個設備離線"),
        ("zh-Hant", True, "請操作一次設備"),
        ("de", False, "the cloud lists this device as offline"),
    ],
)
async def test_the_gateway_summary_says_what_to_check(
    tmp_path, monkeypatch, language, online, words
):
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language=language,
        answer=nothing_known(online),
    ) as (hass, entry, _lan):
        confirm = await onboard(hass, entry)
        assert confirm["step_id"] == "relay_gateway_confirm", confirm
        assert confirm["description_placeholders"]["failed"] == "1"
        text = await description(hass, confirm)
        assert "Kitchen: " in text and words in text, text


async def by_hand(hass, entry, version="3.5", **typed):
    form = await open_add_device(hass, entry)
    form = await submit(hass, form, {"selected_device": NEW})
    return await submit(
        hass,
        form,
        {
            "friendly_name": "Kitchen",
            "host": HOST1,
            "device_id": NEW,
            "local_key": KEY1,
            "protocol_version": version,
            "enable_debug": False,
            "node_id": NODE,
            **typed,
        },
    )


@pytest.mark.parametrize(
    "language, words",
    [("en", "type its data point numbers"), ("zh-Hant", "填入它的資料點編號")],
)
async def test_the_form_says_how_to_go_on(tmp_path, monkeypatch, language, words):
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language=language,
        answer=nothing_known(True),
    ) as (hass, entry, _lan):
        form = await by_hand(hass, entry)
        assert form["errors"] == {"base": "sub_device_silent"}, form
        assert words in await text_of(hass, "error.sub_device_silent", form)


@pytest.mark.parametrize("version", ["3.5", "auto"])
async def test_typed_data_points_add_a_silent_sub_device(
    tmp_path, monkeypatch, version
):
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, lan):
        form = await by_hand(hass, entry, version, manual_dps_strings="1, 7")
        assert form.get("step_id") == "device_setup_method", form
        form = await submit(hass, form, {"next_step_id": "pick_entity_type"})
        form = await submit(hass, form, {"platform_to_add": "switch"})
        assert form["step_id"] == "configure_entity", form
        dp_list = next(v for k, v in form["data_schema"].schema.items() if k == "id")
        choices = [getattr(o, "value", o) for o in dp_list.config["options"]]
        choices = [o["value"] if isinstance(o, dict) else o for o in choices]
        assert [choice.split(" ")[0] for choice in choices] == ["1", "7"]
        switch = {"id": choices[0], "friendly_name": "Lamp"}
        switch |= {"restore_on_reconnect": False, "is_passive_entity": False}
        form = await submit(hass, form, switch)
        assert form["step_id"] == "pick_entity_type", form
        done = await submit(hass, form, {"no_additional_entities": True})
        assert done["type"] == "create_entry", done
        await settle(hass)
        stored = entry.data["devices"][NEW]
        assert stored["protocol_version"] == "3.5"

        # Not write-only: it is asked for its state, and shows it once there is one.
        lamp = "switch.kitchen_lamp"
        assert hass.states.get(lamp).state in ("unknown", "unavailable")
        device = hass.data["localtuya"][entry.entry_id].devices
        child = next(d for d in device.values() if d.id == NEW)
        assert not child.is_write_only
        child.status_updated({"1": True})
        await settle(hass)
        assert hass.states.get(lamp).state == "on"


def finish_ticked(form):
    field = next(k for k in form["data_schema"].schema if k == "no_additional_entities")
    return field.default()


async def first_switch(hass, entry, typed, **fields):
    """Type data points, then add a switch on DP 1; the form that comes back."""
    form = await by_hand(hass, entry, **typed)
    form = await submit(hass, form, {"next_step_id": "pick_entity_type"})
    form = await submit(hass, form, {"platform_to_add": "switch"})
    form = await submit(hass, form, {"id": "1", "friendly_name": "One", **SWITCH, **fields})
    assert form["step_id"] == "pick_entity_type", form
    return form


SWITCH = {"restore_on_reconnect": False, "is_passive_entity": False}


async def test_a_typed_data_point_without_entity_is_not_lost(tmp_path, monkeypatch):
    """Just sending the form goes on to the next number instead of finishing."""
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, _lan):
        form = await first_switch(hass, entry, {"manual_dps_strings": "1,2"})
        assert finish_ticked(form) is False
        form = await submit(hass, form, {"platform_to_add": "switch"})
        assert form["step_id"] == "configure_entity", form
        done = await submit(hass, form, {"id": "2", "friendly_name": "Two", **SWITCH})
        assert done["type"] == "create_entry", done
        await settle(hass)
        entities = entry.data["devices"][NEW]["entities"]
        assert [entity["id"] for entity in entities] == ["1", "2"]


@pytest.mark.parametrize(
    "typed, fields, known, ticked",
    [
        # 7 is typed and used by the switch; 9 is only in the cloud's list.
        ("1,7", {"current": "7"}, {"9": "countdown"}, True),
        ("1,7", {}, {"9": "countdown"}, False),
        ("1", {}, {"9": "countdown"}, True),
        ("0,1", {}, {"9": "countdown"}, True),  # 0 only marks a write-only device
        (None, {}, {"1": "switch_1", "9": "countdown"}, True),  # none typed
    ],
)
async def test_finish_is_ticked_once_the_typed_data_points_are_used(
    tmp_path, monkeypatch, typed, fields, known, ticked
):
    def answer(path, gateway):
        reply = nothing_known(True)(path, gateway)
        reply["children"][1]["dps_data"] = {
            dp: {"id": int(dp), "code": code, "type": "Integer", "values": "{}"}
            for dp, code in known.items()
        }
        return reply

    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)
    async with running(tmp_path, monkeypatch, one_gateway(), answer=answer) as (
        hass,
        entry,
        lan,
    ):
        lan.state[NODE] = {"1": True}
        typed = {"manual_dps_strings": typed} if typed else {}
        form = await first_switch(hass, entry, typed, **fields)
        assert finish_ticked(form) is ticked
        # Ticking it still finishes, whatever is left.
        done = await submit(hass, form, {"no_additional_entities": True})
        assert done["type"] == "create_entry", done


def suggested(form, name):
    field = next(k for k in form["data_schema"].schema if k == name)
    return (field.description or {}).get("suggested_value")


@pytest.mark.parametrize("typed", [{}, {"manual_dps_strings": "1"}])
@pytest.mark.parametrize(
    "language, words, never",
    [("en", "local key", "type "), ("zh-Hant", "本地金鑰", "編號")],
)
async def test_an_unproven_gateway_comes_before_typed_data_points(
    tmp_path, monkeypatch, typed, language, words, never
):
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", False, raising=False)
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language=language,
        answer=nothing_known(True),
    ) as (hass, entry, _lan):
        form = await by_hand(hass, entry, **typed)
        assert form["errors"] == {"base": "gateway_not_proven"}, form
        text = await text_of(hass, "error.gateway_not_proven", form)
        assert words in text and never not in text, text


@pytest.mark.parametrize(
    "text, numbers",
    [
        (None, ""),
        ("", ""),
        (" , ，、", ""),
        ("1,2", "1,2"),
        ("1, 7,", "1,7"),
        ("1、2，３", "1,2,3"),
        ("1；2;３；", "1,2,3"),
        ("１０２　，01,1", "102,1"),
        ("0,4", "0,4"),
        ("0" * 5000 + "7", "7"),
    ],
)
def test_typed_numbers_are_read_the_way_people_type_them(text, numbers):
    assert parse_manual_dps(text) == numbers


@pytest.mark.parametrize(
    "text",
    ["switch", "1 2", "1,a", "-1", "1.5", "1²", "①", "1" * 10, "1," + "9" * 5000],
)
def test_anything_else_is_refused(text):
    with pytest.raises(InvalidManualDps):
        parse_manual_dps(text)


async def test_full_width_numbers_add_the_device(tmp_path, monkeypatch):
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, _lan):
        form = await by_hand(hass, entry, manual_dps_strings="１、7，")
        assert form.get("step_id") == "device_setup_method", form
        form = await submit(hass, form, {"next_step_id": "pick_entity_type"})
        form = await submit(hass, form, {"platform_to_add": "switch"})
        switch = {"id": "7", "friendly_name": "Lamp"}
        switch |= {"restore_on_reconnect": False, "is_passive_entity": False}
        form = await submit(hass, form, switch)
        await submit(hass, form, {"no_additional_entities": True})
        await settle(hass)
        assert entry.data["devices"][NEW]["manual_dps_strings"] == "1,7"


@pytest.mark.parametrize(
    "language, words", [("en", "not a number"), ("zh-Hant", "不是數字")]
)
async def test_text_instead_of_numbers_has_its_own_error(
    tmp_path, monkeypatch, language, words
):
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language=language,
        answer=nothing_known(True),
    ) as (hass, entry, _lan):
        typed = {"manual_dps_strings": "1,switch", "device_sleep_time": 60}
        form = await by_hand(hass, entry, **typed)
        assert form["errors"] == {"manual_dps_strings": "manual_dps_invalid"}, form
        assert words in await text_of(hass, "error.manual_dps_invalid", form)
        # What was typed stays, to be corrected.
        for name, value in typed.items():
            assert suggested(form, name) == value


async def test_a_number_too_long_to_be_one_is_not_an_unknown_error(
    tmp_path, monkeypatch
):
    """Python itself refuses to read more than 4300 digits as a number."""
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, _lan):
        form = await by_hand(hass, entry, manual_dps_strings="1," + "9" * 5000)
        assert form["errors"] == {"manual_dps_strings": "manual_dps_invalid"}, form


async def test_editing_a_device_refuses_text_and_keeps_the_form(tmp_path, monkeypatch):
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, _lan):
        before = json.dumps(entry.data["devices"][C1], sort_keys=True)
        form = await options_flow(hass, entry, "edit_device")
        form = await submit(hass, form, {"selected_device": C1})
        assert form["step_id"] == "configure_device", form
        names = suggested(form, "entities")
        change = {
            "friendly_name": "Hall 2",
            "host": HOST1,
            "local_key": KEY1,
            "protocol_version": "3.5",
            "enable_debug": False,
            "entities": names,
            "manual_dps_strings": "switch",
        }
        form = await submit(hass, form, change)
        assert form["errors"] == {"manual_dps_strings": "manual_dps_invalid"}, form
        assert suggested(form, "friendly_name") == "Hall 2"
        assert suggested(form, "manual_dps_strings") == "switch"
        assert json.dumps(entry.data["devices"][C1], sort_keys=True) == before
        form = await submit(hass, form, {**change, "manual_dps_strings": "9、"})
        assert form["step_id"] == "configure_entity", form


@pytest.mark.parametrize(
    "name", ["strings.json", "translations/en.json", "translations/zh-Hant.json"]
)
def test_the_new_errors_are_translated(name):
    root = Path(__file__).parents[1] / "custom_components/localtuya"
    errors = json.loads((root / name).read_text("utf-8"))["options"]["error"]
    for code in ("gateway_not_proven", "manual_dps_invalid"):
        assert errors[code] and errors[code] == errors[code].strip()


async def test_reset_numbers_are_not_typed_data_points(tmp_path, monkeypatch):
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)

    async def reset(self, dps, cid=None):
        pass

    monkeypatch.setattr(Interface, "reset", reset, raising=False)
    monkeypatch.setattr(
        Interface, "set_updatedps_list", lambda *args: None, raising=False
    )
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, _lan):
        form = await by_hand(hass, entry, reset_dpids="18,19")
        assert form["errors"] == {"base": "sub_device_silent"}, form
