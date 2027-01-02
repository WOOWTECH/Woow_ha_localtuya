"""Class to perform requests to Tuya Cloud APIs."""

import aiohttp
import asyncio
import hashlib
import hmac
import json
import logging
import time


DEVICES_UPDATE_INTERVAL = 300
DEVICES_UPDATE_INTERVAL_FORCED = 10

TOKEN_URL = "/v1.0/token?grant_type=1"

TUYA_ENDPOINTS = {
    # Regions code
    "Central Europe Data Center": "eu",
    "China Data Center": "cn",
    "Eastern America Data Center": "ea",
    "India Data Center": "in",
    "Western America Data Center": "us",
    "Western Europe Data Center": "we",
    "Singapore Data Center": "sg",
}


# Signature algorithm.
def calc_sign(msg, key):
    """Calculate signature for request."""
    sign = (
        hmac.new(
            msg=bytes(msg, "latin-1"),
            key=bytes(key, "latin-1"),
            digestmod=hashlib.sha256,
        )
        .hexdigest()
        .upper()
    )
    return sign


class CustomAdapter(logging.LoggerAdapter):
    """Adapter logger for cloud api."""

    def process(self, msg, kwargs):
        return f"[{self.extra.get('prefix', '')}] {msg}", kwargs


class AioHttpSession:
    """
    A class to manage a shared aiohttp.ClientSession.
    Ensures that only one session is created, based on active usage counts.
    """

    _session: aiohttp.ClientSession = None
    _lock = asyncio.Lock()
    _active_requests = 0

    async def __get_session(self):
        """
        Create ClientSession if it doesn't exist yet.
        Increases the active requests to keep track of current session uses.

        Returns: aiohttp.ClientSession
        """
        if self._session is None:
            self._session = aiohttp.ClientSession()
        self._active_requests += 1
        return self._session

    async def __close_session(self):
        """Close session only if this is the last used of session."""
        self._active_requests -= 1

        async with self._lock:
            if self._session and self._active_requests <= 0:
                await self._session.close()
                self._session = None

    async def __aenter__(self):
        return await self.__get_session()

    async def __aexit__(self, exc_type, exc, tb):
        await self.__close_session()


class TuyaCloudApi:
    """Class to send API calls."""

    def __init__(self, region_code, client_id, secret, user_id):
        """Initialize the class."""
        self._logger = CustomAdapter(
            logging.getLogger(__name__), {"prefix": user_id[:3] + "..." + user_id[-3:]}
        )

        self._session = AioHttpSession()
        self._client_id = client_id
        self._secret = secret
        self._user_id = user_id
        self._access_token = ""
        self._token_expire_time: int = 0
        self._token_lock = asyncio.Lock()
        self._token_requests = 0  # answered or failed so far
        self._token_result: str | None = None  # of the last one

        if region_code == "ea":
            self._base_url = "https://openapi-ueaz.tuyaus.com"
        elif region_code == "we":
            self._base_url = "https://openapi-weaz.tuyaeu.com"
        elif region_code == "sg":
            self._base_url = "https://openapi-sg.iotbing.com"
        else:
            self._base_url = f"https://openapi.tuya{region_code}.com"

        self.device_list = {}
        self.cached_device_list = {}
        # Answers held for a device until all its queries are answered.
        self._partial_answers: dict[str, dict] = {}

        self._last_devices_update = int(time.time())

    def generate_payload(self, method, timestamp, url, headers, body=None):
        """Generate signed payload for requests."""
        payload = self._client_id + self._access_token + timestamp

        payload += method + "\n"
        # Content-SHA256
        payload += hashlib.sha256(bytes((body or "").encode("utf-8"))).hexdigest()
        payload += (
            "\n"
            + "".join(
                [
                    "%s:%s\n" % (key, headers[key])  # Headers
                    for key in headers.get("Signature-Headers", "").split(":")
                    if key in headers
                ]
            )
            + "\n/"
            + url.split("//", 1)[-1].split("/", 1)[-1]  # Url
        )
        # self._logger.debug("PAYLOAD: %s", payload)
        return payload

    async def async_make_request(self, method, url, body=None, headers={}):
        """Perform requests."""
        # obtain new token if expired.
        if url != TOKEN_URL and not self.token_validate:
            if (res := await self.async_get_access_token()) != "ok":
                return self._logger.debug(f"Refresh Token failed due to: {res}")

        timestamp = str(int(time.time() * 1000))
        payload = self.generate_payload(method, timestamp, url, headers, body)
        default_par = {
            "client_id": self._client_id,
            "access_token": self._access_token,
            "sign": calc_sign(payload, self._secret),
            "t": timestamp,
            "sign_method": "HMAC-SHA256",
        }
        full_url = self._base_url + url

        async with self._session as session:
            try:
                if method == "GET":
                    async with session.get(
                        full_url, headers=dict(default_par, **headers)
                    ) as resp:
                        return await resp.json()

                if method == "POST":
                    async with session.post(
                        full_url,
                        headers=dict(default_par, **headers),
                        data=json.dumps(body),
                    ) as resp:
                        return await resp.json()

                if method == "PUT":
                    async with session.put(
                        full_url,
                        headers=dict(default_par, **headers),
                        data=json.dumps(body),
                    ) as resp:
                        return await resp.json()
            except (aiohttp.ClientConnectionError, TimeoutError) as ex:
                # The text of these errors can hold the URL, and that the user id.
                self._logger.debug(
                    "Failed to send request to tuya cloud: %s", type(ex).__name__
                )
                return False
            except (aiohttp.ClientError, ValueError) as ex:  # e.g. a web page, not JSON
                # Its text can hold the whole request: client id, token, signature.
                self._logger.debug(
                    "No usable answer from the cloud: %s", type(ex).__name__
                )
                return False

    async def async_get_access_token(self) -> str | None:
        """Obtain a valid access token.

        Whoever calls while a request for one is under way waits and shares its
        result, also when it failed. If it is cancelled, the next one asks.
        """
        requests = self._token_requests
        async with self._token_lock:
            if requests == self._token_requests:
                self._token_result = await self._request_access_token()
                self._token_requests += 1
            return self._token_result

    async def _request_access_token(self) -> str | None:
        """Ask the cloud for a new access token."""
        # Reset access token
        self._token_expire_time = 0
        self._access_token = ""

        if not (resp := await self.async_make_request("GET", TOKEN_URL)):
            return self._logger.debug(f"Failed to retrieve a valid token")

        try:
            if not resp["success"]:
                return f"Error {resp['code']}: {resp['msg']}"

            req_results = resp["result"]
            expire_time = int(req_results.get("expire_time", 3600))
            access_token = req_results["access_token"]
            if not access_token or not isinstance(access_token, str):
                raise ValueError
            if not access_token.isascii():  # no request could be signed with it
                raise ValueError
        except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
            # Raised, it would make everyone who waits ask again.
            return self._logger.debug("The answer to the token request is unusable")

        self._token_expire_time = int(time.time()) + expire_time
        self._access_token = access_token
        return "ok"

    async def async_get_devices_list(self, force_update=False) -> str | None:
        """Obtain the list of devices associated to a user. - force_update will ignore last update check.

        Returns "ok" (also when the list is recent enough not to ask again), what
        the cloud refused with, or None: no answer.
        """
        interval = (
            DEVICES_UPDATE_INTERVAL_FORCED if force_update else DEVICES_UPDATE_INTERVAL
        )
        if (
            self.device_list
            and int(time.time()) - (self._last_devices_update + interval) < 0
        ):
            self._logger.debug(f"Devices has been updated a minutes ago.")
            return "ok"

        if not (
            resp := await self.async_make_request(
                "GET", url=f"/v1.0/users/{self._user_id}/devices"
            )
        ):
            self._logger.debug(f"Failed to retrieve a devices list")
            return self._token_result if self._token_result != "ok" else None

        try:
            if not resp["success"]:
                return f"Error {resp['code']}: {resp['msg']}"

            if not isinstance(resp["result"], list):
                raise TypeError
            devices = {dev["id"]: dev for dev in resp["result"]}
        except (KeyError, TypeError):
            # The devices known already stay.
            return self._logger.debug("The answer to the device list is unusable")

        self.device_list.update(devices)
        self._last_devices_update = int(time.time())
        return "ok"

    async def async_get_devices_dps_query(self):
        """Update All the devices dps_data."""
        # Get Devices DPS Data.
        await asyncio.wait(
            asyncio.create_task(self.async_get_device_functions(devid))
            for devid in self.device_list
        )
        return "ok"

    async def async_get_device_specifications(self, device_id) -> dict[str, dict]:
        """Obtain the DP ID mappings for a device."""

        if not (
            resp := await self.async_make_request(
                "GET", url=f"/v1.1/devices/{device_id}/specifications"
            )
        ):
            self._logger.debug("Failed to retrieve a device specifications")
            return {}, "no answer"

        if not resp["success"]:
            return {}, f"Error {resp['code']}: {resp['msg']}"

        return resp["result"], "ok"

    async def async_get_device_query_properties(self, device_id) -> dict[dict, str]:
        """Obtain the DP ID mappings for a device correctly! Note: This won't works if the subscription expired."""

        if not (
            resp := await self.async_make_request(
                "GET", url=f"/v2.0/cloud/thing/{device_id}/shadow/properties"
            )
        ):
            self._logger.debug("Failed to retrieve a device properties")
            return {}, "no answer"

        if not resp["success"]:
            return {}, f"Error {resp['code']}: {resp['msg']}"

        return resp["result"], "ok"

    async def async_get_device_query_things_data_model(
        self, device_id
    ) -> dict[str, dict]:
        """Obtain the DP ID mappings for a device."""

        if not (
            resp := await self.async_make_request(
                "GET", url=f"/v2.0/cloud/thing/{device_id}/model"
            )
        ):
            self._logger.debug("Failed to retrieve a device data model")
            return {}, "no answer"

        if not resp["success"]:
            return {}, f"Error {resp['code']}: {resp['msg']}"

        return resp["result"], "ok"

    async def async_get_device_functions(self, device_id) -> dict[str, dict]:
        """Pull Devices Properties and Specifications to devices_list"""
        cached = device_id in self.cached_device_list
        if cached and (dps_data := self.cached_device_list[device_id].get("dps_data")):
            self.device_list[device_id]["dps_data"] = dps_data
            return dps_data

        device_data = {}
        queries = (
            self.async_get_device_specifications,
            self.async_get_device_query_properties,
            self.async_get_device_query_things_data_model,
        )
        # Only what was not answered earlier is asked.
        answers = dict(self._partial_answers.get(device_id, {}))
        missing = [query for query in queries if query.__name__ not in answers]
        try:
            results = await asyncio.gather(*(query(device_id) for query in missing))
        except (Exception,) as ex:
            self._logger.debug(f"Failed to get DPS functions for {device_id} - {ex}")
            return device_data

        answers.update(zip((query.__name__ for query in missing), results))
        specs, query_props, query_model = (answers[q.__name__] for q in queries)

        if query_props[1] == "ok":
            device_data = {str(p["dp_id"]): p for p in query_props[0].get("properties")}
        if specs[1] == "ok":
            for func in specs[0].get("functions", {}):
                if str(func.get("dp_id")) in device_data:
                    device_data[str(func["dp_id"])].update(func)
                elif dp_id := func.get("dp_id"):
                    device_data[str(dp_id)] = func
        if query_model[1] == "ok":
            model_data = json.loads(query_model[0]["model"])
            services = (model_data.get("services") or [{}])[0]
            properties = services.get("properties")
            for dp_data in properties if properties else {}:
                refactored = {
                    "id": dp_data.get("abilityId"),
                    # "code": dp_data.get("code"),
                    "accessMode": dp_data.get("accessMode"),
                    # values: json.loads later
                    "values": str(dp_data.get("typeSpec")).replace("'", '"'),
                }
                if str(dp_data["abilityId"]) in device_data:
                    device_data[str(dp_data["abilityId"])].update(refactored)
                else:
                    refactored["code"] = dp_data.get("code")
                    device_data[str(dp_data["abilityId"])] = refactored

        if "28841002" in str(query_props[1]):
            # No permissions This affect auto configure feature.
            self.device_list[device_id]["localtuya_note"] = str(query_props[1])

        if device_data:
            self.device_list[device_id]["dps_data"] = device_data
            # "No permissions" is final; any other failure is asked again next time.
            if all(a[1] == "ok" or "28841002" in str(a[1]) for a in answers.values()):
                self._partial_answers.pop(device_id, None)
                self.cached_device_list.update({device_id: self.device_list[device_id]})
            else:
                self._partial_answers[device_id] = {
                    name: a for name, a in answers.items() if a[1] == "ok"
                }

        return device_data

    async def async_connect(self):
        """Connect to cloudAPI"""
        # Warnings go without the prefix of the other lines: it is part of the user id.
        warning = self._logger.logger.warning
        if (res := await self.async_get_access_token()) and res != "ok":
            warning("Cloud API connection failed: %s", res)
            return "authentication_failed", res
        if res and (res := await self.async_get_devices_list()) and res != "ok":
            warning("Cloud API connection failed: %s", res)
            return "device_list_failed", res
        if res:
            self._logger.info("Cloud API connection succeeded.")
        else:
            warning(
                "Cloud API connection failed: the cloud could not be reached, or did not answer properly"
            )
        return True, res

    @property
    def token_validate(self):
        """Return whether token is expired or not"""
        cur_time = int(time.time())
        expire_time = self._token_expire_time - 30

        return expire_time >= cur_time
