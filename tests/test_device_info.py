"""How a sub-device is placed under its gateway in the device registry."""

from unittest.mock import Mock

import pytest

from . import *
from custom_components.localtuya import entity as entity_module
from custom_components.localtuya.switch import LocalTuyaSwitch

CHILD = {
    **DEVICE_CONFIG,
    "device_id": "childdevice000000001",
    "node_id": "a4c138aabbccddee",
    "entities": [
        {"id": "1", "friendly_name": None, "platform": "switch", "icon": ""}
    ],
}
GATEWAY_ID = "gatewaydevice0000001"
PARENT = ("localtuya", f"local_{GATEWAY_ID}")


def device_info_of(monkeypatch, has_via_device_id, registered=True, **device):
    """device_info of a sub-device entity, and the registry lookup it made."""
    registry = Mock()
    registry.async_get_device_by_identifier.return_value = (
        Mock(id="parent-device-id") if registered else None
    )
    monkeypatch.setattr(entity_module, "_HAS_VIA_DEVICE_ID", has_via_device_id)
    monkeypatch.setattr(entity_module.dr, "async_get", lambda hass: registry)

    tuya_device = Mock(
        entry_id="entry1", is_subdevice=True, parent_gateway_id=GATEWAY_ID
    )
    tuya_device.id = CHILD["device_id"]
    for name, value in device.items():
        setattr(tuya_device, name, value)

    info = LocalTuyaSwitch(tuya_device, CHILD, "1").device_info
    return info, registry.async_get_device_by_identifier


def link(info):
    # A dict on older HA, a dataclass since 2026.12, which refuses dict-style access.
    fields = info if isinstance(info, dict) else info.as_dict()
    return {
        key: fields[key] for key in ("via_device", "via_device_id") if fields.get(key)
    }


def test_older_ha_links_by_identifier(monkeypatch):
    info, lookup = device_info_of(monkeypatch, has_via_device_id=False)

    assert link(info) == {"via_device": PARENT}
    lookup.assert_not_called()


def test_newer_ha_links_by_the_gateway_device_id(monkeypatch):
    info, lookup = device_info_of(monkeypatch, has_via_device_id=True)

    assert link(info) == {"via_device_id": "parent-device-id"}
    lookup.assert_called_once_with(PARENT, "entry1")


def test_newer_ha_leaves_the_link_alone_until_the_gateway_is_registered(monkeypatch):
    info, _ = device_info_of(monkeypatch, has_via_device_id=True, registered=False)

    assert link(info) == {}


@pytest.mark.parametrize("has_via_device_id", [False, True])
@pytest.mark.parametrize(
    "device",
    [
        {"is_subdevice": False},
        # No gateway device to sit under: never a sibling instead.
        {"parent_gateway_id": None},
    ],
)
def test_no_link_for_a_device_that_has_no_parent(
    monkeypatch, has_via_device_id, device
):
    info, _ = device_info_of(monkeypatch, has_via_device_id, **device)

    assert link(info) == {}
