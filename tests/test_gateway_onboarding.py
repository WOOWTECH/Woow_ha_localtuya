"""Helpers behind 'onboard a gateway and all its sub-devices by IP'."""

import logging
from unittest.mock import AsyncMock, Mock

from custom_components.localtuya import gateway_config_from_subdevice
from custom_components.localtuya.config_flow import nudge_subdevice_dps
from custom_components.localtuya.core import pytuya
from custom_components.localtuya.core.helpers import (
    discovered_from_gateway,
    find_discovered_by_ip,
    gateway_children,
    sleep_time_for_category,
)

GW = "bf00gateway000000001"
KEY = "gatewaylocalkey1"
CLOUD = {
    GW: {"id": GW, "name": "Living room hub", "local_key": KEY, "category": "wg2"},
    "bf01bulb": {"id": "bf01bulb", "name": "CCT bulb", "local_key": KEY, "node_id": "a4c1000000000001", "category": "dj"},
    "bf02switch": {"id": "bf02switch", "name": "Wall switch", "local_key": KEY, "node_id": "a4c1000000000002", "category": "kg"},
    "bf03ir": {"id": "bf03ir", "name": "TV remote", "local_key": KEY, "node_id": "ir01", "category": "infrared_tv"},
    "bf04other": {"id": "bf04other", "name": "Other hub's sensor", "local_key": "otherkey00000000", "node_id": "a4c1000000000009", "category": "wsdcg"},
    "bf05wifi": {"id": "bf05wifi", "name": "Wi-Fi plug", "local_key": "plugkey000000000", "category": "cz"},
    "bf06explicit": {"id": "bf06explicit", "name": "Explicit child", "local_key": "rotatedkey000000", "node_id": "a4c1000000000006", "category": "dj", "gateway_id": GW},
    "bf07foreign": {"id": "bf07foreign", "name": "Same key, other gw", "local_key": KEY, "node_id": "a4c1000000000007", "category": "dj", "gateway_id": "bf99othergw"},
}
DISCOVERED = {
    GW: {"ip": "192.168.1.50", "gwId": GW, "version": "3.3", "productKey": "keyabc"},
    "bf05wifi": {"ip": "192.168.1.51", "gwId": "bf05wifi", "version": "3.3"},
}


# Two gateways as RelayCloudApi shapes them: every child carries its gateway's
# key AND an explicit gateway_id; the gateways themselves have gateway_id None.
GW2 = "bf00gateway000000002"
KEY2 = "gatewaylocalkey2"


def _relay_child(dev_id, gateway_id, key, node_id, category="dj"):
    return {
        "id": dev_id,
        "name": dev_id,
        "local_key": key,
        "node_id": node_id,
        "category": category,
        "gateway_id": gateway_id,
    }


RELAY_TWO_GATEWAYS = {
    GW: {"id": GW, "name": "Hub A", "local_key": KEY, "category": "wg2", "gateway_id": None},
    GW2: {"id": GW2, "name": "Hub B", "local_key": KEY2, "category": "wg2", "gateway_id": None},
    "ra1": _relay_child("ra1", GW, KEY, "a4c1000000000a01"),
    "ra2": _relay_child("ra2", GW, KEY, "a4c1000000000a02", "pir"),
    "ra_ir": _relay_child("ra_ir", GW, KEY, "ir0a", "infrared_tv"),
    # Explicit id wins over a stale key.
    "ra_stale": _relay_child("ra_stale", GW, "oldkey0000000000", "a4c1000000000a03"),
    "rb1": _relay_child("rb1", GW2, KEY2, "a4c1000000000b01"),
    "rb_ir": _relay_child("rb_ir", GW2, KEY2, "ir0b", "infrared_ac"),
    # Same key as gateway A but explicitly gateway B's: B's child, never A's.
    "rb_samekey": _relay_child("rb_samekey", GW2, KEY, "a4c1000000000b02"),
}


def test_two_relay_gateways_split_their_children_exactly():
    a = gateway_children(GW, RELAY_TWO_GATEWAYS)
    b = gateway_children(GW2, RELAY_TWO_GATEWAYS)

    assert set(a) == {"ra1", "ra2", "ra_stale"}
    assert set(b) == {"rb1", "rb_samekey"}
    assert not set(a) & set(b)
    # Infrared remotes are never children, and a gateway is never anyone's child.
    assert not {"ra_ir", "rb_ir", GW, GW2} & (set(a) | set(b))


def test_explicit_gateway_id_wins_over_a_matching_key():
    """A child that points at gateway B while its key equals gateway A's."""
    assert "rb_samekey" not in gateway_children(GW, RELAY_TWO_GATEWAYS)
    assert "rb_samekey" in gateway_children(GW2, RELAY_TWO_GATEWAYS)
    # ...and the reverse: pointing at A with a key that matches nobody.
    assert "ra_stale" in gateway_children(GW, RELAY_TWO_GATEWAYS)
    assert "ra_stale" not in gateway_children(GW2, RELAY_TWO_GATEWAYS)


def test_key_match_is_only_the_fallback_for_children_without_gateway_id():
    devices = dict(RELAY_TWO_GATEWAYS)
    devices["legacy_b"] = {"id": "legacy_b", "local_key": KEY2, "node_id": "a4c1000000000c01", "category": "dj"}
    devices["legacy_none"] = _relay_child("legacy_none", None, KEY2, "a4c1000000000c02")
    devices["orphan"] = {"id": "orphan", "local_key": "nobodykey0000000", "node_id": "a4c1000000000c03"}

    assert {"legacy_b", "legacy_none"} <= set(gateway_children(GW2, devices))
    for gw_id in (GW, GW2):
        assert "orphan" not in gateway_children(gw_id, devices)
    assert not {"legacy_b", "legacy_none"} & set(gateway_children(GW, devices))


def test_each_relay_gateway_hands_its_children_its_own_address():
    disc_a = discovered_from_gateway("192.168.1.50", GW, "3.3", None, gateway_children(GW, RELAY_TWO_GATEWAYS))
    disc_b = discovered_from_gateway("192.168.1.51", GW2, "3.4", None, gateway_children(GW2, RELAY_TWO_GATEWAYS))

    assert {d["ip"] for d in disc_a.values()} == {"192.168.1.50"}
    assert {d["gateway_id"] for d in disc_a.values()} == {GW}
    assert {d["ip"] for d in disc_b.values()} == {"192.168.1.51"}
    assert {d["gateway_id"] for d in disc_b.values()} == {GW2}
    assert {d["version"] for d in disc_b.values()} == {"3.4"}


def test_find_discovered_by_ip():
    assert find_discovered_by_ip(DISCOVERED, "192.168.1.50")["gwId"] == GW
    assert find_discovered_by_ip(DISCOVERED, "192.168.1.99") is None
    assert find_discovered_by_ip(None, "192.168.1.50") is None


def test_gateway_children_by_key_and_explicit_gateway_id():
    assert set(gateway_children(GW, CLOUD)) == {"bf01bulb", "bf02switch", "bf06explicit"}
    assert gateway_children("nope", CLOUD) == {}


def test_children_inherit_the_gateway_address_and_version():
    disc = discovered_from_gateway("192.168.1.50", GW, "3.3", "keyabc", gateway_children(GW, CLOUD))
    bulb = disc["bf01bulb"]
    assert bulb["ip"] == "192.168.1.50"
    assert bulb["gwId"] == "bf01bulb"  # the child's own id, never the gateway's
    assert bulb["version"] == "3.3"
    assert bulb["node_id"] == "a4c1000000000001"
    assert bulb["gateway_id"] == GW


def test_gateway_connection_uses_the_broadcast_version():
    """Children are often listed as 3.4 while the hub speaks 3.3."""
    child = {"host": "192.168.1.50", "device_id": "bf01bulb", "protocol_version": "3.4", "node_id": "a4c1"}
    assert gateway_config_from_subdevice(child, DISCOVERED)["protocol_version"] == "3.3"
    assert gateway_config_from_subdevice(child, None)["protocol_version"] == "3.4"
    assert child["protocol_version"] == "3.4"  # the child's own config is untouched


def test_sleep_time_only_for_battery_categories():
    for category in ("pir", "mcs", "wsdcg", "wxkg"):
        assert sleep_time_for_category(category) > 0
    for category in ("dj", "kg", ""):
        assert sleep_time_for_category(category) == 0


def _logger():
    logger = pytuya.ContextualLogger()
    logger.set_logger(logging.getLogger(__name__), "bf00", False, "test")
    return logger


async def test_nudge_returns_what_the_gateway_pushes():
    iface = Mock()
    iface.update_dps = AsyncMock()
    iface.dps_cache = {"a4c1": {"20": True, "22": 500}}

    assert await nudge_subdevice_dps(iface, "a4c1", _logger(), wait=0) == {"20": True, "22": 500}
    assert iface.update_dps.await_args.kwargs["cid"] == "a4c1"


async def test_nudge_asks_again_when_nothing_was_pushed():
    iface = Mock()
    iface.update_dps = AsyncMock(side_effect=TimeoutError("no reply"))
    iface.dps_cache = {}
    iface.status = AsyncMock(return_value={"1": True})

    assert await nudge_subdevice_dps(iface, "a4c1", _logger(), wait=0) == {"1": True}
