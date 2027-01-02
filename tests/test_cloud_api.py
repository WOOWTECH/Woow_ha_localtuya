"""The user's own Tuya cloud account, over real HTTP to a local stand-in."""

import asyncio
import contextlib
import gc
import json
import logging

import aiohttp
import pytest
from aiohttp import web

from custom_components.localtuya.config_flow import onboard_gateway_children
from custom_components.localtuya.core.cloud_api import TuyaCloudApi

from .real_ha import (
    _CREATE_TASK,
    _RUNNING_LOOP,
    C1,
    options_flow,
    running,
    settle,
    submit,
)
from .test_flow_messages import text_of
from .test_setup_screens import own_cloud

USER_ID = "my-long-user-id"
ACCOUNT = {"region": "us", "client_id": "my-client-id", "user_id": USER_ID}
ACCOUNT |= {"client_secret": "my-client-secret", "no_cloud": False}

TOKEN, DEVICES = "/v1.0/token", f"/v1.0/users/{USER_ID}/devices"
SPECS = f"/v1.1/devices/{C1}/specifications"
PROPERTIES = f"/v2.0/cloud/thing/{C1}/shadow/properties"
MODEL = f"/v2.0/cloud/thing/{C1}/model"

PAGE = "<html>"  # what a proxy or an outage sends instead of JSON
REFUSED = {"success": False, "code": 1010, "msg": "token invalid"}
NO_PERMISSION = {"success": False, "code": 28841002, "msg": "No permissions"}


def ok(result):
    return {"success": True, "result": result}


# JSON, but not what a token request is answered with.
ODD_TOKENS = [
    ["maintenance"],
    {"success": True},
    {"success": False},
    ok([]),
    ok({}),
    ok({"access_token": None, "expire_time": 7200}),
    ok({"access_token": "live-token", "expire_time": None}),
    ok({"access_token": "live-token", "expire_time": float("inf")}),
    ok({"access_token": "維護中", "expire_time": 7200}),  # cannot be sent back
]

# JSON, but not a list of devices.
ODD_LISTS = [
    ["maintenance"],
    {"success": True},
    {"success": False},
    ok(None),
    ok({}),
    ok({"list": []}),
    ok([{"id": "bfnew"}, "maintenance"]),
]


def all_answers():
    model = {"abilityId": 1, "code": "switch", "accessMode": "rw"}
    model["typeSpec"] = {"type": "bool"}
    return {
        TOKEN: ok({"access_token": "live-token", "expire_time": 7200}),
        DEVICES: ok([{"id": C1, "name": "Hall"}]),
        SPECS: ok({"functions": [{"dp_id": 1, "code": "switch", "type": "Boolean"}]}),
        PROPERTIES: ok({"properties": [{"dp_id": 1, "code": "switch", "value": True}]}),
        MODEL: ok(
            {"model": json.dumps({"services": [{"properties": [model]}]})},
        ),
    }


@contextlib.asynccontextmanager
async def tuya_cloud(monkeypatch):
    """Yield (answers by path, the paths asked so far)."""
    # The shared test harness replaces these once a test calls init().
    monkeypatch.setattr(asyncio, "create_task", _CREATE_TASK)
    monkeypatch.setattr(asyncio, "get_running_loop", _RUNNING_LOOP)
    answers, asked = all_answers(), []

    async def answer(request):
        asked.append(request.path)
        reply = answers[request.path]
        if request.path != TOKEN and request.headers["access_token"] != "live-token":
            reply = REFUSED
        if reply == PAGE:
            return web.Response(text=PAGE, content_type="text/html")
        return web.json_response(reply)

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
        yield answers, asked
    finally:
        await runner.cleanup()


# --------------------------------------------------------- nothing secret logged
@pytest.mark.parametrize("page_for", [TOKEN, DEVICES])
async def test_a_web_page_at_startup_logs_no_user_id(
    tmp_path, monkeypatch, caplog, page_for
):
    caplog.set_level(logging.DEBUG)
    async with tuya_cloud(monkeypatch) as (answers, asked):
        answers[page_for] = PAGE
        data = own_cloud() | ACCOUNT
        async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
            await cloud_asked(hass, entry, asked, page_for)
            assert entry.state.value == "loaded"
            gc.collect()  # a failed task reports itself when it is dropped
            await settle(hass)
    assert asked[-1] == page_for
    secrets = [ACCOUNT[name] for name in ("client_id", "client_secret", "user_id")]
    assert not [secret for secret in [*secrets, "live-token"] if secret in caplog.text]
    assert "No usable answer from the cloud: ContentTypeError" in caplog.text
    only_warning(caplog, "could not be reached")


async def cloud_asked(hass, entry, asked, path):
    """Wait until the connection that starts with the entry is done."""
    for _ in range(200):
        if path in asked and not entry._background_tasks:
            break
        await asyncio.sleep(0.01)
    await settle(hass)


def only_warning(caplog, words):
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and "cloud_api" in r.name
    ]
    assert len(warnings) == 1 and words in warnings[0], warnings
    # Not even the ends of the user id, which start the other lines.
    assert USER_ID[:3] not in warnings[0] and USER_ID[-3:] not in warnings[0]


@pytest.mark.parametrize(
    "path, reply, words",
    [
        (TOKEN, REFUSED, "Error 1010: token invalid"),
        (DEVICES, NO_PERMISSION, "Error 28841002: No permissions"),
        *((TOKEN, odd, "could not be reached") for odd in ODD_TOKENS),
        *((DEVICES, odd, "could not be reached") for odd in ODD_LISTS),
    ],
)
async def test_the_warning_at_startup_has_no_part_of_the_user_id(
    tmp_path, monkeypatch, caplog, path, reply, words
):
    async with tuya_cloud(monkeypatch) as (answers, asked):
        answers[path] = reply
        data = own_cloud() | ACCOUNT
        async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
            await cloud_asked(hass, entry, asked, path)
            assert entry.state.value == "loaded"
            gc.collect()  # a failed task reports itself when it is dropped
            await settle(hass)
    assert "Traceback" not in caplog.text
    only_warning(caplog, words)


async def test_a_timeout_logs_no_user_id(monkeypatch, caplog):
    def refuse(self, url, **kwargs):
        raise aiohttp.ConnectionTimeoutError(f"Connection timeout to host {url}")

    caplog.set_level(logging.DEBUG)
    async with tuya_cloud(monkeypatch):
        api = TuyaCloudApi("us", "my-client-id", "my-client-secret", USER_ID)
        assert await api.async_get_access_token() == "ok"
        monkeypatch.setattr(aiohttp.ClientSession, "get", refuse)
        assert await api.async_get_devices_list() is None
    assert USER_ID not in caplog.text
    assert "ConnectionTimeoutError" in caplog.text


# ------------------------------------------------------------- an expired token
async def test_an_expired_token_is_renewed_once_for_all(monkeypatch):
    async with connected(monkeypatch) as (api, answers, asked):
        api._token_expire_time = 0
        assert "accessMode" in (await api.async_get_device_functions(C1))["1"]
        assert asked[0] == TOKEN
        assert sorted(asked) == sorted([TOKEN, SPECS, PROPERTIES, MODEL])


@pytest.mark.parametrize("instead", [PAGE, REFUSED, *ODD_TOKENS])
async def test_a_failed_renewal_is_not_repeated_by_those_who_waited(
    monkeypatch, instead
):
    async with connected(monkeypatch) as (api, answers, asked):
        api._token_expire_time = 0
        answers[TOKEN] = instead
        async with asyncio.timeout(5):
            assert await api.async_get_device_functions(C1) == {}
        await asyncio.sleep(0.1)  # whoever still waits would ask now
        assert asked == [TOKEN]

        # The next attempt asks again.
        answers[TOKEN] = all_answers()[TOKEN]
        assert "accessMode" in (await api.async_get_device_functions(C1))["1"]


async def test_a_cancelled_renewal_is_taken_over(monkeypatch):
    async with connected(monkeypatch) as (api, answers, asked):
        api._token_expire_time = 0
        first = asyncio.ensure_future(api.async_get_device_specifications(C1))
        second = asyncio.ensure_future(api.async_get_device_specifications(C1))
        while not api._token_lock.locked():
            await asyncio.sleep(0)
        first.cancel()
        async with asyncio.timeout(5):
            assert (await second)[1] == "ok"


# --------------------------------------------------------- an unusable device list
@pytest.mark.parametrize("instead", ODD_LISTS)
async def test_an_unusable_device_list_keeps_the_devices_known(monkeypatch, instead):
    async with connected(monkeypatch) as (api, answers, asked):
        known = dict(api.device_list)
        assert C1 in known
        api._last_devices_update = 0
        answers[DEVICES] = instead
        assert await api.async_get_devices_list(force_update=True) is None
        assert api.device_list == known
        assert asked == [DEVICES]

        # It does not count as an update: the next attempt asks again.
        answers[DEVICES] = ok([{"id": "bfnew"}])
        assert await api.async_get_devices_list(force_update=True) == "ok"
        assert set(api.device_list) == {C1, "bfnew"}
        assert asked == [DEVICES, DEVICES]


# ------------------------------------------------------ descriptions of a device
@contextlib.asynccontextmanager
async def connected(monkeypatch):
    async with tuya_cloud(monkeypatch) as (answers, asked):
        api = TuyaCloudApi("us", "my-client-id", "my-client-secret", USER_ID)
        assert await api.async_connect() == (True, "ok")
        asked.clear()
        yield api, answers, asked


@pytest.mark.parametrize("missing", [SPECS, PROPERTIES, MODEL])
@pytest.mark.parametrize("instead", [PAGE, REFUSED])
async def test_only_what_did_not_answer_is_asked_again(monkeypatch, missing, instead):
    async with connected(monkeypatch) as (api, answers, asked):
        whole = await api.async_get_device_functions(C1)
        assert {"value", "type", "accessMode"} <= set(whole["1"])
        assert sorted(asked) == sorted([SPECS, PROPERTIES, MODEL])

    async with connected(monkeypatch) as (api, answers, asked):
        answers[missing] = instead
        part = await api.async_get_device_functions(C1)
        assert part and part != whole
        # Not one call more in the same attempt.
        assert sorted(asked) == sorted([SPECS, PROPERTIES, MODEL])

        # Still no answer: what is known already stays, also with a new list.
        asked.clear()
        # Fetched a moment ago, so it is not asked for again.
        assert await api.async_get_devices_list(force_update=True) == "ok"
        assert asked == []
        api.device_list[C1] = {"id": C1}
        assert await api.async_get_device_functions(C1) == part
        assert asked == [missing]

        answers[missing] = all_answers()[missing]
        asked.clear()
        assert await api.async_get_device_functions(C1) == whole
        assert api.device_list[C1]["dps_data"] == whole
        assert asked == [missing]

        # Complete now: nothing more is asked.
        asked.clear()
        assert await api.async_get_device_functions(C1) == whole
        assert asked == []


async def test_an_expired_subscription_is_an_answer(monkeypatch):
    async with connected(monkeypatch) as (api, answers, asked):
        answers[PROPERTIES] = NO_PERMISSION
        known = await api.async_get_device_functions(C1)
        assert known and "28841002" in api.device_list[C1]["localtuya_note"]
        asked.clear()
        assert await api.async_get_device_functions(C1) == known
        assert asked == []


# ------------------------------------------------- adding a gateway without a list
@pytest.mark.parametrize(
    "page_for, reply, error",
    [
        (TOKEN, PAGE, "cloud_unreachable"),
        (TOKEN, ok([]), "cloud_unreachable"),
        (DEVICES, PAGE, "cloud_unreachable"),
        *((DEVICES, odd, "cloud_unreachable") for odd in ODD_LISTS),
        (TOKEN, REFUSED, "authentication_failed"),
        (DEVICES, NO_PERMISSION, "device_list_failed"),
        (DEVICES, ok([]), "gateway_not_in_cloud"),
    ],
)
@pytest.mark.parametrize("list_known", [False, True])
async def test_adding_a_gateway_names_what_went_wrong_at_the_cloud(
    tmp_path, monkeypatch, page_for, reply, error, list_known
):
    async with tuya_cloud(monkeypatch) as (answers, asked):
        if not list_known:  # else it worked at startup, and no longer does
            answers[page_for] = reply
        data = own_cloud() | ACCOUNT
        async with running(
            tmp_path, monkeypatch, data, language="zh-Hant"
        ) as (hass, entry, _lan):
            await cloud_asked(hass, entry, asked, TOKEN)
            cloud = hass.data["localtuya"][entry.entry_id].cloud_data
            assert bool(cloud.device_list) is list_known
            answers[page_for] = reply
            cloud._last_devices_update = 0
            if page_for == TOKEN:
                cloud._token_expire_time = 0

            flow = await options_flow(hass, entry, "add_gateway")
            await submit(hass, flow, {"host": "192.168.1.50", "gwId": "bfunknown"})
            await settle(hass)
            form = await hass.config_entries.options.async_configure(flow["flow_id"])
            assert form["errors"] == {"base": error}, form
            text = await text_of(hass, f"error.{error}", form)
            if reply in (REFUSED, NO_PERMISSION):
                assert f"Error {reply['code']}: {reply['msg']}" in text


async def test_a_gateway_missing_from_a_list_just_fetched_is_not_in_the_cloud(
    tmp_path, monkeypatch
):
    async with tuya_cloud(monkeypatch) as (_answers, asked):
        data = own_cloud() | ACCOUNT
        async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
            await cloud_asked(hass, entry, asked, DEVICES)
            asked.clear()
            result = await onboard_gateway_children(
                hass,
                hass.data["localtuya"][entry.entry_id],
                "192.168.1.50",
                "bfunknown",
                None,
            )
            assert result == {"error": "gateway_not_in_cloud", "gw_id": "bfunknown"}
            assert asked == []
