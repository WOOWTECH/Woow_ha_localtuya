"""The outcome of a background step reaches a browser that starts listening late.

Home Assistant announces the end of a progress step once, on its event bus. The
frontend subscribes only after it has got the answer that opened the step, so an
outcome found at once used to be announced to nobody and the dialog kept its spinner.
"""

import asyncio
from datetime import timedelta

import pytest
from homeassistant.data_entry_flow import EVENT_DATA_ENTRY_FLOW_PROGRESSED
from homeassistant.util import dt as dt_util

from custom_components.localtuya import config_flow
from custom_components.localtuya.core.relay_api import RelayError

from .real_ha import (
    ACCOUNT1,
    GW1,
    HOST1,
    KEY2,
    TAG1,
    options_flow,
    running,
    settle,
    two_gateways,
)

AS_SHIPPED = config_flow.PROGRESS_MIN_SECONDS
LATE = 1.5  # seconds between the answer and the browser listening, on a slow line
FOUR = {"gateway_id": GW1, "account": ACCOUNT1, "tag": TAG1, "host": HOST1}


def refused_at_once(path, gateway):
    raise RelayError(
        "monthly_quota", 503, 86400, dt_util.utcnow() + timedelta(days=1)
    )


async def as_the_browser(hass, flows, form, values):
    """Submit a form, start listening `LATE`, and return what the dialog ends on."""
    step = await flows.async_configure(form["flow_id"], values)
    assert step["type"] == "progress"
    await asyncio.sleep(LATE)
    told = asyncio.Event()

    async def listener(event):
        if event.data["flow_id"] == form["flow_id"]:
            told.set()

    stop = hass.bus.async_listen(EVENT_DATA_ENTRY_FLOW_PROGRESSED, listener)
    try:
        await asyncio.wait_for(told.wait(), 5)
    except asyncio.TimeoutError:
        pytest.fail("the dialog stays on its spinner")
    finally:
        stop()
    return await flows.async_configure(form["flow_id"])


@pytest.mark.parametrize("form_name", ["first setup", "add_relay_gateway"])
async def test_an_immediate_quota_refusal_is_shown(tmp_path, monkeypatch, form_name):
    async with running(
        tmp_path, monkeypatch, two_gateways(), answer=refused_at_once
    ) as (hass, entry, _lan):
        monkeypatch.setattr(config_flow, "PROGRESS_MIN_SECONDS", AS_SHIPPED)
        if form_name == "first setup":
            await hass.config_entries.async_remove(entry.entry_id)
            await settle(hass)
            flows = hass.config_entries.flow
            form = await flows.async_init("localtuya", context={"source": "user"})
        else:
            flows = hass.config_entries.options
            form = await options_flow(hass, entry, form_name)
        shown = await as_the_browser(hass, flows, form, FOUR)
        assert shown["errors"] == {"base": "monthly_quota"}
        assert shown["description_placeholders"]["available"]


async def test_an_immediate_answer_about_a_typed_key_is_shown(tmp_path, monkeypatch):
    async def refused(*args):
        return "key_not_accepted"

    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, _lan):
        monkeypatch.setattr(config_flow, "PROGRESS_MIN_SECONDS", AS_SHIPPED)
        monkeypatch.setattr(config_flow, "typed_key_error", refused)
        form = await options_flow(hass, entry, "gateway_key")
        values = {"gateway_id": GW1, "local_key": KEY2}
        shown = await as_the_browser(hass, hass.config_entries.options, form, values)
        assert shown["errors"] == {"base": "key_not_accepted"}


async def test_an_immediate_failure_of_the_legacy_form_is_shown(tmp_path, monkeypatch):
    async def failed(*args):
        return {"error": "unknown", "gw_id": GW1, "ex": "refused"}

    data = {**two_gateways(), "region": "eu", "client_id": "", "client_secret": ""}
    del data["cloud_mode"], data["relay_url"], data["gateways"]
    data["user_id"] = ""
    async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
        monkeypatch.setattr(config_flow, "PROGRESS_MIN_SECONDS", AS_SHIPPED)
        monkeypatch.setattr(config_flow, "onboard_gateway_children", failed)
        form = await options_flow(hass, entry, "add_gateway")
        values = {"host": HOST1, "gwId": GW1}
        shown = await as_the_browser(hass, hass.config_entries.options, form, values)
        assert shown["errors"] == {"base": "unknown"}
