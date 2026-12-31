"""Relay mode, 3.4 / 3.5: a gateway that refuses the stored key gets a new one asked.

The real coordinator and protocol talk to the hub in loopback_hub over TCP; only
the broker is the fake. It takes a moment to answer, as a real one does.
"""

import asyncio
import functools
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.core import HomeAssistant

from . import fake_relay_api as fake
from .loopback_hub import LoopbackHub
from custom_components.localtuya import coordinator, relay_support
from custom_components.localtuya.const import DOMAIN
from custom_components.localtuya.coordinator import HassLocalTuyaData
from custom_components.localtuya.core import pytuya
from custom_components.localtuya.core.pytuya.cipher import AESCipher

# The shared test harness replaces these once a test calls init().
_CREATE_TASK = asyncio.create_task
_RUNNING_LOOP = asyncio.get_running_loop

OLD_KEY, NEW_KEY = fake.KEY1, "newgatewaykey001"
CHILD, NODE = "bf01bulb000000001", "a4c101"


class SlowRelayApi(fake.FakeRelayCloudApi):
    async def async_refresh_gateway(self, gateway_id):
        await asyncio.sleep(0.05)
        await super().async_refresh_gateway(gateway_id)


@pytest.fixture(autouse=True)
def real_loop(monkeypatch):
    monkeypatch.setattr(asyncio, "create_task", _CREATE_TASK)
    monkeypatch.setattr(asyncio, "get_running_loop", _RUNNING_LOOP)
    # Reconnect at once, and do not wait five seconds on a hub that stays silent.
    monkeypatch.setattr(coordinator, "reconnect_delay", lambda *a, **k: 0.01)
    monkeypatch.setattr(coordinator, "CONNECT_RETRY_DELAY", 0)
    wait_for = pytuya.MessageDispatcher.wait_for

    async def soon(self, seqno, cmd, timeout=0.2):
        return await wait_for(self, seqno, cmd, timeout)

    monkeypatch.setattr(pytuya.MessageDispatcher, "wait_for", soon)


def relay_data(version, key=OLD_KEY):
    child = {
        "device_id": CHILD,
        "friendly_name": "Bulb",
        "host": "127.0.0.1",
        "local_key": key,
        "protocol_version": version,
        "node_id": NODE,
        "gateway_id": fake.GW1,
        "dps_strings": ["1 (value: True)"],
        "entities": [],
    }
    gateway = {
        "gateway_id": fake.GW1,
        "account": fake.ACCOUNT,
        "tag": fake.TAG1,
        "host": "127.0.0.1",
    }
    return {
        "cloud_mode": "relay",
        "relay_url": "https://broker.example.test",
        "gateways": [gateway],
        "devices": {CHILD: child},
    }


def runtime(data, broker_key):
    """A loaded entry: the shared gateway connection and its one sub-device."""
    broker = fake.FakeBroker()
    broker.add_gateway(
        fake.GW1,
        fake.ACCOUNT,
        fake.TAG1,
        broker_key,
        "Hub",
        [fake.child(CHILD, NODE)],
    )
    hass = HomeAssistant("")
    entry = SimpleNamespace(entry_id="e1", data=data, title="t")
    hass.config_entries = Mock()
    hass.config_entries.async_update_entry.side_effect = lambda e, data: setattr(
        e, "data", data
    )
    api = SlowRelayApi(
        broker,
        data["relay_url"],
        relay_support.gateway_records(data["gateways"]),
    )
    refresher = relay_support.RelayKeyRefresher(api) if data.get("cloud_mode") else None
    hass.data[DOMAIN] = {"e1": HassLocalTuyaData(api, {}, refresher)}
    config = data["devices"][CHILD]
    gateway = coordinator.TuyaDevice(hass, entry, config, True)
    child = coordinator.TuyaDevice(hass, entry, config)
    child.gateway = gateway
    gateway.sub_devices[NODE] = child
    return SimpleNamespace(
        broker=broker, api=api, entry=entry, hass=hass, gateway=gateway, child=child
    )


def aim_at(monkeypatch, hub):
    connect = functools.partial(pytuya.connect, port=hub.port)
    monkeypatch.setattr(coordinator, "pytuya_connect", connect)


async def until(condition, seconds=5.0):
    for _ in range(int(seconds / 0.02)):
        if condition():
            return True
        await asyncio.sleep(0.02)
    return False


@pytest.mark.parametrize("refuses", ["close", "silent"])
@pytest.mark.parametrize("version", ["3.4", "3.5"])
async def test_a_refused_key_is_replaced_from_the_broker(monkeypatch, version, refuses):
    async with LoopbackHub(NEW_KEY, version, refuses=refuses) as hub:
        aim_at(monkeypatch, hub)
        run = runtime(relay_data(version), NEW_KEY)
        connecting = asyncio.ensure_future(run.gateway.async_connect())
        try:
            assert await until(
                lambda: run.entry.data["devices"][CHILD]["local_key"] == NEW_KEY
            ), f"the key never changed ({hub.refused} handshakes refused)"
            assert run.api.refresh_calls == [fake.GW1]
            assert hub.refused >= coordinator.HANDSHAKE_FAILURES_BEFORE_REFRESH
        finally:
            connecting.cancel()
            await run.gateway.close()

        # What the reload of the entry does: new objects from the stored data.
        fresh = runtime(run.entry.data, NEW_KEY)
        try:
            await fresh.gateway.async_connect()
            assert await until(lambda: fresh.child._status == {"1": True})
            assert fresh.gateway.connected and fresh.api.refresh_calls == []
        finally:
            await fresh.gateway.close()


@pytest.mark.parametrize("version", ["3.4", "3.5"])
async def test_a_hub_that_keeps_refusing_the_right_key_costs_one_question(
    monkeypatch, version
):
    """A hub already at its client limit refuses like one with a changed key."""
    async with LoopbackHub("anotherkey000001", version) as hub:
        aim_at(monkeypatch, hub)
        run = runtime(relay_data(version), OLD_KEY)  # the broker: nothing changed
        connecting = asyncio.ensure_future(run.gateway.async_connect())
        try:
            assert await until(lambda: hub.refused >= 12)
            assert run.api.refresh_calls == [fake.GW1]
            assert run.entry.data["devices"][CHILD]["local_key"] == OLD_KEY
            run.hass.config_entries.async_update_entry.assert_not_called()
        finally:
            connecting.cancel()
            await run.gateway.close()


class Clock:
    now = 1000.0

    def monotonic(self):
        return self.now


async def long_unstable(run, monkeypatch):
    """Weeks of failures with an unchanged key: the next question is hours away."""
    clock = Clock()
    monkeypatch.setattr(relay_support, "time", clock)
    refresher = run.hass.data[DOMAIN]["e1"].relay
    for _ in range(3 * 24 * 60):
        await refresher.refresh(fake.GW1, OLD_KEY, was_working=True)
        clock.now += 60
    while clock.now < refresher._quiet_until[fake.GW1]:
        clock.now += 60
    await refresher.refresh(fake.GW1, OLD_KEY)
    clock.now += 600
    left = refresher._quiet_until[fake.GW1] - clock.now
    assert left > 5 * 3600
    run.api.refresh_calls.clear()


@pytest.fixture
def no_delay(monkeypatch):
    async def at_once(self, gateway_id):
        await fake.FakeRelayCloudApi.async_refresh_gateway(self, gateway_id)

    monkeypatch.setattr(SlowRelayApi, "async_refresh_gateway", at_once)


@pytest.mark.parametrize("version", ["3.3", "3.4", "3.5"])
async def test_an_answer_under_another_key_ends_the_long_wait(
    monkeypatch, version, no_delay
):
    async with LoopbackHub(NEW_KEY, version, refuses="answer") as hub:
        aim_at(monkeypatch, hub)
        run = runtime(relay_data(version), OLD_KEY)
        await long_unstable(run, monkeypatch)
        run.broker.rotate_key(fake.GW1, NEW_KEY)
        connecting = asyncio.ensure_future(run.gateway.async_connect())
        try:
            assert await until(
                lambda: run.entry.data["devices"][CHILD]["local_key"] == NEW_KEY
            )
            assert run.api.refresh_calls == [fake.GW1]
        finally:
            connecting.cancel()
            await run.gateway.close()


@pytest.mark.parametrize("refuses", ["close", "silent"])
@pytest.mark.parametrize("version", ["3.4", "3.5"])
async def test_a_refusal_without_an_answer_does_not_end_the_long_wait(
    monkeypatch, version, refuses, no_delay
):
    """A gateway that is full or busy refuses in just the same way."""
    async with LoopbackHub(NEW_KEY, version, refuses=refuses) as hub:
        aim_at(monkeypatch, hub)
        run = runtime(relay_data(version), OLD_KEY)
        await long_unstable(run, monkeypatch)
        connecting = asyncio.ensure_future(run.gateway.async_connect())
        try:
            assert await until(lambda: hub.refused >= 12)
            assert run.api.refresh_calls == []
        finally:
            connecting.cancel()
            await run.gateway.close()


async def test_the_other_key_ends_a_wait_once(monkeypatch, no_delay):
    """Another device at the gateway's address shows it on every connection."""
    run = runtime(relay_data("3.5"), OLD_KEY)
    await long_unstable(run, monkeypatch)
    refresher = run.hass.data[DOMAIN]["e1"].relay
    clock = relay_support.time
    for _ in range(5 * 60):
        await refresher.refresh(fake.GW1, OLD_KEY, True, other_key_seen=True)
        clock.now += 60
    assert run.api.refresh_calls == [fake.GW1]


async def test_a_briefly_stale_relay_does_not_use_up_the_sign(monkeypatch, no_delay):
    """Paired again, but the relay returns the old key for seven more minutes."""
    run = runtime(relay_data("3.5"), OLD_KEY)
    clock = Clock()
    monkeypatch.setattr(relay_support, "time", clock)
    refresher = run.hass.data[DOMAIN]["e1"].relay
    asked = []
    for minute in range(30):
        if minute == 7:
            run.broker.rotate_key(fake.GW1, NEW_KEY)
        before = len(run.api.refresh_calls)
        key = await refresher.refresh(fake.GW1, OLD_KEY, other_key_seen=True)
        if len(run.api.refresh_calls) > before:
            asked.append(minute)
        if key == NEW_KEY:
            break
        clock.now += 60
    # Five minutes apart, as always; without the sign the third is at minute 15.
    assert asked == [0, 5, 10]


@pytest.mark.parametrize("version", ["3.4", "3.5"])
async def test_a_passing_refusal_asks_nothing(monkeypatch, version):
    refusals = coordinator.HANDSHAKE_FAILURES_BEFORE_REFRESH - 1
    async with LoopbackHub(OLD_KEY, version, refuse_next=refusals) as hub:
        aim_at(monkeypatch, hub)
        run = runtime(relay_data(version), OLD_KEY)
        connecting = asyncio.ensure_future(run.gateway.async_connect())
        try:
            assert await until(lambda: run.child._status == {"1": True})
            assert hub.refused == refusals and run.api.refresh_calls == []
            assert run.gateway._handshake_failures == 0  # counted from new next time
        finally:
            connecting.cancel()
            await run.gateway.close()


async def test_a_legacy_entry_asks_no_broker(monkeypatch):
    async with LoopbackHub("anotherkey000001", "3.4") as hub:
        aim_at(monkeypatch, hub)
        data = {**relay_data("3.4"), "cloud_mode": None, "no_cloud": True}
        run = runtime(data, NEW_KEY)
        connecting = asyncio.ensure_future(run.gateway.async_connect())
        try:
            assert await until(lambda: hub.refused >= 6)
            assert run.api.refresh_calls == [] and run.broker.calls == []
            assert run.gateway._task_key_refresh is None
        finally:
            connecting.cancel()
            await run.gateway.close()


DEAD, DEAD_NODE = "bf02sw00000000002", "a4c102"


@pytest.mark.parametrize("version", ["3.3", "3.4", "3.5"])
async def test_a_dead_sub_device_asks_nothing_while_the_gateway_proves_the_key(
    monkeypatch, version
):
    """...and a key that really changed is still found, without a restart."""
    monkeypatch.setattr(pytuya, "TIMEOUT_REPLY_SUBDEVICE", 0.1)
    data = relay_data(version)
    data["devices"][DEAD] = {
        **data["devices"][CHILD],
        "device_id": DEAD,
        "node_id": DEAD_NODE,
    }
    async with LoopbackHub(
        OLD_KEY, version, mute=[DEAD_NODE], plain_child_queries=True
    ) as hub:
        aim_at(monkeypatch, hub)
        run = runtime(data, OLD_KEY)
        dead = coordinator.TuyaDevice(run.hass, run.entry, data["devices"][DEAD])
        dead.gateway = run.gateway
        run.gateway.sub_devices[DEAD_NODE] = dead
        connecting = asyncio.ensure_future(run.gateway.async_connect())
        try:

            def tries():
                return [r for _, r in hub.received if r.get("cid") == DEAD_NODE]

            assert await until(lambda: len(tries()) >= 4), hub.received
            assert run.child._status == {"1": True} and dead._status == {}
            assert run.api.refresh_calls == []

            # Paired again: the gateway restarts with another key.
            run.broker.rotate_key(fake.GW1, NEW_KEY)
            hub.key = NEW_KEY
            for writer in list(hub._writers):
                writer.close()
            assert await until(
                lambda: {d["local_key"] for d in run.entry.data["devices"].values()}
                == {NEW_KEY}
            )
            assert run.api.refresh_calls == [fake.GW1]
        finally:
            connecting.cancel()
            await run.gateway.close()


@pytest.mark.parametrize("gateway_key, asks", [(OLD_KEY, 0), (NEW_KEY, 1)])
async def test_the_proof_is_only_for_the_key_the_gateway_uses(gateway_key, asks):
    """A sub-device left behind on an older key than its gateway still asks."""
    run = runtime(relay_data("3.4"), NEW_KEY)
    run.gateway._interface = Mock(is_connected=True, key_proven=True)
    run.gateway.local_key = gateway_key
    await run.child._update_local_key()
    assert len(run.api.refresh_calls) == asks


def lan_connection(version):
    protocol = pytuya.TuyaProtocol(
        CHILD, OLD_KEY, version, False, pytuya.EmptyListener()
    )
    protocol.transport = Mock(is_closing=lambda: False)
    return protocol


async def test_what_proves_the_key_on_a_connection(monkeypatch):
    def sealed(key):
        return AESCipher(key.encode()).encrypt(b'{"dps":{"1":true}}', False)

    old = lan_connection(3.3)
    old.data_received(b"")
    assert old.key_proven is False  # an acknowledged heartbeat is no proof
    old._decode_payload(sealed(OLD_KEY))
    assert old.key_proven is True
    old._decode_payload(sealed(NEW_KEY))  # changed without a reconnect
    assert old.key_proven is False
    old._decode_payload(sealed(OLD_KEY))
    monkeypatch.setattr(pytuya, "KEY_PROOF_AGE", 0)
    assert old.key_proven is False  # and it does not last for ever
    monkeypatch.setattr(pytuya, "KEY_PROOF_AGE", 3600)
    old.transport = None
    assert old.key_proven is False

    new = lan_connection(3.5)
    assert new.key_proven is False  # connected is not yet a handshake
    new.local_key = b"session key"
    assert new.key_proven is True

    plain = lan_connection(3.1)
    plain._decode_payload(b'{"dps":{"1":true}}')
    assert plain.key_proven is False


async def test_what_shows_that_the_gateway_uses_another_key():
    def sealed(key, data=b'{"dps":{"1":true}}'):
        return AESCipher(key.encode()).encrypt(data, False)

    # Nothing of this is a sign: silence, an acknowledged heartbeat, text in the
    # clear (also of whole blocks), a truncated payload, the right key.
    no_sign = [
        b"",
        b"json obj data unvalid",  # codespell:ignore
        b"parse data error",
        sealed(NEW_KEY)[:-1],
        sealed(OLD_KEY, b"not json"),
        sealed(OLD_KEY, b"\xff\xfe"),
    ]
    protocol = lan_connection(3.3)
    for payload in no_sign:
        protocol.data_received(b"")
        protocol._decode_payload(payload)
        assert protocol.other_key_seen is False, payload

    for payload in (sealed(NEW_KEY), b"3.3" + bytes(12) + sealed(NEW_KEY)):
        protocol = lan_connection(3.3)
        protocol._decode_payload(payload)
        assert protocol.other_key_seen is True
        protocol._decode_payload(sealed(OLD_KEY))  # the key does open something
        assert protocol.other_key_seen is False
