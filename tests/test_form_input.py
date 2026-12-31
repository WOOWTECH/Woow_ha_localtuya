"""What people really type in the setup forms, and what goes wrong meanwhile.

Real Home Assistant flows (real_ha); the LAN and both clouds are stand-ins.
"""

import asyncio
import copy
import logging

import aiohttp
import pytest
from aiohttp import web
from homeassistant.config_entries import ConfigEntryState

from custom_components.localtuya import config_flow
from custom_components.localtuya.core import helpers
from custom_components.localtuya.core.cloud_api import TuyaCloudApi

from .real_ha import (
    _CREATE_TASK,
    _RUNNING_LOOP,
    C1,
    C2,
    C3,
    GW1,
    HOST1,
    KEY1,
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
    SPEC,
    description,
    lan_sees_gateway,
    one_gateway,
    open_add_device,
    text_of,
)
from .test_setup_screens import CREDENTIALS, as_sent, filled_in, own_cloud
from .test_silent_sub_device import SWITCH, by_hand, nothing_known

NEW2 = "bf06new0000000006"


def choices(form):
    options = as_sent(form)["selected_device"]["selector"]["select"]["options"]
    return {option["value"]: option["label"] for option in options}


async def open_device(hass, entry, dev_id=C1):
    """The connection form of a stored device, and what the browser puts in it."""
    form = await options_flow(hass, entry, "edit_device")
    form = await submit(hass, form, {"selected_device": dev_id})
    assert form["step_id"] == "configure_device", form
    return form, filled_in(as_sent(form))


async def save(hass, form, values):
    """Submit the connection form and leave its only entity as it is."""
    form = await submit(hass, form, values)
    assert form.get("step_id") == "configure_entity", form
    done = await submit(hass, form, filled_in(as_sent(form)))
    assert done["type"] == "create_entry", done
    await settle(hass)


# ------------------------------------------------------------------ equal names
async def test_stored_devices_with_equal_names_can_all_be_picked(tmp_path, monkeypatch):
    data = two_gateways()
    data["devices"][C2]["friendly_name"] = "Hall"
    async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
        form = await options_flow(hass, entry, "edit_device")
        assert choices(form) == {
            C1: f"Hall (Sub Device) {C1[-6:]}",
            C2: f"Hall (Sub Device) {C2[-6:]}",
            C3: "Bedroom (Sub Device)",
        }
        form = await submit(hass, form, {"selected_device": C2})
        assert C2 in form["description_placeholders"]["for_device"]


async def test_new_devices_with_equal_names_can_all_be_picked(tmp_path, monkeypatch):
    def answer(path, gateway):
        reply = nothing_known(True)(path, gateway)
        twin = {**reply["children"][1], "id": NEW2, "node_id": "a4c106"}
        reply["children"].append(twin)
        return reply

    lan_sees_gateway(monkeypatch)
    async with running(tmp_path, monkeypatch, one_gateway(), answer=answer) as (
        hass,
        entry,
        _lan,
    ):
        listed = choices(await open_add_device(hass, entry))
        assert listed[NEW] == f"Kitchen (Sub Device) {NEW[-6:]}"
        assert listed[NEW2] == f"Kitchen (Sub Device) {NEW2[-6:]}"


def test_ids_with_the_same_end_are_shown_whole():
    ids = ["aa000001", "bb000001", "cc000001"]
    schema = config_flow.devices_schema(
        dict.fromkeys(ids, "ip"), {dev_id: {"name": "Lamp"} for dev_id in ids}
    )
    options = schema.schema["selected_device"].config["options"]
    assert [o["value"] for o in options] == [*ids, "..."]
    assert len({o["label"] for o in options}) == 4


# -------------------------------------------------------- spaces and key length
async def test_spaces_around_what_was_pasted_do_not_matter(tmp_path, monkeypatch):
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, _lan):
        clean = {"host": HOST1, "local_key": KEY1, "device_id": NEW, "node_id": NODE}
        typed = {name: f" {value}\u3000" for name, value in clean.items()}
        form = await by_hand(hass, entry, manual_dps_strings="1", **typed)
        assert form.get("step_id") == "device_setup_method", form
        flow = hass.config_entries.options._progress[form["flow_id"]]
        assert {name: flow.device_data[name] for name in clean} == clean
        assert flow.nodeID == NODE

        form, values = await open_device(hass, entry)
        typed = {"host": f" {HOST1} ", "local_key": f" {KEY1}"}
        await save(hass, form, values | typed)
        stored = entry.data["devices"][C1]
        assert (stored["host"], stored["local_key"]) == (HOST1, KEY1)


@pytest.mark.parametrize("key", [KEY1[:-1], KEY1 + "1", "ａ" * 16, "  "])
async def test_what_cannot_be_a_key_is_said_at_the_key(tmp_path, monkeypatch, key):
    lan_sees_gateway(monkeypatch)
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language="zh-Hant",
        answer=nothing_known(True),
    ) as (hass, entry, lan):
        connections = len(lan.sessions)
        form = await by_hand(hass, entry, local_key=key)
        assert form["errors"] == {"local_key": "invalid_key"}, form
        assert "16 個字元" in await text_of(hass, "error.invalid_key", form)
        assert filled_in(as_sent(form))["local_key"] == key.strip()
        assert len(lan.sessions) == connections

        form, values = await open_device(hass, entry)
        wrong = values | {"local_key": key, "host": "192.0.2.77"}
        form = await submit(hass, form, wrong)
        assert form["errors"] == {"local_key": "invalid_key"}, form
        assert filled_in(as_sent(form))["host"] == "192.0.2.77"
        assert entry.data["devices"][C1]["local_key"] == KEY1


@pytest.mark.parametrize("odd", ["tooshort", "tooshort "])
async def test_a_stored_odd_key_does_not_block_other_changes(
    tmp_path, monkeypatch, odd
):
    data = one_gateway()
    data["devices"][C1]["local_key"] = odd
    async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
        form, values = await open_device(hass, entry)
        assert values["local_key"] == odd
        form = await submit(hass, form, values | {"local_key": "alsoshort"})
        assert form["errors"] == {"local_key": "invalid_key"}, form
        await save(hass, form, values | {"friendly_name": "Porch"})
        stored = entry.data["devices"][C1]
        assert (stored["friendly_name"], stored["local_key"]) == ("Porch", odd)


# ----------------------------------------------------------------- RESET DPIDs
async def test_reset_numbers_are_read_like_the_other_numbers(tmp_path, monkeypatch):
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)
    asked = []

    async def reset(self, dpids, cid=None):
        asked.append(dpids)

    monkeypatch.setattr(Interface, "reset", reset, raising=False)
    monkeypatch.setattr(
        Interface, "set_updatedps_list", lambda *args: None, raising=False
    )
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, _lan):
        numbers = {"manual_dps_strings": "1", "reset_dpids": "18、１９，"}
        form = await by_hand(hass, entry, **numbers)
        assert form.get("step_id") == "device_setup_method", form
        flow = hass.config_entries.options._progress[form["flow_id"]]
        assert flow.device_data["reset_dpids"] == "18,19"
        assert asked == [[18, 19]]

        form = await by_hand(hass, entry, manual_dps_strings="x", reset_dpids="18 19")
        assert form["errors"] == {
            "manual_dps_strings": "manual_dps_invalid",
            "reset_dpids": "manual_dps_invalid",
        }
        assert filled_in(as_sent(form))["reset_dpids"] == "18 19"

        form, values = await open_device(hass, entry)
        form = await submit(hass, form, values | {"reset_dpids": "a"})
        assert form["errors"] == {"reset_dpids": "manual_dps_invalid"}, form
        assert "reset_dpids" not in entry.data["devices"][C1]
        await save(hass, form, values | {"reset_dpids": "18,"})
        assert entry.data["devices"][C1]["reset_dpids"] == "18"
        assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    "text, numbers",
    [("18, 19", [18, 19]), ("18、19", [18, 19]), ("18,", [18]), ("x,-1,１９", [19])],
)
async def test_stored_reset_text_does_not_stop_the_entry(
    tmp_path, monkeypatch, text, numbers
):
    data = one_gateway()
    data["devices"][C1]["reset_dpids"] = text
    async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
        assert entry.state is ConfigEntryState.LOADED
        devices = hass.data["localtuya"][entry.entry_id].devices.values()
        device = next(d for d in devices if d.id == C1 and not d._fake_gateway)
        assert device._default_reset_dpids == numbers
        assert entry.data["devices"][C1]["reset_dpids"] == text


# --------------------------------------------- closed, or removed in another tab
async def test_an_entity_of_a_closed_dialog_is_forgotten(tmp_path, monkeypatch):
    data = one_gateway()
    data["devices"][C1]["dps_strings"] += ["2 ( value: 0 )", "3 ( value: 0 )"]
    async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
        before = copy.deepcopy(dict(entry.data))
        form, values = await open_device(hass, entry)
        form = await submit(hass, form, values | {"add_entities": True})
        form = await submit(hass, form, {"platform_to_add": "switch"})
        second = {"id": "2", "friendly_name": "Two", **SWITCH}
        form = await submit(hass, form, second)
        assert form["step_id"] == "pick_entity_type", form
        hass.config_entries.options.async_abort(form["flow_id"])
        assert entry.data == before

        # Not closed, it is saved with the entity that was there.
        form, values = await open_device(hass, entry)
        form = await submit(hass, form, values | {"add_entities": True})
        form = await submit(hass, form, {"platform_to_add": "switch"})
        form = await submit(hass, form, second)
        await submit(hass, form, {"no_additional_entities": True})
        await settle(hass)
        entities = entry.data["devices"][C1]["entities"]
        assert [entity["id"] for entity in entities] == ["1", "2"]


@pytest.mark.parametrize("opened", [False, True])
async def test_a_device_removed_meanwhile_ends_the_dialog(
    tmp_path, monkeypatch, opened
):
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, _lan):
        values = {"selected_device": C1}
        form = await options_flow(hass, entry, "edit_device")
        if opened:
            form = await submit(hass, form, values)
            values = filled_in(as_sent(form))
        left = copy.deepcopy(dict(entry.data))
        del left["devices"][C1]
        hass.config_entries.async_update_entry(entry, data=left)
        await settle(hass)
        done = await submit(hass, form, values)
        assert (done["type"], done["reason"]) == ("abort", "device_removed")
        assert "no longer" in await text_of(hass, "abort.device_removed", done)
        assert C1 not in entry.data["devices"]


# ------------------------------------------------------- malformed specifications
@pytest.mark.parametrize("values", ["{'min': None}", '{"max": 100}'])
async def test_automatic_setup_survives_malformed_specifications(
    tmp_path, monkeypatch, values
):
    def answer(path, gateway):
        reply = nothing_known(True)(path, gateway)
        level = {"id": 2, "code": "bright_value", "type": "Integer", "values": values}
        reply["children"][1] |= {"category": "dj", "dps_data": SPEC | {"2": level}}
        return reply

    lan_sees_gateway(monkeypatch)
    async with running(
        tmp_path, monkeypatch, one_gateway(), language="zh-Hant", answer=answer
    ) as (hass, entry, lan):
        lan.state[NODE] = {"1": True, "2": 10}
        form = await by_hand(hass, entry)
        assert form.get("step_id") == "device_setup_method", form
        form = await submit(hass, form, {"next_step_id": "auto_configure_device"})
        assert form["type"] == "menu", form
        assert "發生錯誤：設備規格無法對應成實體。" in await description(hass, form)
        form = await submit(hass, form, {"next_step_id": "device_setup_method"})
        form = await submit(hass, form, {"next_step_id": "pick_entity_type"})
        assert form["step_id"] == "pick_entity_type"


# ---------------------------------------------------------- the user's own cloud
async def cloud_form(hass, entry, step):
    if step == "configure_cloud":
        manager = hass.config_entries.options
        return manager, "options", await options_flow(hass, entry, step)
    manager = hass.config_entries.flow
    form = await manager.async_init("localtuya", context={"source": "user"})
    form = await manager.async_configure(
        form["flow_id"], {"advanced": {"legacy_cloud": True}}
    )
    return manager, "config", form


TYPED = CREDENTIALS | {"region": "us", "username": "Mine", "no_cloud": False}
TOKEN = {"success": True, "result": {"access_token": "t", "expire_time": 7200}}


@pytest.mark.parametrize("step", ["legacy_cloud", "configure_cloud"])
@pytest.mark.parametrize(
    "answers",
    [
        [False],
        [TOKEN, False],
        [aiohttp.ContentTypeError(None, (), message="text/html")],
        [ValueError("no JSON")],
    ],
)
async def test_an_unreachable_cloud_is_named(tmp_path, monkeypatch, step, answers):
    left = list(answers)

    async def request(self, *args, **kwargs):
        # The first request starts by asking for a token, as the real one does.
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(TuyaCloudApi, "async_make_request", request)
    async with running(tmp_path, monkeypatch, own_cloud(), language="zh-Hant") as (
        hass,
        entry,
        _lan,
    ):
        before = dict(entry.data)
        manager, section, form = await cloud_form(hass, entry, step)
        form = await manager.async_configure(form["flow_id"], TYPED)
        assert form["errors"] == {"base": "cloud_unreachable"}, form
        assert not left
        shown = filled_in(as_sent(form))
        assert {name: shown[name] for name in TYPED} == TYPED
        texts = await config_flow.async_get_translations(
            hass, "zh-Hant", section, {"localtuya"}
        )
        text = texts[f"component.localtuya.{section}.error.cloud_unreachable"]
        assert "連不到雲端" in text
        assert entry.data == before


@pytest.mark.parametrize("page_for", ["token", "devices"])
async def test_a_web_page_from_the_cloud_logs_no_credentials(
    monkeypatch, caplog, page_for
):
    """The real request and the real ContentTypeError, which holds all headers."""
    # The shared test harness replaces these once a test calls init().
    monkeypatch.setattr(asyncio, "create_task", _CREATE_TASK)
    monkeypatch.setattr(asyncio, "get_running_loop", _RUNNING_LOOP)
    sent = {}

    async def answer(request):
        sent.update(request.headers)
        if request.path.endswith(page_for):
            return web.Response(text="<html>", content_type="text/html")
        token = TOKEN["result"] | {"access_token": "live-token"}
        return web.json_response(TOKEN | {"result": token})

    app = web.Application()
    app.router.add_get("/{path:.*}", answer)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        real_init = TuyaCloudApi.__init__

        def init(self, *args):
            real_init(self, *args)
            self._base_url = f"http://127.0.0.1:{port}"

        monkeypatch.setattr(TuyaCloudApi, "__init__", init)
        caplog.set_level(logging.DEBUG)
        typed = {
            "region": "us",
            "client_id": "my-client-id",
            "client_secret": "my-client-secret",
            "user_id": "my-long-user-id",
        }
        _cloud, res = await config_flow.attempt_cloud_connection(typed)
    finally:
        await runner.cleanup()
    assert res == {"reason": "cloud_unreachable", "msg": ""}
    assert "No usable answer from the cloud: ContentTypeError" in caplog.text
    secrets = [typed[name] for name in ("client_id", "client_secret", "user_id")]
    secrets += [sent["sign"], sent["t"]]
    if page_for == "devices":
        assert sent["access_token"] == "live-token"
        secrets.append("live-token")
    assert not [secret for secret in secrets if secret in caplog.text]


@pytest.mark.parametrize("step", ["legacy_cloud", "configure_cloud"])
async def test_full_width_credentials_are_pointed_out(tmp_path, monkeypatch, step):
    async with running(tmp_path, monkeypatch, own_cloud()) as (hass, entry, _lan):
        manager, _section, form = await cloud_form(hass, entry, step)
        for name in CREDENTIALS:
            typed = TYPED | {name: "ａｂｃ"}
            form = await manager.async_configure(form["flow_id"], typed)
            assert form["errors"] == {name: "cloud_field_half_width"}, form
            assert filled_in(as_sent(form))[name] == "ａｂｃ"


NO_SERVICES = {"success": True, "result": {"model": '{"services": []}'}}


@pytest.mark.parametrize("model", [False, NO_SERVICES])
async def test_a_silent_cloud_does_not_stop_a_reachable_device(
    tmp_path, monkeypatch, model
):
    async def request(self, method, url, *args, **kwargs):
        return model if url.endswith("/model") else False

    async def connected(self):
        return True, "ok"

    monkeypatch.setattr(TuyaCloudApi, "async_make_request", request)
    monkeypatch.setattr(TuyaCloudApi, "async_connect", connected)
    monkeypatch.setattr(
        Discovery, "seed", {NEW: {"ip": HOST1, "gwId": NEW, "version": "3.3"}}
    )
    data = own_cloud() | CREDENTIALS | {"no_cloud": False}
    async with running(tmp_path, monkeypatch, data) as (hass, entry, lan):
        lan.state[None] = {"1": True}
        cloud = hass.data["localtuya"][entry.entry_id].cloud_data
        cloud.device_list[NEW] = {"id": NEW, "name": "Plug", "local_key": KEY1}
        form = await options_flow(hass, entry, "add_device")
        form = await submit(hass, form, {"selected_device": NEW})
        form = await submit(hass, form, filled_in(as_sent(form)))
        assert form.get("step_id") == "device_setup_method", form
        flow = hass.config_entries.options._progress[form["flow_id"]]
        assert flow.dps_strings == ["1 ( value: True )"]


# ------------------------------------------------- corrected and known device IDs
async def test_a_corrected_device_id_is_the_one_that_counts(tmp_path, monkeypatch):
    def answer(path, gateway):
        reply = nothing_known(True)(path, gateway)
        reply["children"][1]["dps_data"] = SPEC
        return reply

    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)
    async with running(tmp_path, monkeypatch, one_gateway(), answer=answer) as (
        hass,
        entry,
        lan,
    ):
        form = await open_add_device(hass, entry)
        form = await submit(hass, form, {"selected_device": "..."})
        typed = filled_in(as_sent(form)) | {
            "friendly_name": "Kitchen",
            "host": HOST1,
            "device_id": NEW2,
            "local_key": KEY1,
            "protocol_version": "3.5",
            "node_id": "a4c1ff",
        }
        form = await submit(hass, form, typed)
        assert form["errors"] == {"base": "sub_device_silent"}, form
        lan.state[NODE] = {"1": True}
        form = await submit(hass, form, typed | {"device_id": NEW, "node_id": NODE})
        assert form.get("step_id") == "device_setup_method", form
        flow = hass.config_entries.options._progress[form["flow_id"]]
        assert (flow.selected_device, flow.nodeID) == (NEW, NODE)
        done = await submit(hass, form, {"next_step_id": "auto_configure_device"})
        assert done["type"] == "create_entry", done
        await settle(hass)
        assert set(entry.data["devices"]) == {C1, NEW}
        assert entry.data["devices"][NEW]["node_id"] == NODE


async def test_a_cleared_node_id_is_forgotten(tmp_path, monkeypatch):
    lan_sees_gateway(monkeypatch)
    monkeypatch.setattr(Interface, "key_proven", True, raising=False)
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, _lan):
        form = await by_hand(hass, entry)
        assert form["errors"] == {"base": "sub_device_silent"}, form
        typed = filled_in(as_sent(form))
        del typed["node_id"]
        form = await submit(hass, form, typed)
        assert form["errors"] == {"base": "empty_dps"}, form


@pytest.mark.parametrize(
    "language, words", [("en", "Fill in the device ID"), ("zh-Hant", "請填寫設備 ID")]
)
async def test_a_blank_device_id_is_pointed_out(tmp_path, monkeypatch, language, words):
    lan_sees_gateway(monkeypatch)
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language=language,
        answer=nothing_known(True),
    ) as (hass, entry, lan):
        lan.state[NODE] = {"1": True}
        connections = len(lan.sessions)
        form = await by_hand(hass, entry, device_id="   ")
        assert form["errors"] == {"device_id": "device_id_required"}, form
        assert words in await text_of(hass, "error.device_id_required", form)
        assert filled_in(as_sent(form))["friendly_name"] == "Kitchen"
        assert len(lan.sessions) == connections


@pytest.mark.parametrize(
    "language, words",
    [("en", "Reconfigure existing device"), ("zh-Hant", "重新設定已加入的設備")],
)
async def test_a_device_that_is_set_up_is_not_added_again(
    tmp_path, monkeypatch, language, words
):
    lan_sees_gateway(monkeypatch)
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language=language,
        answer=nothing_known(True),
    ) as (hass, entry, lan):
        before = copy.deepcopy(dict(entry.data))
        connections = len(lan.sessions)
        form = await by_hand(hass, entry, device_id=f" {C1}")
        assert form["errors"] == {"device_id": "device_already_added"}, form
        assert words in await text_of(hass, "error.device_already_added", form)
        assert await text_of(hass, "step.init.menu_options.edit_device", form) == words
        assert filled_in(as_sent(form))["friendly_name"] == "Kitchen"
        assert len(lan.sessions) == connections
        assert entry.data == before


# ------------------------------------------------------------- protocol "auto"
async def test_auto_is_stored_as_the_version_of_the_running_gateway(
    tmp_path, monkeypatch
):
    lan_sees_gateway(monkeypatch)
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, lan):
        lan.state[NODE] = {"1": True}
        form = await by_hand(hass, entry, "auto")
        assert form.get("step_id") == "device_setup_method", form
        flow = hass.config_entries.options._progress[form["flow_id"]]
        assert flow.device_data["protocol_version"] == "3.5"


@pytest.mark.parametrize(
    "known, version",
    [
        ("connection", "3.5"),
        ("broadcast", "3.4"),
        ("sibling", "3.1"),
        ("nothing", "3.3"),  # the form's own default, as for a new installation
    ],
)
async def test_a_stored_auto_can_be_reconfigured(tmp_path, monkeypatch, known, version):
    lan_sees_gateway(monkeypatch)
    data = two_gateways()
    data["devices"][C1]["protocol_version"] = "auto"
    data["devices"][C2]["protocol_version"] = "3.1" if known == "sibling" else "auto"
    async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
        if known != "connection":
            hass.data["localtuya"][entry.entry_id].devices[HOST1]._interface = None
            seen = {GW1: {"ip": HOST1, "version": "3.4"}}
            discovery = hass.data["localtuya"]["discovery"]
            discovery.devices = seen if known == "broadcast" else {}
        form, values = await open_device(hass, entry)
        assert values["protocol_version"] == version
        assert entry.data["devices"][C1]["protocol_version"] == "auto"
        await save(hass, form, values | {"friendly_name": "Porch"})
        assert entry.data["devices"][C1]["protocol_version"] == version


# ------------------------------------------------------------------- templates
@pytest.fixture
def template_dir(tmp_path, monkeypatch):
    folder = tmp_path / "saved"
    folder.mkdir()
    monkeypatch.setattr(helpers.templates_dir, "__file__", f"{folder}/__init__.py")
    return folder


async def open_templates(hass, entry, lan):
    lan.state[NODE] = {"1": True}
    form = await by_hand(hass, entry)
    return await submit(hass, form, {"next_step_id": "choose_template"})


async def test_a_name_with_a_slash_is_saved_as_a_template_and_read_back(
    tmp_path, monkeypatch, template_dir
):
    lan_sees_gateway(monkeypatch)
    async with running(
        tmp_path, monkeypatch, one_gateway(), answer=nothing_known(True)
    ) as (hass, entry, lan):
        form, values = await open_device(hass, entry)
        typed = {"friendly_name": "Hall 1/2\\3", "export_config": True}
        done = await submit(hass, form, values | typed)
        assert done["type"] == "create_entry", done
        assert [f.name for f in template_dir.iterdir()] == ["Hall_1_2_3.yaml"]

        form = await open_templates(hass, entry, lan)
        form = await submit(hass, form, {"templates": "Hall_1_2_3.yaml"})
        assert form["step_id"] == "configure_device", form
        # Nothing is stored yet that could be saved as a template.
        assert "export_config" not in as_sent(form)
        await save(hass, form, filled_in(as_sent(form)))
        stored = entry.data["devices"][NEW]
        assert stored["node_id"] == NODE
        # A device's main entity has no name; it is not called "None".
        assert not stored["entities"][0].get("friendly_name")


BAD_TEMPLATES = {
    "missing.yaml": None,
    "empty.yaml": "",
    "text.yaml": "just text",
    "mapping.yaml": "switch:\n  id: 1\n  friendly_name: One\n",
    "broken.yaml": "- switch: [",
    "no_id.yaml": "- switch:\n    friendly_name: One\n",
    "no_name.yaml": "- switch:\n    id: 1\n",
    "odd_id.yaml": "- switch:\n    id: one\n    friendly_name: One\n",
    "odd_type.yaml": "- doorbell:\n    id: 1\n    friendly_name: One\n",
    "null.yaml": "- switch:\n",
}


async def test_an_unusable_template_is_said_and_another_can_be_chosen(
    tmp_path, monkeypatch, template_dir
):
    good = "- switch:\n    id: 1\n    friendly_name: One\n"
    (template_dir / "good.yaml").write_text(good)
    lan_sees_gateway(monkeypatch)
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language="zh-Hant",
        answer=nothing_known(True),
    ) as (hass, entry, lan):
        form = await open_templates(hass, entry, lan)
        for name, text in BAD_TEMPLATES.items():
            if text is not None:
                (template_dir / name).write_text(text)
            form = await submit(hass, form, {"templates": name})
            assert form["step_id"] == "choose_template", (name, form)
            assert form["errors"] == {"templates": "template_unusable"}, name
            assert filled_in(as_sent(form))["templates"] == name
        text = await text_of(hass, "error.template_unusable", form)
        assert "無法使用這個範本檔" in text
        form = await submit(hass, form, {"templates": "good.yaml"})
        assert form["step_id"] == "configure_device", form
        await save(hass, form, filled_in(as_sent(form)))
        entities = entry.data["devices"][NEW]["entities"]
        assert [(e["id"], e["friendly_name"]) for e in entities] == [("1", "One")]
