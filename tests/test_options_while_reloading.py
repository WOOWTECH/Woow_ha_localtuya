"""Home Assistant's own options flow and reload: what a reload in between must not do."""

import pytest

from .real_ha import GW1, GW2, HOST1, ACCOUNT1, options_flow, running, settle, submit, two_gateways
from custom_components.localtuya.core.relay_api import RelayError

NEW_TAG = "Nn2Bb3Vv4Cc5"


@pytest.mark.parametrize("step", ["add_relay_gateway", "gateway_key", "add_device"])
async def test_settings_opened_during_a_reload_say_so(tmp_path, monkeypatch, step):
    async with running(tmp_path, monkeypatch, two_gateways()) as (hass, entry, lan):
        options = hass.config_entries.options
        opened_before = await options.async_init(entry.entry_id)
        form = await options_flow(hass, entry, step)
        await settle(hass)
        # The first half of a reload: the runtime is gone, the entry is not back.
        assert await hass.config_entries.async_unload(entry.entry_id)

        menu = await options.async_init(entry.entry_id)
        assert (menu["type"], menu["reason"]) == ("abort", "entry_not_loaded")
        if step == "add_device":
            values = {"next_step_id": step}
            flow_id = opened_before["flow_id"]
        else:
            flow_id = form["flow_id"]
            values = {"gateway_id": GW1, "local_key": "Brand<New>Key$16"}
            if step == "add_relay_gateway":
                values = {"gateway_id": GW1, "account": ACCOUNT1, "tag": NEW_TAG, "host": HOST1}
        result = await options.async_configure(flow_id, values)
        assert (result["type"], result["reason"]) == ("abort", "entry_not_loaded")

        assert await hass.config_entries.async_setup(entry.entry_id)
        await settle(hass)
        assert (await options.async_init(entry.entry_id))["type"] == "menu"


async def test_reloads_do_not_repeat_a_refused_tag(tmp_path, monkeypatch):
    asked = []

    def refuse(path, gateway):
        asked.append((gateway["gateway_id"], gateway["tag"]))
        raise RelayError("verification_failed", 403)

    async with running(tmp_path, monkeypatch, two_gateways(), answer=refuse) as (hass, entry, lan):
        for _ in range(4):
            await hass.data["localtuya"][entry.entry_id].relay.refresh(GW2)
            form = await options_flow(hass, entry, "add_device")
            await settle(hass)
            hass.config_entries.options.async_abort(form["flow_id"])
            assert await hass.config_entries.async_reload(entry.entry_id)
            await settle(hass)
        assert sorted(g for g, _ in asked) == [GW1, GW2]

        form = await options_flow(hass, entry, "add_relay_gateway")
        values = {"gateway_id": GW2, "account": ACCOUNT1, "tag": NEW_TAG, "host": HOST1}
        await submit(hass, form, values)
        await settle(hass)
        assert asked[2:] == [(GW2, NEW_TAG)]
