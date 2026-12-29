"""One key service quota for every home: what asks it, and what happens once it is used up.

Home Assistant, the config entry and the flows are real; the broker's answer,
the LAN and the clock of the broker client are stand-ins (see real_ha).
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.util import dt as dt_util

from custom_components.localtuya import config_flow, diagnostics, relay_support
from custom_components.localtuya.core import relay_api
from custom_components.localtuya.core.relay_api import RelayError

from .real_ha import (
    ACCOUNT1,
    C1,
    C2,
    C3,
    GW1,
    GW2,
    HOST1,
    HOST2,
    KEY1,
    KEY2,
    LOCALTUYA_DIR,
    TAG1,
    TAG2,
    Discovery,
    options_flow,
    running,
    settle,
    submit,
    two_gateways,
)

NEW_CHILD = "bf09plug000000009"
NEW_KEY = "RotatedKey123456"
UPDATE = {"gateway_id": GW1, "account": ACCOUNT1, "tag": TAG1, "host": HOST1}
SETTINGS = ("strings.json", "translations/en.json", "translations/zh-Hant.json")


class Service:
    """The key service: `refuse` is the set of paths this month's quota refuses."""

    def __init__(self):
        self.asked = []
        self.refuse = set()
        self.available_at = dt_util.utcnow() + timedelta(days=3)
        self.keys = {GW1: KEY1, GW2: KEY2}
        self.children = {
            GW1: [(C1, "a4c101"), (C2, "a4c102")],
            GW2: [(C3, "a4c103")],
        }

    def take(self):
        asked, self.asked = self.asked, []
        return sorted(asked)

    def __call__(self, path, gateway):
        gw_id = gateway["gateway_id"]
        self.asked.append((path, gw_id))
        if path in self.refuse:
            left = (self.available_at - dt_util.utcnow()).total_seconds()
            raise RelayError("monthly_quota", 503, left, self.available_at)
        full = path == "/v1/onboard"
        return {
            "ok": True,
            "gateway": {
                "id": gw_id,
                "local_key": self.keys[gw_id],
                **({"name": "Hub", "online": True} if full else {}),
            },
            "children": [
                {
                    "id": dev_id,
                    "node_id": node,
                    **({"name": f"Plug {node}", "online": True} if full else {}),
                    **({"category": "cz"} if full else {}),
                    **({"dps_data": {"1": {"id": 1, "code": "switch"}}} if full else {}),
                }
                for dev_id, node in self.children[gw_id]
            ],
        }


@pytest.fixture
def service():
    return Service()


@pytest.fixture
def clock(monkeypatch):
    """The time both the broker client and the key refresher read."""
    state = SimpleNamespace(now=1000.0)
    fake_time = SimpleNamespace(monotonic=lambda: state.now)
    monkeypatch.setattr(relay_api, "time", fake_time)
    monkeypatch.setattr(relay_support, "time", fake_time)
    seen = {
        gw: {"ip": host, "gwId": gw, "version": "3.5"}
        for gw, host in ((GW1, HOST1), (GW2, HOST2))
    }
    monkeypatch.setattr(Discovery, "seed", seen)
    return state


def listed(form):
    (field,) = [
        value
        for key, value in form["data_schema"].schema.items()
        if str(key) == "selected_device"
    ]
    return {option["value"] for option in field.config["options"]}


async def close(hass, form):
    hass.config_entries.options.async_abort(form["flow_id"])
    await settle(hass)


async def failing(hass, entry, dev_id):
    """A sub-device's connection says that the stored key no longer works."""
    devices = hass.data["localtuya"][entry.entry_id].devices.values()
    device = next(d for d in devices if d.id == dev_id and d.is_subdevice)
    device._interface.local_key = device._interface.real_local_key  # not proven
    await device._update_local_key()
    await settle(hass)


async def finish_onboarding(hass, form):
    """Submit the gateway form and follow the progress step to its outcome."""
    manager = hass.config_entries.options
    step = await manager.async_configure(form["flow_id"], UPDATE)
    while step["type"] in ("progress", "progress_done"):
        await settle(hass)
        step = await manager.async_configure(form["flow_id"])
    return step


# ------------------------------------------------------------- the one-time link
async def test_only_adding_and_a_failing_key_ask_the_key_service(
    tmp_path, monkeypatch, service, clock
):
    async with running(
        tmp_path, monkeypatch, two_gateways(), answer=service
    ) as (hass, entry, lan):
        lan.state["a4c109"] = {"1": False}
        assert service.take() == []  # Home Assistant started
        assert await hass.config_entries.async_reload(entry.entry_id)
        await settle(hass)
        assert service.take() == []

        menu = await hass.config_entries.options.async_init(entry.entry_id)
        await settle(hass)
        await close(hass, menu)
        for step in (
            "add_relay_gateway",
            "edit_device",
            "gateway_key",
            "remove_relay_gateway",
        ):
            await close(hass, await options_flow(hass, entry, step))
        await diagnostics.async_get_config_entry_diagnostics(hass, entry)
        assert service.take() == []  # looking around is free

        # Add a device: what was paired in the app a moment ago is there.
        full = [("/v1/onboard", GW1), ("/v1/onboard", GW2)]
        light = [("/v1/refresh", GW1), ("/v1/refresh", GW2)]
        service.children[GW1].append((NEW_CHILD, "a4c109"))
        form = await options_flow(hass, entry, "add_device")
        assert form["errors"] == {} and NEW_CHILD in listed(form)
        assert service.take() == full
        await close(hass, form)
        clock.now += 60
        service.children[GW2].append((NEW_CHILD[::-1], "a4c110"))
        form = await options_flow(hass, entry, "add_device")
        assert {NEW_CHILD, NEW_CHILD[::-1]} <= listed(form)
        assert service.take() == [full[1], *light]
        await close(hass, form)

        # Update a gateway: that one, once; saving it reloads and asks nothing.
        form = await options_flow(hass, entry, "add_relay_gateway")
        form = await finish_onboarding(hass, form)
        assert form["step_id"] == "relay_gateway_confirm", form
        await submit(hass, form, {})
        await settle(hass)
        assert NEW_CHILD in entry.data["devices"]
        assert service.take() == [("/v1/onboard", GW1)]

        # Paired again: the light question is enough, also right after a restart.
        service.keys[GW1] = NEW_KEY
        await failing(hass, entry, C1)
        assert service.take() == [("/v1/refresh", GW1)]
        keys = {i: d["local_key"] for i, d in entry.data["devices"].items()}
        assert keys == {C1: NEW_KEY, C2: NEW_KEY, NEW_CHILD: NEW_KEY, C3: KEY2}


# ----------------------------------------------------------- the quota is used up
@pytest.mark.parametrize(
    "zone, shown", [("Asia/Taipei", "20:00"), ("America/New_York", "07:00")]
)
async def test_a_refused_update_saves_nothing_and_says_when(
    tmp_path, monkeypatch, service, clock, zone, shown
):
    service.refuse = {"/v1/onboard"}
    day = service.available_at = datetime(2027, 1, 1, 12, tzinfo=dt_util.UTC)
    async with running(
        tmp_path, monkeypatch, two_gateways(), answer=service
    ) as (hass, entry, _lan):
        await hass.config.async_set_time_zone(zone)
        before = dict(entry.data)
        form = await options_flow(hass, entry, "add_relay_gateway")
        form = await finish_onboarding(hass, form)

        assert (form["type"], form["step_id"]) == ("form", "add_relay_gateway")
        assert form["errors"] == {"base": "monthly_quota"}
        date = form["description_placeholders"]["available"]
        assert date == f"{day:%Y-%m-%d} {shown}"
        assert dict(entry.data) == before
        for name in SETTINGS:
            texts = json.loads((LOCALTUYA_DIR / name).read_text("utf-8"))
            for flow in ("config", "options"):
                assert date in texts[flow]["error"]["monthly_quota"].format(
                    available=date
                )


def test_the_date_is_rounded_up_to_the_minute(monkeypatch):
    """The minute it names must not be refused once more."""
    monkeypatch.setattr(dt_util, "DEFAULT_TIME_ZONE", dt_util.UTC)
    at = datetime(2027, 1, 31, 23, 59, 30, tzinfo=dt_util.UTC)
    assert relay_support.quota_date(at) == "2027-02-01 00:00"
    assert relay_support.quota_date(at.replace(second=0)) == "2027-01-31 23:59"
    assert relay_support.quota_date(None) == ""


async def test_the_background_is_silent_until_the_date(
    tmp_path, monkeypatch, service, clock
):
    async with running(
        tmp_path, monkeypatch, two_gateways(), answer=service
    ) as (hass, entry, _lan):
        service.refuse = {"/v1/onboard"}
        form = await options_flow(hass, entry, "add_device")
        assert form["errors"] == {"base": "monthly_quota_list"}
        date = relay_support.quota_date(service.available_at)
        assert form["description_placeholders"]["available"] == date
        for name in SETTINGS:
            texts = json.loads((LOCALTUYA_DIR / name).read_text("utf-8"))
            assert "{available}" in texts["options"]["error"]["monthly_quota_list"]
        await close(hass, form)
        # The two gateways were asked about together, before the first refusal.
        assert {path for path, _ in service.take()} == {"/v1/onboard"}

        # The other gateways' key refresh has a reserve of its own...
        service.keys[GW1] = NEW_KEY
        await failing(hass, entry, C1)
        assert service.take() == [("/v1/refresh", GW1)]
        assert entry.data["devices"][C1]["local_key"] == NEW_KEY

        # ...until that is refused too. Then nothing is asked, whatever happens.
        service.refuse.add("/v1/refresh")
        await failing(hass, entry, C3)
        assert service.take() == [("/v1/refresh", GW2)]
        for _ in range(2 * 24):
            clock.now += 3600
            await failing(hass, entry, C1)
            await failing(hass, entry, C3)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await settle(hass)
        await failing(hass, entry, C3)
        form = await options_flow(hass, entry, "add_device")
        assert form["errors"] == {"base": "monthly_quota_list"}
        await close(hass, form)
        assert service.take() == []

        # The date has come: it works again by itself.
        service.refuse = set()
        service.keys[GW2] = NEW_KEY
        clock.now += 24 * 3600
        await failing(hass, entry, C3)
        assert service.take() == [("/v1/refresh", GW2)]
        assert entry.data["devices"][C3]["local_key"] == NEW_KEY


async def test_typing_the_key_works_while_the_quota_is_used_up(
    tmp_path, monkeypatch, service, clock
):
    service.refuse = {"/v1/onboard", "/v1/refresh"}
    async with running(
        tmp_path, monkeypatch, two_gateways(), answer=service
    ) as (hass, entry, _lan):
        await close(hass, await options_flow(hass, entry, "add_device"))
        service.take()
        form = await options_flow(hass, entry, "gateway_key")
        values = {"gateway_id": GW1, "local_key": NEW_KEY}
        step = await submit(hass, form, values)
        while step["type"] in ("progress", "progress_done"):
            await settle(hass)
            step = await hass.config_entries.options.async_configure(form["flow_id"])
        await settle(hass)
        assert entry.data["devices"][C1]["local_key"] == NEW_KEY, step
        assert service.take() == []


async def test_setup_keeps_the_gateways_accepted_before_the_quota_ran_out(
    tmp_path, monkeypatch, service, clock
):
    data = two_gateways()
    async with running(tmp_path, monkeypatch, data, answer=service) as (
        hass,
        entry,
        _lan,
    ):
        await hass.config_entries.async_remove(entry.entry_id)
        await settle(hass)
        flows = hass.config_entries.flow

        async def add(form, values):
            step = await flows.async_configure(form["flow_id"], values)
            while step["type"] in ("progress", "progress_done"):
                await settle(hass)
                step = await flows.async_configure(form["flow_id"])
            return step

        # Refused from the start: the form again, and no entry.
        service.refuse = {"/v1/onboard"}
        form = await flows.async_init("localtuya", context={"source": "user"})
        form = await add(form, UPDATE)
        assert form["errors"] == {"base": "monthly_quota"}
        assert form["description_placeholders"]["available"]
        assert hass.config_entries.async_entries("localtuya") == []

        service.refuse = set()
        menu = await add(form, UPDATE)
        assert menu["step_id"] == "gateway_added"
        service.refuse = {"/v1/onboard"}
        form = await flows.async_configure(menu["flow_id"], {"next_step_id": "gateway"})
        second = {**UPDATE, "gateway_id": GW2, "tag": TAG2, "host": HOST2}
        menu = await add(form, second)
        assert (menu["type"], menu["step_id"]) == ("menu", "gateway_quota")
        assert menu["menu_options"] == ["finish"]
        assert menu["description_placeholders"]["available"]
        for name in SETTINGS:
            steps = json.loads((LOCALTUYA_DIR / name).read_text("utf-8"))["config"]
            step = steps["step"]["gateway_quota"]
            assert "{available}" in step["description"] and step["menu_options"]

        done = await flows.async_configure(menu["flow_id"], {"next_step_id": "finish"})
        await settle(hass)
        assert done["type"] == "create_entry"
        (saved,) = hass.config_entries.async_entries("localtuya")
        assert [g["gateway_id"] for g in saved.data["gateways"]] == [GW1]
        assert set(saved.data["devices"]) == {C1, C2}
