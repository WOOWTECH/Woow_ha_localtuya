"""Adding a sub-device by hand: a wrong gateway key, or a sub-device that is silent.

The real protocol client talks to a simulated gateway on the loopback address.
The live connection to the gateway is lost, so the flow opens one of its own.
"""

import asyncio
import contextlib
import errno
import json
import socket
import time

import pytest

from custom_components.localtuya import config_flow, coordinator
from custom_components.localtuya.config_flow import (
    CannotConnect,
    EmptyDpsList,
    GatewayNotProven,
    onboarding_failure_code,
)
from custom_components.localtuya.core import pytuya

from .loopback_hub import LoopbackHub
from .real_ha import C1, HOST1, KEY1, options_flow, running, submit
from .test_flow_messages import NODE, lan_sees_gateway, one_gateway, text_of
from .test_silent_sub_device import by_hand, nothing_known, suggested

CONNECT = pytuya.connect
WAIT_FUTURE = pytuya.MessageDispatcher.wait_future
OTHER_KEY = "anotherlocalkey1"
VERSIONS = ["3.3", "3.4", "3.5"]


@contextlib.asynccontextmanager
async def lost_gateway(tmp_path, monkeypatch, hub, language="en"):
    """The entry is loaded; its gateway connection is gone and does not return."""

    async def to_the_hub(host, *args, **kwargs):
        return await CONNECT("127.0.0.1", *args, port=hub.port, **kwargs)

    async def no_way(*args, **kwargs):
        raise OSError("no route")

    async def shorter(self, future, seqno, cmd, timeout=5):
        return await WAIT_FUTURE(self, future, seqno, cmd, min(timeout, 0.6))

    lan_sees_gateway(monkeypatch)
    async with running(
        tmp_path,
        monkeypatch,
        one_gateway(),
        language=language,
        answer=nothing_known(True),
    ) as (hass, entry, _lan):
        monkeypatch.setattr(coordinator, "pytuya_connect", no_way)
        monkeypatch.setattr(config_flow.pytuya, "connect", to_the_hub)
        monkeypatch.setattr(config_flow, "LIVE_GATEWAY_WAIT", 0)
        # Shorter than a reply may take, as in real life: 5 s against 25 s.
        monkeypatch.setattr(config_flow, "DETECT_TIMEOUT", 0.4)
        monkeypatch.setattr(pytuya.MessageDispatcher, "wait_future", shorter)
        gateway = hass.data["localtuya"][entry.entry_id].devices[HOST1]
        gateway._interface.is_connected = False
        gateway.disconnected("lost")
        yield hass, entry


@pytest.mark.parametrize("typed", [{}, {"manual_dps_strings": "1,2"}])
@pytest.mark.parametrize("refuses", ["close", "silent"])
@pytest.mark.parametrize("version", VERSIONS)
async def test_a_wrong_key_is_named(tmp_path, monkeypatch, version, refuses, typed):
    async with LoopbackHub(OTHER_KEY, version, {NODE: {}}, refuses=refuses) as hub:
        async with lost_gateway(tmp_path, monkeypatch, hub, "zh-Hant") as (hass, entry):
            form = await by_hand(hass, entry, version, **typed)
            assert form["errors"] == {"base": "gateway_not_proven"}, form
            text = await text_of(hass, "error.gateway_not_proven", form)
            assert "本地金鑰" in text and "未知" not in text


async def test_a_wrong_key_with_an_automatic_version(tmp_path, monkeypatch):
    async with LoopbackHub(OTHER_KEY, "3.5", {NODE: {}}) as hub:
        async with lost_gateway(tmp_path, monkeypatch, hub) as (hass, entry):
            form = await by_hand(hass, entry, "auto", manual_dps_strings="0,1")
            assert form["errors"] == {"base": "gateway_not_proven"}, form
            assert not hub._writers  # every connection it opened is closed


@pytest.mark.parametrize("version", VERSIONS)
async def test_a_good_key_is_not_blamed(tmp_path, monkeypatch, version):
    async with LoopbackHub(KEY1, version, {NODE: {}}, mute=[NODE]) as hub:
        async with lost_gateway(tmp_path, monkeypatch, hub) as (hass, entry):
            form = await by_hand(hass, entry, version)
            assert form["errors"] == {"base": "sub_device_silent"}, form
            text = await text_of(hass, "error.sub_device_silent", form)
            assert "key" not in text and "operate it once" in text


@pytest.mark.parametrize("typed_version", ["same", "auto"])
@pytest.mark.parametrize("version", VERSIONS)
async def test_typed_numbers_add_a_silent_sub_device(
    tmp_path, monkeypatch, version, typed_version
):
    async with LoopbackHub(KEY1, version, {NODE: {}}, mute=[NODE]) as hub:
        async with lost_gateway(tmp_path, monkeypatch, hub) as (hass, entry):
            asked = version if typed_version == "same" else "auto"
            typed = {"manual_dps_strings": "1；7;"}
            form = await by_hand(hass, entry, asked, **typed)
            assert form.get("step_id") == "device_setup_method", form
            flow = hass.config_entries.options._progress[form["flow_id"]]
            assert flow.device_data["protocol_version"] == version
            assert flow.device_data["manual_dps_strings"] == "1,7"


async def test_a_gateway_that_does_not_accept_connections(tmp_path, monkeypatch):
    async def never(*args, **kwargs):
        raise TimeoutError

    async with LoopbackHub(KEY1, "3.5") as hub:
        async with lost_gateway(tmp_path, monkeypatch, hub) as (hass, entry):
            monkeypatch.setattr(config_flow.pytuya, "connect", never)
            started = time.monotonic()
            form = await by_hand(hass, entry, "3.5", manual_dps_strings="1")
            assert form["errors"] == {"base": "cannot_connect"}, form
            assert time.monotonic() - started < 5


async def refused(*args, **kwargs):
    """A real connection to a port nobody listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return await CONNECT("127.0.0.1", *args[1:], port=port, **kwargs)


async def no_route(*args, **kwargs):
    raise OSError(errno.EHOSTUNREACH, "No route to host")


async def no_such_name(*args, **kwargs):
    raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")


async def no_answer(*args, **kwargs):
    await asyncio.sleep(30)


@pytest.mark.parametrize("version", ["3.3", "auto"])
@pytest.mark.parametrize("node", ["", NODE])
@pytest.mark.parametrize("connect", [refused, no_route, no_such_name, no_answer])
async def test_an_address_that_cannot_be_reached(
    tmp_path, monkeypatch, connect, node, version
):
    async with LoopbackHub(KEY1, "3.3") as hub:
        async with lost_gateway(tmp_path, monkeypatch, hub, "zh-Hant") as (hass, entry):
            monkeypatch.setattr(config_flow.pytuya, "connect", connect)
            form = await by_hand(hass, entry, version, node_id=node)
            assert form["errors"] == {"base": "cannot_connect"}, form
            text = await text_of(hass, "error.cannot_connect", form)
            assert "無法連線到設備" in text and "Errno" not in text


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("typed_version", ["same", "auto"])
@pytest.mark.parametrize(
    "key, behaviour",
    [(OTHER_KEY, {}), (OTHER_KEY, {"refuses": "silent"}), (KEY1, {"mute": [None]})],
)
async def test_a_wifi_device_that_was_reached_is_not_called_unreachable(
    tmp_path, monkeypatch, key, behaviour, version, typed_version
):
    async with LoopbackHub(key, version, {None: {}}, **behaviour) as hub:
        async with lost_gateway(tmp_path, monkeypatch, hub, "zh-Hant") as (hass, entry):
            asked = version if typed_version == "same" else "auto"
            form = await by_hand(hass, entry, asked, node_id="")
            assert hub.connections
            if key == OTHER_KEY and asked == "3.3":
                # It answers what it cannot read: "data unvalid", no data points.
                assert form["errors"] == {"base": "empty_dps"}, form
                return
            assert form["errors"] == {"base": "device_no_answer"}, form
            text = await text_of(hass, "error.device_no_answer", form)
            for words in ("本地金鑰", "通訊協定版本", "「自動偵測」", "休眠"):
                assert words in text
            assert "未知" not in text and "確認 IP" not in text


async def test_a_refusal_after_a_connection_is_not_called_unreachable(
    tmp_path, monkeypatch
):
    """The address is right then; the device may allow one client only."""
    async with LoopbackHub(KEY1, "3.3", {None: {}}, mute=[None]) as hub:
        async with lost_gateway(tmp_path, monkeypatch, hub) as (hass, entry):
            answers = [config_flow.pytuya.connect]

            async def once(*args, **kwargs):
                return await (answers.pop() if answers else refused)(*args, **kwargs)

            async def nothing(self, cid=None):
                return {}

            monkeypatch.setattr(config_flow.pytuya, "connect", once)
            monkeypatch.setattr(pytuya.TuyaProtocol, "detect_available_dps", nothing)
            form = await by_hand(hass, entry, "auto", node_id="")
            assert hub.connections == 1 and not answers
            assert form["errors"] == {"base": "unknown"}, form


def test_the_reason_in_the_gateway_summary():
    unanswered = GatewayNotProven()
    unanswered.__cause__ = TimeoutError()
    assert onboarding_failure_code(unanswered) == "timeout"
    assert onboarding_failure_code(GatewayNotProven()) == "empty_dps"
    assert onboarding_failure_code(EmptyDpsList()) == "empty_dps"
    assert onboarding_failure_code(CannotConnect()) == "cannot_connect"
    for cause, code in ((TimeoutError(), "timeout"), (OSError(), "cannot_connect")):
        unreached = CannotConnect()
        unreached.__cause__ = cause
        assert onboarding_failure_code(unreached) == code


async def test_a_cleared_field_stays_empty_after_an_error(tmp_path, monkeypatch):
    data = one_gateway()
    stored = {"reset_dpids": "18,19", "scan_interval": 30, "device_sleep_time": 60}
    data["devices"][C1] |= {**stored, "manual_dps_strings": "9"}
    async with running(tmp_path, monkeypatch, data, answer=nothing_known(True)) as (
        hass,
        entry,
        _lan,
    ):
        form = await options_flow(hass, entry, "edit_device")
        form = await submit(hass, form, {"selected_device": C1})
        assert {name: suggested(form, name) for name in stored} == stored
        change = {
            "friendly_name": "Hall",
            "host": HOST1,
            "local_key": KEY1,
            "protocol_version": "3.5",
            "enable_debug": False,
            "entities": suggested(form, "entities"),
            "scan_interval": 45,
            "manual_dps_strings": "x",
        }
        form = await submit(hass, form, change)
        assert form["errors"] == {"manual_dps_strings": "manual_dps_invalid"}, form
        assert suggested(form, "manual_dps_strings") == "x"
        assert suggested(form, "scan_interval") == 45
        assert suggested(form, "reset_dpids") is None
        assert suggested(form, "device_sleep_time") is None
        kept = json.loads(json.dumps(entry.data["devices"][C1]))
        assert kept["reset_dpids"] == "18,19"  # nothing is stored yet
