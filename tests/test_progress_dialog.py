"""The outcome of a background step reaches a browser that starts listening late.

Home Assistant announces the end of a progress step once, on its event bus. The
frontend subscribes only after it has got the answer that opened the step, so an
outcome found at once used to be announced to nobody and the dialog kept its spinner.
"""

import asyncio
from datetime import timedelta

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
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


async def as_the_browser(hass, flows, form, values, late=LATE):
    """Submit a form, start listening `late`, and return what the dialog ends on."""
    step = await flows.async_configure(form["flow_id"], values)
    assert step["type"] == "progress"
    await asyncio.sleep(late)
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


@pytest.mark.parametrize("others", [0, 1])
async def test_a_browser_that_listens_after_the_end_is_told_too(
    tmp_path, monkeypatch, others
):
    """The answer took longer to arrive than the step lasted (here: 1 s and 0 s).

    `others` listen already: another tab, or the connection this browser just lost.
    """
    async with running(
        tmp_path, monkeypatch, two_gateways(), answer=refused_at_once
    ) as (hass, entry, _lan):
        form = await options_flow(hass, entry, "add_relay_gateway")
        flows = hass.config_entries.options
        for _ in range(others):
            hass.bus.async_listen(EVENT_DATA_ENTRY_FLOW_PROGRESSED, lambda event: None)
        shown = await as_the_browser(hass, flows, form, FOUR, late=1)
        assert shown["errors"] == {"base": "monthly_quota"}


async def test_a_browser_that_listens_in_time_is_told_once(tmp_path, monkeypatch):
    """Each announcement makes the browser fetch the step, so none may be spare."""
    told = []
    async with running(
        tmp_path, monkeypatch, two_gateways(), answer=refused_at_once
    ) as (hass, entry, _lan):
        monkeypatch.setattr(config_flow, "PROGRESS_MIN_SECONDS", 0.2)
        form = await options_flow(hass, entry, "add_relay_gateway")
        flows = hass.config_entries.options
        await flows.async_configure(form["flow_id"], FOUR)

        async def listener(event):
            told.append(event.data["flow_id"])

        hass.bus.async_listen(EVENT_DATA_ENTRY_FLOW_PROGRESSED, listener)
        await asyncio.sleep(1)  # a slow line: the fetch has not arrived yet
        assert told == [form["flow_id"]]
        shown = await flows.async_configure(form["flow_id"])
        assert shown["errors"] == {"base": "monthly_quota"}
        # Seen: whoever starts listening now is not told about it any more.
        hass.bus.async_listen(EVENT_DATA_ENTRY_FLOW_PROGRESSED, listener)
        await asyncio.sleep(0.6)
        assert len(told) == 1


async def test_closing_the_dialog_ends_the_wait_for_it(tmp_path, monkeypatch):
    async with running(
        tmp_path, monkeypatch, two_gateways(), answer=refused_at_once
    ) as (hass, entry, _lan):
        form = await options_flow(hass, entry, "add_relay_gateway")
        flows = hass.config_entries.options
        await flows.async_configure(form["flow_id"], FOUR)
        await settle(hass)

        def waiting():
            return [t for t in asyncio.all_tasks() if "progress end" in t.get_name()]

        assert len(waiting()) == 1
        flows.async_abort(form["flow_id"])
        await settle(hass)
        assert not waiting()


@pytest.mark.parametrize("ends", ["cancelled", "in time", "before"])
async def test_nothing_waits_for_a_browser_while_home_assistant_stops(
    tmp_path, monkeypatch, ends
):
    """The step is cancelled by the stop, ends by itself during it, or had ended."""
    release = asyncio.Event()
    if ends == "before":
        release.set()

    async def check(*args):
        await release.wait()
        return "key_not_accepted"

    def waiting():
        return [t for t in asyncio.all_tasks() if "progress end" in t.get_name()]

    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, _lan):
        monkeypatch.setattr(config_flow, "typed_key_error", check)
        form = await options_flow(hass, entry, "gateway_key")
        values = {"gateway_id": GW1, "local_key": KEY2}
        await hass.config_entries.options.async_configure(form["flow_id"], values)
        await asyncio.sleep(0.1)  # not settle(): it would wait for the step to end
        assert len(waiting()) == (ends == "before")
        if ends == "in time":
            hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, callback(lambda event: release.set())
            )
    assert not waiting()


async def test_fetching_a_form_again_neither_clears_nor_submits_it(
    tmp_path, monkeypatch
):
    """A browser told twice fetches twice; a fetch has no input, a submit has {}."""

    async def onboarded(hass, url, record, live):
        return {
            "devices": {},
            "fails": {},
            "gw_name": "Hub",
            "gw_id": GW1,
            "host": HOST1,
            "version": "3.5",
            "total": 0,
            "children": [],
            "gateway": {"local_key": KEY2},
        }

    async with running(
        tmp_path, monkeypatch, two_gateways(), answer=refused_at_once
    ) as (hass, entry, _lan):
        flows = hass.config_entries.options
        form = await options_flow(hass, entry, "add_relay_gateway")
        await flows.async_configure(form["flow_id"], FOUR)
        await settle(hass)
        first = await flows.async_configure(form["flow_id"])
        assert first["errors"] == {"base": "monthly_quota"}
        again = await flows.async_configure(form["flow_id"])
        assert again["errors"] == {"base": "monthly_quota"}

        monkeypatch.setattr(config_flow, "onboard_relay_gateway", onboarded)
        await flows.async_configure(form["flow_id"], FOUR)
        await settle(hass)
        before = dict(entry.data)
        for _ in range(2):
            confirm = await flows.async_configure(form["flow_id"])
            assert confirm["step_id"] == "relay_gateway_confirm", confirm
        assert dict(entry.data) == before
        flows.async_abort(form["flow_id"])


async def test_fetching_the_legacy_summary_again_does_not_add_its_devices(
    tmp_path, monkeypatch
):
    async def onboarded(*args):
        device = {"friendly_name": "Kitchen", "node_id": "a4c105"}
        return {
            "devices": {"bf05new0000000005": device},
            "fails": {},
            "gw_name": "Hub",
            "gw_id": GW1,
            "host": HOST1,
            "version": "3.5",
            "total": 1,
        }

    data = {**two_gateways(), "region": "eu", "client_id": "", "client_secret": ""}
    del data["cloud_mode"], data["relay_url"], data["gateways"]
    data["user_id"] = ""
    async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
        monkeypatch.setattr(config_flow, "onboard_gateway_children", onboarded)
        flows = hass.config_entries.options
        form = await options_flow(hass, entry, "add_gateway")
        await flows.async_configure(form["flow_id"], {"host": HOST1, "gwId": GW1})
        await settle(hass)
        for _ in range(2):
            summary = await flows.async_configure(form["flow_id"])
            assert summary["step_id"] == "confirm_gateway", summary
        assert "bf05new0000000005" not in entry.data["devices"]
        flows.async_abort(form["flow_id"])
