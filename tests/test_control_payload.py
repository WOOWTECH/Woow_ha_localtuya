"""Control requests must carry a timestamp without corrupting identity fields."""

import json

import pytest

from custom_components.localtuya.core import pytuya


@pytest.mark.parametrize("version", [3.3, 3.4, 3.5])
@pytest.mark.parametrize("child", [False, True])
async def test_control_timestamp_and_target(version, child, monkeypatch):
    monkeypatch.setattr(pytuya.time, "time", lambda: 1796371200.75)
    listener = pytuya.EmptyListener()
    protocol = pytuya.TuyaProtocol(
        "fixture_gateway", "0123456789abcdef", version, False, listener
    )
    dps = {"201": '{"control":"study"}'}
    cid = "fixture_child" if child else None

    message = protocol._generate_payload(pytuya.CMDType.CONTROL, dps, nodeId=cid)
    payload = json.loads(message.payload)

    assert payload["t"] == (1796371200 if version >= 3.4 else "1796371200")
    body = payload["data"] if version >= 3.4 else payload
    assert body["dps"] == dps
    assert body.get("cid") == cid
    if version == 3.3 and not child:
        assert payload["uid"] == "fixture_gateway"
    else:
        assert "uid" not in payload
    assert message.cmd == (
        pytuya.CMDType.CONTROL_NEW if version >= 3.4 else pytuya.CMDType.CONTROL
    )
