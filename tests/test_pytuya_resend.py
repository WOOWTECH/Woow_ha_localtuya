"""The request sent again after a change of query style is the caller's own."""

import asyncio

import pytest

from .loopback_hub import SUBDEVICES, LoopbackHub
from custom_components.localtuya.core import pytuya

_CREATE_TASK = asyncio.create_task
_RUNNING_LOOP = asyncio.get_running_loop


@pytest.fixture(autouse=True)
def real_loop(monkeypatch):
    monkeypatch.setattr(asyncio, "create_task", _CREATE_TASK)
    monkeypatch.setattr(asyncio, "get_running_loop", _RUNNING_LOOP)
    monkeypatch.setattr(pytuya, "TIMEOUT_REPLY", 0.5)


async def test_the_sub_device_list_query_is_resent_as_asked():
    """A 3.3 hub answers "data unvalid", which switches to type_0d and resends."""
    key = "gatewaylocalkey1"
    async with LoopbackHub(key) as hub:
        protocol = await pytuya.connect(
            "127.0.0.1", "bf00gateway000000001", key, "3.3", False, port=hub.port
        )
        try:
            await protocol.subdevices_query()
        finally:
            await protocol.close()

    assert protocol.dev_type == "type_0d"  # the resend did happen
    first, again = hub.sent(SUBDEVICES)
    assert again["reqType"] == first["reqType"] == "subdev_online_stat_query"
    assert again["data"] == first["data"]
