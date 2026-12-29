"""Test-only stand-in for core.relay_api.RelayCloudApi and for the broker behind it.

It follows the interface in CONTRACT.md, so the real class can replace it
without touching a test. It is installed through the one seam the integration
uses, `relay_support.create_relay_api`. Nothing here opens a socket.
"""

from custom_components.localtuya import relay_support
from custom_components.localtuya.core.relay_api import RelayError

GW1 = "bf00gateway000000001"
GW2 = "bf00gateway000000002"
KEY1 = "gatewaylocalkey1"
KEY2 = "gatewaylocalkey2"
ACCOUNT = "owner@example.com"
TAG1 = "7Kq9mP2xLd4Z"
TAG2 = "Zx3Vb8NcQw1T"


def relay_error(code: str) -> RelayError:
    """A RelayError with `.code`, built without calling the real constructor.

    The constructor's signature belongs to the real module; tests only rely on
    the contract's attribute.
    """
    err = RelayError.__new__(RelayError)
    Exception.__init__(err, code)
    err.code = code
    return err


class FakeBroker:
    """What the broker knows: gateways with owner, tag, key and children."""

    def __init__(self):
        self.gateways: dict[str, dict] = {}
        # (endpoint, gateway_id, account, tag) per call, to assert what is sent.
        self.calls: list[tuple] = []
        self.fail_with: str | None = None

    def add_gateway(self, gateway_id, account, tag, key, name="Hub", children=()):
        self.gateways[gateway_id] = {
            "account": account,
            "tag": tag,
            "key": key,
            "name": name,
            "children": [dict(c) for c in children],
        }

    def rotate_key(self, gateway_id, new_key):
        self.gateways[gateway_id]["key"] = new_key

    def check(self, endpoint, gateway_id, account, tag):
        self.calls.append((endpoint, gateway_id, account, tag))
        if self.fail_with:
            raise relay_error(self.fail_with)
        gw = self.gateways.get(gateway_id)
        # One answer for every wrong factor, like the real broker.
        if not gw or gw["account"] != account or gw["tag"] != tag:
            raise relay_error("verification_failed")
        return gw


def child(dev_id, node_id, name="Bulb", category="dj"):
    return {
        "id": dev_id,
        "name": name,
        "node_id": node_id,
        "category": category,
        "model": "M1",
        "product_name": "Test product",
        "product_id": "pid" + dev_id[-3:],
        "online": True,
        "dps_data": {"1": {"code": "switch_led", "id": 1}},
    }


class FakeRelayCloudApi:
    """Same attributes and methods as RelayCloudApi (CONTRACT.md)."""

    def __init__(self, broker: FakeBroker, base_url, gateways=None, user_agent=None):
        self.broker = broker
        self.base_url = base_url
        self.user_agent = user_agent
        self._gateways = [dict(g) for g in (gateways or [])]
        self.device_list: dict[str, dict] = {}
        self.cached_device_list: dict[str, dict] = {}
        self.refresh_calls: list[str] = []
        self.errors: dict[str, str] = {}
        self.pending: list[str] = []
        self.successes = 0
        self.quota_available_at = None

    @property
    def gateways(self):
        return [dict(g) for g in self._gateways]

    def add_gateway(self, gateway_id, account, tag):
        self.remove_gateway(gateway_id)
        self._gateways.append({"gateway_id": gateway_id, "account": account, "tag": tag})

    def remove_gateway(self, gateway_id):
        self._gateways = [g for g in self._gateways if g["gateway_id"] != gateway_id]
        self.device_list = {
            k: v
            for k, v in self.device_list.items()
            if k != gateway_id and v.get("gateway_id") != gateway_id
        }

    def _merge(self, gateway_id, gw, with_dps):
        self.successes += 1
        self.device_list[gateway_id] = {
            "id": gateway_id,
            "name": gw["name"],
            "local_key": gw["key"],
            "category": "wg2",
            "online": True,
            "gateway_id": None,
        }
        for c in gw["children"]:
            dev = dict(c, local_key=gw["key"], gateway_id=gateway_id)
            if not with_dps:
                dev.pop("dps_data", None)
            self.device_list[c["id"]] = dev

    async def async_wait_idle(self):
        pass

    async def async_onboard_gateway(self, gateway_id, account, tag):
        gw = self.broker.check("onboard", gateway_id, account, tag)
        self._merge(gateway_id, gw, with_dps=True)
        self.cached_device_list.update(self.device_list)

    async def async_refresh_gateway(self, gateway_id):
        self.refresh_calls.append(gateway_id)
        record = next((g for g in self._gateways if g["gateway_id"] == gateway_id), None)
        if record is None:
            raise relay_error("bad_request")
        gw = self.broker.check("refresh", gateway_id, record["account"], record["tag"])
        old = {k: v for k, v in self.device_list.items() if v.get("gateway_id") == gateway_id}
        self._merge(gateway_id, gw, with_dps=False)
        for dev_id, dev in old.items():  # a refresh keeps what onboarding learned
            if dev_id in self.device_list and "dps_data" in dev:
                self.device_list[dev_id]["dps_data"] = dev["dps_data"]

    async def async_get_devices_dps_query(self):
        return "ok"

    async def async_get_devices_list(self, force_update=False):
        for g in self._gateways:
            await self.async_onboard_gateway(g["gateway_id"], g["account"], g["tag"])
        return "ok"

    async def async_connect(self):
        return True, await self.async_get_devices_list()

    async def async_get_device_functions(self, device_id):
        return (self.device_list.get(device_id) or {}).get("dps_data", {})


def install(monkeypatch, broker: FakeBroker) -> list[FakeRelayCloudApi]:
    """Make the integration build FakeRelayCloudApi; return every instance it builds."""
    created: list[FakeRelayCloudApi] = []

    def factory(hass, base_url, gateways=None):
        api = FakeRelayCloudApi(
            broker, base_url, relay_support.gateway_records(gateways or []), relay_support.USER_AGENT
        )
        created.append(api)
        return api

    monkeypatch.setattr(relay_support, "create_relay_api", factory)
    return created
