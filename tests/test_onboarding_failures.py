"""Keep partial gateway imports useful when a child cannot be configured."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.localtuya import config_flow


async def onboard(monkeypatch, cloud, outcomes):
    async def validate(runtime, device):
        result = outcomes[device["device_id"]]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(config_flow, "validate_input", validate)
    hass = SimpleNamespace(config_entries=Mock(async_entries=lambda domain: []))
    discovered = {
        device_id: {"ip": "192.0.2.10", "version": "3.5"}
        for device_id in cloud
    }
    return await config_flow.setup_localtuya_devices(
        hass, SimpleNamespace(), discovered, cloud, log_fails=True
    )


def child(category="wsdcg", **extra):
    return {"name": "Test child", "category": category, "local_key": "fixture-key-only", **extra}


VALID_DPS = {"dps_strings": ["1 ( code: temp_current , value: 230 )"], "protocol_version": "3.5"}


@pytest.mark.parametrize(
    "error,code",
    [
        (config_flow.EmptyDpsList(), "empty_dps"),
        (TimeoutError(), "timeout"),
        (config_flow.CannotConnect(), "cannot_connect"),
        (config_flow.InvalidAuth(), "invalid_auth"),
        (RuntimeError("secret=DoNotPrintThis123"), "read_failed"),
    ],
)
async def test_failure_has_nonempty_safe_reason(monkeypatch, caplog, error, code):
    _, fails = await onboard(monkeypatch, {"failed": child()}, {"failed": error})
    failure = fails["failed"]
    assert isinstance(failure["reason"], str) and failure["reason"].strip()
    assert failure["reason_code"] == code
    assert "DoNotPrintThis123" not in json.dumps(fails) + caplog.text


@pytest.mark.parametrize(
    "error,code",
    [
        (config_flow.EmptyDpsList(), "specs_unavailable"),
        (TimeoutError(), "timeout"),
        (config_flow.CannotConnect(), "cannot_connect"),
        (config_flow.InvalidAuth(), "invalid_auth"),
    ],
)
async def test_withheld_specs_do_not_hide_a_connection_problem(monkeypatch, error, code):
    cloud = {"failed": child(specs_unavailable=True)}
    _, fails = await onboard(monkeypatch, cloud, {"failed": error})
    assert fails["failed"]["reason_code"] == code


async def test_bad_child_metadata_does_not_discard_healthy_sibling(monkeypatch):
    cloud = {
        "bad-spec": child(dps_data={"1": {"type": "Integer", "values": "not json"}}),
        "healthy": child(),
    }
    devices, fails = await onboard(monkeypatch, cloud, {k: VALID_DPS for k in cloud})
    assert set(devices) == {"healthy"}
    assert fails["bad-spec"]["reason_code"] == "invalid_metadata"
    assert "not json" not in json.dumps(fails)


async def test_unsupported_mapping_is_distinct_from_offline_hint(monkeypatch):
    cloud = {"thermostat": child("bmwk", online=False)}
    devices, fails = await onboard(monkeypatch, cloud, {"thermostat": VALID_DPS})
    assert devices == {}
    assert fails["thermostat"]["reason_code"] == "no_entity_mapping"
    assert fails["thermostat"]["cloud_online"] is False
    assert fails["thermostat"]["category"] == "bmwk"
    assert "offline" not in fails["thermostat"]["reason"].lower()


async def test_failure_log_omits_sensitive_device_name(monkeypatch, caplog):
    cloud = {"failed": child(name="Bedroom #DoNotPrintThis123")}
    await onboard(monkeypatch, cloud, {"failed": TimeoutError()})
    assert "DoNotPrintThis123" not in caplog.text
    assert "timeout" in caplog.text
