"""What the setup screens show, and what a browser sends back unchanged.

Real Home Assistant flows (real_ha); the LAN and the key service are stand-ins.
"""

import asyncio
import json
from pathlib import Path

import pytest
from homeassistant.helpers.data_entry_flow import FlowManagerResourceView
from homeassistant.helpers.translation import async_get_translations

from custom_components.localtuya import config_flow
from custom_components.localtuya.const import DEFAULT_RELAY_URL
from custom_components.localtuya.core.cloud_api import TuyaCloudApi
from custom_components.localtuya.core.relay_api import RelayError

from .real_ha import (
    ACCOUNT1,
    C1,
    GW1,
    GW2,
    HOST1,
    HOST2,
    KEY1,
    TAG1,
    Discovery,
    Interface,
    options_flow,
    running,
    settle,
    submit,
    two_gateways,
)
from .test_flow_messages import (
    NEW,
    NODE,
    description,
    lan_sees_gateway,
    one_gateway,
    open_add_device,
)
from .test_silent_sub_device import SWITCH, first_switch, nothing_known

TRANSLATIONS = Path(config_flow.__file__).parent / "translations"
TYPED = "TypedKey12345678"


def as_sent(form):
    """The form's fields as Home Assistant sends them to the browser."""
    view = FlowManagerResourceView(None)
    fields = view._prepare_result_json(form)["data_schema"]
    return {field["name"]: field for field in json.loads(json.dumps(fields))}


def filled_in(fields):
    """What the browser puts in a form (computeInitialHaFormData of the frontend)."""
    values = {}
    for name, field in fields.items():
        suggested = (field.get("description") or {}).get("suggested_value")
        if suggested is not None:
            values[name] = suggested
        elif "default" in field:
            values[name] = field["default"]
        elif field.get("type") == "expandable":
            values[name] = filled_in({f["name"]: f for f in field["schema"]})
        elif field.get("required") and "select" in field.get("selector", {}):
            values[name] = field["selector"]["select"]["options"][0]["value"]
        elif field.get("required") and field.get("type") == "boolean":
            values[name] = False
    return values


def is_hidden(field):
    """Shown as dots, and the browser is told not to fill in a saved login."""
    text = field.get("selector", {}).get("text", {})
    if text.get("type") != "password":
        return False
    assert text.get("autocomplete") == "new-password", field
    return True


def own_cloud(devices=None):
    return {
        "region": "eu",
        "client_id": "",
        "client_secret": "",
        "user_id": "",
        "username": "localtuya",
        "no_cloud": True,
        "devices": devices or {},
    }


# ------------------------------------------------------------- hidden secrets
async def test_adding_hides_the_key_and_an_error_keeps_the_typed_one(
    tmp_path, monkeypatch
):
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", False, raising=False)
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, _lan):
        form = await open_add_device(hass, entry)
        form = await submit(hass, form, {"selected_device": NEW})
        fields = as_sent(form)
        assert is_hidden(fields["local_key"])
        values = filled_in(fields)
        assert values["local_key"] == KEY1

        typed = {
            "local_key": TYPED,
            "friendly_name": "Mine",
            "host": HOST2,
            "protocol_version": "3.4",
        }
        form = await submit(hass, form, values | typed)
        assert form["errors"] == {"base": "gateway_not_proven"}, form
        fields = as_sent(form)
        assert is_hidden(fields["local_key"])
        kept = filled_in(fields)
        assert {name: kept[name] for name in typed} == typed
        assert kept["device_id"] == NEW and kept["node_id"] == NODE


async def test_editing_hides_the_key_and_an_unchanged_save_keeps_it(
    tmp_path, monkeypatch
):
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, _lan):
        before = dict(entry.data["devices"][C1])
        form = await options_flow(hass, entry, "edit_device")
        form = await submit(hass, form, {"selected_device": C1})
        fields = as_sent(form)
        assert is_hidden(fields["local_key"])
        values = filled_in(fields)

        wrong = values | {"local_key": TYPED, "manual_dps_strings": "x"}
        form = await submit(hass, form, wrong)
        assert form["errors"] == {"manual_dps_strings": "manual_dps_invalid"}, form
        assert is_hidden(as_sent(form)["local_key"])
        assert filled_in(as_sent(form))["local_key"] == TYPED

        form = await submit(hass, form, values)
        assert form["step_id"] == "configure_entity", form
        done = await submit(hass, form, filled_in(as_sent(form)))
        assert done["type"] == "create_entry", done
        await settle(hass)
        assert entry.data["devices"][C1]["local_key"] == before["local_key"] == KEY1


async def test_a_cloud_list_without_a_key_does_not_empty_the_stored_one(
    tmp_path, monkeypatch
):
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, _lan):
        cloud = hass.data["localtuya"][entry.entry_id].cloud_data
        monkeypatch.setattr(cloud, "device_list", {C1: {"id": C1, "name": "Hall"}})
        form = await options_flow(hass, entry, "edit_device")
        form = await submit(hass, form, {"selected_device": C1})
        assert filled_in(as_sent(form))["local_key"] == KEY1


async def test_the_cloud_secret_is_hidden_and_kept(tmp_path, monkeypatch):
    async def refused(user_input):
        return None, {"reason": "authentication_failed", "msg": "1004"}

    secret = {"client_id": "id", "client_secret": "CloudSecret", "user_id": "uid"}
    async with running(tmp_path, monkeypatch, own_cloud()) as (hass, entry, _lan):
        monkeypatch.setattr(config_flow, "attempt_cloud_connection", refused)
        changed = await options_flow(hass, entry, "configure_cloud")
        flows = hass.config_entries.flow
        first = await flows.async_init("localtuya", context={"source": "user"})
        first = await flows.async_configure(
            first["flow_id"], {"advanced": {"legacy_cloud": True}}
        )
        assert first["step_id"] == "legacy_cloud"
        for manager, form in ((hass.config_entries.options, changed), (flows, first)):
            assert is_hidden(as_sent(form)["client_secret"])
            form = await manager.async_configure(
                form["flow_id"], filled_in(as_sent(form)) | secret | {"no_cloud": False}
            )
            assert form["errors"] == {"base": "authentication_failed"}, form
            assert is_hidden(as_sent(form)["client_secret"])
            assert filled_in(as_sent(form))["client_secret"] == "CloudSecret"


CREDENTIALS = {"client_id": "id", "client_secret": "CloudSecret", "user_id": "uid"}


@pytest.mark.parametrize("step", ["legacy_cloud", "configure_cloud"])
@pytest.mark.parametrize(
    "left_out, blank",
    [
        (["user_id"], None),
        (["client_id"], None),
        (["client_secret"], None),
        (list(CREDENTIALS), None),
        (["client_id", "user_id"], ""),
        (["user_id"], " "),
    ],
)
async def test_an_empty_cloud_field_is_pointed_out(
    tmp_path, monkeypatch, step, left_out, blank
):
    asked = []

    async def request(self, *args, **kwargs):
        asked.append(args)

    monkeypatch.setattr(TuyaCloudApi, "async_make_request", request)
    # What is stored must not come back in a field the user has emptied.
    stored = own_cloud() | {name: f"old {name}" for name in CREDENTIALS}
    async with running(tmp_path, monkeypatch, stored, language="zh-Hant") as (
        hass,
        entry,
        _lan,
    ):
        if step == "configure_cloud":
            manager, section = hass.config_entries.options, "options"
            form = await options_flow(hass, entry, step)
        else:
            manager, section = hass.config_entries.flow, "config"
            form = await manager.async_init("localtuya", context={"source": "user"})
            form = await manager.async_configure(
                form["flow_id"], {"advanced": {"legacy_cloud": True}}
            )
        assert form["step_id"] == step
        typed = CREDENTIALS | {"region": "us", "username": "Mine", "no_cloud": False}
        for name in left_out:
            del typed[name]
            if blank is not None:
                typed[name] = blank
        form = await manager.async_configure(form["flow_id"], typed)
        assert form["errors"] == dict.fromkeys(left_out, "cloud_field_required"), form
        shown = filled_in(as_sent(form))
        assert {name: shown[name] for name in typed} == typed
        assert not any(shown.get(name, "").strip() for name in left_out)
        assert not asked

        texts = await async_get_translations(hass, "zh-Hant", section, {"localtuya"})
        prefix = f"component.localtuya.{section}."
        box = texts[f"{prefix}step.{step}.data.no_cloud"]
        words = texts[f"{prefix}error.cloud_field_required"]
        assert "請填寫" in words and f"「{box}」" in words

        # Ticked, the same empty fields are fine.
        done = await manager.async_configure(
            form["flow_id"], shown | {"no_cloud": True}
        )
        assert done["type"] == "create_entry", done
        await settle(hass)
        saved = entry.data if step == "configure_cloud" else done["data"]
        assert saved["no_cloud"] is True
        assert [saved[name] for name in CREDENTIALS] == ["", "", ""]
        assert not asked


# --------------------------------------------------------- which device is picked
def seen(*gateways):
    return {gw: {"ip": host, "gwId": gw, "version": "3.5"} for gw, host in gateways}


@pytest.mark.parametrize(
    "sub_devices, picked", [(True, (NEW, "Kitchen")), (False, ("...", None))]
)
async def test_a_gateway_is_listed_but_not_preselected(
    tmp_path, monkeypatch, sub_devices, picked
):
    def answer(path, gateway):
        reply = nothing_known(True)(path, gateway)
        reply["gateway"]["name"] = "A first by name"
        if not sub_devices:
            reply["children"] = reply["children"][:1]  # the one that is added already
        return reply

    # The second gateway is not added yet: nobody but the LAN knows it.
    monkeypatch.setattr(Discovery, "seed", seen((GW1, HOST1), (GW2, HOST2)))
    async with running(tmp_path, monkeypatch, one_gateway(), answer=answer) as (
        hass,
        entry,
        _lan,
    ):
        form = await open_add_device(hass, entry)
        field = as_sent(form)["selected_device"]
        listed = [o["value"] for o in field["selector"]["select"]["options"]]
        assert listed == [GW1, *([NEW] if sub_devices else []), GW2, "..."]
        values = filled_in(as_sent(form))
        assert values["selected_device"] == picked[0]
        form = await submit(hass, form, values)
        assert form["step_id"] == "configure_device"
        assert filled_in(as_sent(form)).get("friendly_name") in (picked[1], "")


async def test_an_empty_list_picks_the_manual_choice(tmp_path, monkeypatch):
    monkeypatch.setattr(Discovery, "seed", {})
    async with running(tmp_path, monkeypatch, own_cloud()) as (hass, entry, _lan):
        form = await options_flow(hass, entry, "add_device")
        assert filled_in(as_sent(form))["selected_device"] == "..."


# ------------------------------------------------------------------ what it says
@pytest.mark.parametrize(
    "language, wait, finish",
    [
        ("zh-Hant", "可能要等一分鐘左右", "勾選「完成實體設定」再按「傳送」"),
        ("en", "about a minute", "With the box ticked"),
        # No translation of its own: the English sentence after its own text.
        ("es", "about a minute", "With the box ticked"),
        ("de", "about a minute", "With the box ticked"),
    ],
)
async def test_the_wait_and_the_finish_box_are_explained(
    tmp_path, monkeypatch, language, wait, finish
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
        form = await open_add_device(hass, entry)
        form = await submit(hass, form, {"selected_device": NEW})
        assert wait in await description(hass, form)
        # Still there after the wait ended in an error.
        form = await submit(hass, form, filled_in(as_sent(form)))
        assert form["errors"] == {"base": "sub_device_silent"}, form
        text = await description(hass, form)
        assert wait in text
        assert ("Configura cualquier" in text) == (language == "es"), text
        form = await submit(
            hass, form, filled_in(as_sent(form)) | {"manual_dps_strings": "1,2"}
        )
        form = await submit(hass, form, {"next_step_id": "pick_entity_type"})
        assert "no_additional_entities" not in as_sent(form)
        assert finish not in await description(hass, form)  # no box yet
        form = await submit(hass, form, {"platform_to_add": "switch"})
        form = await submit(hass, form, {"id": "1", "friendly_name": "One", **SWITCH})
        assert "no_additional_entities" in as_sent(form)
        assert finish in await description(hass, form)

        # Editing does not connect, so nothing is said about waiting.
        form = await options_flow(hass, entry, "edit_device")
        form = await submit(hass, form, {"selected_device": C1})
        assert wait not in await description(hass, form)


async def test_the_finish_box_does_what_its_text_says(tmp_path, monkeypatch):
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, _lan):
        form = await first_switch(hass, entry, {"manual_dps_strings": "1,2"})
        done = await submit(
            hass, form, {"platform_to_add": "light", "no_additional_entities": True}
        )
        assert done["type"] == "create_entry", done
        await settle(hass)
        entities = entry.data["devices"][NEW]["entities"]
        assert [e["platform"] for e in entities] == ["switch"]


def test_every_language_shows_both_sentences_and_zh_names_the_box():
    for path in TRANSLATIONS.glob("*.json"):
        texts = json.loads(path.read_text(encoding="utf-8"))
        steps = texts["options"]["step"]
        assert steps["configure_device"]["description"].count("{wait_note}") == 1
        assert steps["pick_entity_type"]["description"].count("{finish_note}") == 1
        if path.stem == "zh-Hant":
            box = steps["pick_entity_type"]["data"]["no_additional_entities"]
            assert f"「{box}」" in texts["exceptions"]["finish_note"]["message"]


# ------------------------------------------------------------ advanced settings
@pytest.mark.parametrize(
    "address, code, error, opened",
    [
        ("http://keys.example.test", None, "invalid_relay_url", True),
        ("https://keys.example.test", "network", "network_error", True),
        (DEFAULT_RELAY_URL, "network", "network_error", True),
        # Something else answers there: the address may be wrong, if it was typed.
        ("https://keys.example.test", "upstream_error", "upstream_error", True),
        (DEFAULT_RELAY_URL, "upstream_error", "upstream_error", False),
        ("https://keys.example.test", "locked", "locked", False),
    ],
)
async def test_advanced_settings_open_for_an_error_about_the_address(
    tmp_path, monkeypatch, address, code, error, opened
):
    def answer(path, gateway):
        raise RelayError(code)

    async with running(tmp_path, monkeypatch, own_cloud(), answer=answer) as (
        hass,
        _entry,
        _lan,
    ):
        flows = hass.config_entries.flow
        form = await flows.async_init("localtuya", context={"source": "user"})
        assert as_sent(form)["advanced"]["expanded"] is False
        gateway = {"gateway_id": GW1, "account": ACCOUNT1, "tag": TAG1, "host": HOST1}
        form = await flows.async_configure(
            form["flow_id"],
            gateway | {"advanced": {"relay_url": address, "legacy_cloud": False}},
        )
        if form["type"] == "progress":
            await settle(hass)
            await asyncio.sleep(0)
            form = await flows.async_configure(form["flow_id"])
        assert form["errors"] == {"base": error}, form
        fields = as_sent(form)
        assert fields["advanced"]["expanded"] is opened
        values = filled_in(fields)
        assert values.pop("advanced")["relay_url"] == address  # nothing hidden or lost
        assert values == gateway

        # Corrected, but another field is wrong: nothing to see in there now.
        form = await flows.async_configure(
            form["flow_id"],
            gateway | {"host": "x", "advanced": {"relay_url": DEFAULT_RELAY_URL}},
        )
        assert form["errors"] == {"base": "invalid_host"}
        assert as_sent(form)["advanced"]["expanded"] is False
