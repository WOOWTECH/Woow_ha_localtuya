"""What the user reads when the cloud withholds datapoints, or nothing is added.

Real Home Assistant flows and translations (real_ha); the LAN and the broker's
HTTP request are stand-ins.
"""

import logging

import pytest
from homeassistant.helpers.translation import async_get_translations

from .real_ha import (
    ACCOUNT1,
    C1,
    C2,
    GW1,
    HOST1,
    KEY1,
    TAG1,
    Discovery,
    options_flow,
    running,
    settle,
    submit,
    two_gateways,
)

NEW = "bf05new0000000005"
NODE = "a4c105"
ENGLISH = (
    "The cloud did not provide the data points (quota used up, plan expired "
    "or cloud busy); try again later."
)
CHINESE_REASON = "雲端沒有提供資料點（DP）"
SPEC = {"1": {"id": 1, "code": "switch_1", "type": "Boolean", "values": "{}"}}


def one_gateway():
    data = two_gateways()
    data["gateways"] = data["gateways"][:1]
    data["devices"] = {C1: data["devices"][C1]}
    return data


def withheld(*ids):
    """A broker answer that is flagged and has no datapoints for `ids`."""

    def answer(path, gateway):
        children = [
            {
                "id": dev_id,
                "node_id": node,
                "name": name,
                "category": "kg",
                "online": True,
                "dps_data": {} if dev_id in ids else SPEC,
            }
            for dev_id, node, name in (
                (C1, "a4c101", "Hall"),
                (NEW, NODE, "Kitchen"),
                (C2, "a4c102", "Attic"),
            )
        ]
        hub = {"id": GW1, "name": "Hub", "local_key": KEY1, "online": True}
        return {
            "ok": True,
            "gateway": hub,
            "children": children,
            "specs_unavailable": True,
        }

    return answer


async def text_of(hass, key, form):
    """A translated options string with the form's placeholders filled in."""
    words = await async_get_translations(
        hass, hass.config.language, "options", {"localtuya"}
    )
    return words[f"component.localtuya.options.{key}"].format(
        **(form.get("description_placeholders") or {})
    )


async def description(hass, form):
    return await text_of(hass, f"step.{form['step_id']}.description", form)


async def onboard(hass, entry):
    """Options, "add or update a gateway", the four inputs, the outcome."""
    form = await options_flow(hass, entry, "add_relay_gateway")
    await submit(
        hass,
        form,
        {"gateway_id": GW1, "account": ACCOUNT1, "tag": TAG1, "host": HOST1},
    )
    await settle(hass)
    return await hass.config_entries.options.async_configure(form["flow_id"])


async def open_add_device(hass, entry):
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    await settle(hass)  # opening the options fetched the list
    return await submit(hass, menu, {"next_step_id": "add_device"})


def lan_sees_gateway(monkeypatch):
    monkeypatch.setattr(
        Discovery, "seed", {GW1: {"ip": HOST1, "gwId": GW1, "version": "3.5"}}
    )


async def add_by_hand(hass, entry, dev_id, node_id):
    form = await open_add_device(hass, entry)
    form = await submit(hass, form, {"selected_device": dev_id})
    assert form["step_id"] == "configure_device", form
    return await submit(
        hass,
        form,
        {
            "friendly_name": "Kitchen",
            "host": HOST1,
            "device_id": dev_id,
            "local_key": KEY1,
            "protocol_version": "3.5",
            "enable_debug": False,
            "node_id": node_id,
        },
    )


@pytest.mark.parametrize(
    "language, reason",
    [("zh-Hant", CHINESE_REASON), ("en", ENGLISH), ("de", ENGLISH)],
)
async def test_the_gateway_confirmation_gives_the_reason_in_the_ha_language(
    tmp_path, monkeypatch, language, reason
):
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language=language,
        answer=withheld(NEW, C2),
    ) as (hass, entry, lan):
        lan.state[NODE] = {"1": True}
        lan.state["a4c102"] = {"1": True}
        confirm = await onboard(hass, entry)
        assert confirm["step_id"] == "relay_gateway_confirm", confirm
        text = await description(hass, confirm)
        assert f"Kitchen: {reason}" in text, text
        assert (ENGLISH in text) == (reason == ENGLISH), text


@pytest.mark.parametrize("language", ["zh-Hant", "en"])
async def test_a_gateway_with_nothing_to_add_lists_the_reasons_outside_the_error_box(
    tmp_path, monkeypatch, language
):
    """The error box is plain text: a list there runs together, fences and all."""
    data = one_gateway()
    data["gateways"], data["devices"] = [], {}
    async with running(
        tmp_path,
        monkeypatch,
        data,
        language=language,
        answer=withheld(C1, NEW, C2),
    ) as (hass, entry, lan):
        lan.state.update({n: {"1": True} for n in ("a4c101", NODE, "a4c102")})
        form = await onboard(hass, entry)
        assert form["errors"] == {"base": "no_devices_added_specs"}, form
        error = await text_of(hass, "error.no_devices_added_specs", form)
        assert "```" not in error and "Kitchen" not in error, error
        lines = (await description(hass, form)).splitlines()
        reason = CHINESE_REASON if language == "zh-Hant" else ENGLISH
        for name in ("Hall", "Kitchen", "Attic"):
            assert sum(line.startswith(f"- `{name}: {reason}") for line in lines) == 1


async def test_auto_configure_gives_the_reason_in_the_ha_language(
    tmp_path, monkeypatch
):
    lan_sees_gateway(monkeypatch)
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language="zh-Hant",
        answer=withheld(NEW),
    ) as (hass, entry, lan):
        lan.state[NODE] = {"1": True}
        menu = await add_by_hand(hass, entry, NEW, NODE)
        failed = await submit(hass, menu, {"next_step_id": "auto_configure_device"})
        text = await description(hass, failed)
        assert CHINESE_REASON in text and ENGLISH not in text, text
        assert "。。" not in text, text
        back = await submit(hass, failed, {"next_step_id": "device_setup_method"})
        assert back["step_id"] == "device_setup_method_no_specs", back


@pytest.mark.parametrize(
    "language, words",
    [
        ("zh-Hant", "雲端沒有提供這個設備的資料點"),
        ("en", "The cloud did not provide the data points of this device"),
        ("es", "The cloud did not provide the data points of this device"),
    ],
)
async def test_adding_by_hand_a_device_that_answers_says_the_cloud_withheld(
    tmp_path, monkeypatch, language, words
):
    lan_sees_gateway(monkeypatch)
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language=language,
        answer=withheld(NEW),
    ) as (hass, entry, lan):
        lan.state[NODE] = {"1": True}
        lan.state["a4c102"] = {"1": True}
        menu = await add_by_hand(hass, entry, NEW, NODE)
        assert menu["type"] == "menu", menu
        assert menu["menu_options"] == [
            "auto_configure_device",
            "pick_entity_type",
            "choose_template",
        ]
        assert words in await description(hass, menu)
        for option in menu["menu_options"]:
            assert await text_of(
                hass, f"step.{menu['step_id']}.menu_options.{option}", menu
            )
        # The manual way still goes on from there.
        picked = await submit(hass, menu, {"next_step_id": "pick_entity_type"})
        assert picked["step_id"] == "pick_entity_type", picked


async def test_a_device_with_datapoints_gets_the_usual_menu(tmp_path, monkeypatch):
    lan_sees_gateway(monkeypatch)
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        answer=withheld(NEW),
    ) as (hass, entry, lan):
        lan.state["a4c102"] = {"1": True}
        menu = await add_by_hand(hass, entry, C2, "a4c102")
        assert menu["step_id"] == "device_setup_method", menu


@pytest.mark.parametrize("language", ["zh-Hant", "en"])
async def test_add_all_that_adds_nothing_says_why(tmp_path, monkeypatch, language):
    lan_sees_gateway(monkeypatch)
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language=language,
        answer=withheld(NEW, C2),
    ) as (hass, entry, lan):
        lan.state[NODE] = {"1": True}
        lan.state["a4c102"] = {"1": True}
        before = dict(entry.data["devices"])
        form = await open_add_device(hass, entry)
        summary = await submit(
            hass, form, {"selected_device": NEW, "mass_configure": True}
        )
        assert summary["step_id"] == "confirm_none_added", summary
        text = await description(hass, summary)
        reason = CHINESE_REASON if language == "zh-Hant" else ENGLISH
        assert f"Kitchen: {reason}" in text and f"Attic: {reason}" in text, text
        # On to the manual form, as before there was a summary.
        manual = await submit(hass, summary, {})
        assert manual["type"] == "form", manual
        assert manual["step_id"] == "configure_device", manual
        suggested = {
            str(key): (key.description or {}).get("suggested_value")
            for key in manual["data_schema"].schema
        }
        assert suggested["device_id"] == NEW and suggested["friendly_name"] == "Kitchen"
        await settle(hass)
        assert entry.data["devices"] == before


async def test_a_changed_key_is_offered_without_reaching_the_log(
    tmp_path, monkeypatch, caplog
):
    new_key = "RotatedKey123456"
    caplog.set_level(logging.DEBUG)

    def rotated(path, gateway):
        answer = withheld()(path, gateway)
        answer["gateway"]["local_key"] = new_key
        return answer

    async with running(tmp_path, monkeypatch, one_gateway(), answer=rotated) as (
        hass,
        entry,
        _lan,
    ):
        # Choosing "Add new device" fetches the list; opening the menu does not.
        form = await options_flow(hass, entry, "add_device")
        hass.config_entries.options.async_abort(form["flow_id"])
        form = await options_flow(hass, entry, "edit_device")
        caplog.clear()
        form = await submit(hass, form, {"selected_device": C1})
        assert form["step_id"] == "configure_device", form
        suggested = {
            str(field): (field.description or {}).get("suggested_value")
            for field in form["data_schema"].schema
        }

    assert suggested["local_key"] == new_key
    assert "New local_key detected" in caplog.text
    assert new_key not in caplog.text
    assert KEY1 not in caplog.text
