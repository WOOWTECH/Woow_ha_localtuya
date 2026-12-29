"""A sub-device without data: the cloud lists no data points, the gateway returns none.

Real Home Assistant flows and translations (real_ha); the LAN and the broker's
HTTP request are stand-ins.
"""

import pytest

from .real_ha import C1, GW1, HOST1, KEY1, Interface, running, settle, submit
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


async def test_typed_data_points_need_a_gateway_that_took_the_key(
    tmp_path, monkeypatch
):
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", False, raising=False)
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, _lan):
        form = await by_hand(hass, entry, manual_dps_strings="1")
        assert form["errors"] == {"base": "sub_device_silent"}, form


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
