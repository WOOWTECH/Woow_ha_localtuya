"""An entity whose stored settings cannot be used, next to ones that can."""

import copy
import logging

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.localtuya.const import CONF_DEFAULT_VALUE

from .real_ha import C1, C2, KEY1, running, settle, two_gateways

CLIMATE = {"platform": "climate", "hvac_mode_dp": "4"}
CLIMATE |= {"hvac_mode_set": {"cool": "cold", "heat": "hot"}}
NUMBER = {"platform": "number", "min_value": 0, "max_value": 50, "step_size": 1}


@pytest.mark.parametrize(
    ("good", "bad", "error"),
    [
        (CLIMATE, {"hvac_mode_set": "cool,heat"}, "AttributeError"),
        (CLIMATE, {"hvac_mode_set": ["cool", "heat"]}, "AttributeError"),
        (NUMBER, {CONF_DEFAULT_VALUE: "25度"}, "ValueError"),
    ],
)
async def test_one_bad_entity_leaves_the_others(
    tmp_path, monkeypatch, caplog, good, bad, error
):
    data = two_gateways()
    platform = good["platform"]
    for dev_id, dps in ((C1, ["2", "3", "5"]), (C2, ["2"])):
        data["devices"][dev_id]["entities"] += [
            {"id": dp, "friendly_name": f"Part {dp}", **copy.deepcopy(good)}
            for dp in dps
        ]
    data["devices"][C1]["entities"][2] |= bad
    stored = copy.deepcopy(data)

    async with running(tmp_path, monkeypatch, data) as (hass, entry, _lan):
        await settle(hass)
        names = [f"{platform}.hall_part_2", f"{platform}.hall_part_5"]
        names.append(f"{platform}.stairs_part_2")
        assert sorted(hass.states.async_entity_ids(platform)) == names
        registry = er.async_get(hass)
        ids = [registry.async_get(name).unique_id for name in names]
        assert ids == [f"local_{C1}_2", f"local_{C1}_5", f"local_{C2}_2"]
        # The other platforms, and what is stored, are as they were.
        assert len(hass.states.async_entity_ids("switch")) == 3
        assert entry.data["devices"] == stored["devices"]

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in errors]
    message = errors[0].getMessage()
    assert "Hall" in message and f"{platform} of DP 3," in message and error in message
    assert C1 not in message and errors[0].exc_info
    assert KEY1 not in caplog.text
