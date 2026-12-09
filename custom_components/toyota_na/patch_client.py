import json
import logging
import time
import uuid
from urllib.parse import urljoin, urlencode
import aiohttp

API_GATEWAY = "https://onecdn.telematicsct.com/oneapi/"
GRAPHQL_ENDPOINT = "https://oa-api.telematicsct.com/graphql"
APPSYNC_API_KEY = "da2-zgeayo2qh5eo7cj6pmdwhwugze"
RESOLVER_API_KEY = "pypIHG015k4ABHWbcI4G0a94F7cC0JDo1OynpAsG"
# Headers the current Toyota/Lexus app sends on every request. Without them the
# gateway answers legacy (17CY) status requests with 400 APIGW-403.
APP_VERSION = "3.5.0"
USER_AGENT = "okhttp/5.3.2"
TRANSPORT_BRAND = "T"  # Lexus vehicles also use Toyota's transport identity

_LOGGER = logging.getLogger(__name__)


def _app_headers():
    """Headers the Toyota app's shared interceptors add to every request."""
    return {
        "Content-Type": "application/json",
        "X-APPBRAND": TRANSPORT_BRAND,
        "X-APPVERSION": APP_VERSION,
        "X-OSNAME": "Android",
        "X-OSVERSION": "14",
        "X-LOCALE": "en-US",
        "X-DEVICE-TIMEZONE": time.tzname[0],
        "X-CORRELATIONID": str(uuid.uuid4()),
        "User-Agent": USER_AGENT,
    }


def _vehicle_headers(vin, region="US", **extra):
    return {"VIN": vin, "X-BRAND": TRANSPORT_BRAND, "x-region": region, **extra}


_last_legacy_result = {}


def _report_legacy(name, ok, detail=""):
    """Log legacy status results only when they change, to avoid log spam."""
    state = "works" if ok else f"failed: {detail}"
    if _last_legacy_result.get(name) != state:
        _last_legacy_result[name] = state
        (_LOGGER.info if ok else _LOGGER.warning)("%s %s", name, state)


def _short_error(e):
    status = getattr(e, "status", None)
    code = getattr(e, "toyota_code", None)
    return " ".join(str(x) for x in (status, code) if x) or type(e).__name__


def _toyota_code(body):
    """Pull Toyota's responseCode (e.g. APIGW-403) out of an error body."""
    try:
        data = json.loads(body)
        msgs = (data.get("status") or {}).get("messages") or []
        if msgs:
            return msgs[0].get("responseCode")
        return data.get("code") or data.get("message")
    except Exception:
        return None


# --- GraphQL Operations ---

GRAPHQL_PRE_WAKE = """mutation SendPreWakeCommand($guid: String!) {
  postPreWake(guid: $guid) {
    timestamp
    status { messages { responseCode } }
  }
}"""

GRAPHQL_CONFIRM_SUBSCRIPTION = """mutation ConfirmSubscriptionStatus($vin: String!) {
  confirmSubscriptionActive(vin: $vin, payload: {
    vehicleCapabilities: { backdoorType: "hatch" }
  }) { vin }
}"""

GRAPHQL_REFRESH_STATUS = """mutation RefreshVehicleStatus($vin: String!) {
  postRefreshStatus(vin: $vin) {
    payload { correlationId appRequestNo }
    status { messages { responseCode description } }
    timestamp
  }
}"""


async def get_telemetry(self, vin, region="US", generation="17CYPLUS"):
    try:
        return await self.api_get(
            "v2/telemetry", {"VIN": vin, "GENERATION": generation, "X-BRAND": "T", "x-region": region}
        )
    except Exception as e:
        _LOGGER.debug("v2/telemetry failed: %s", e)
        return None

async def _auth_headers(self):
    return {
        **_app_headers(),
        "AUTHORIZATION": "Bearer " + await self.auth.get_access_token(),
        "X-API-KEY": RESOLVER_API_KEY,
        "X-GUID": await self.auth.get_guid(),
        "X-CHANNEL": "ONEAPP",
        "X-BRAND": TRANSPORT_BRAND,
        "x-region": "US",
        "Accept": "application/json",
    }

async def get_vehicle_status_17cyplus(self, vin):
    """Vehicle status (doors, locks, windows, hood, hatch) for 21MM/24MM/17CYPLUS."""
    try:
        res = await self.api_get("v1/global/remote/status", {
            "VIN": vin, "vin": vin,
        })
        if res and res.get("vehicleStatus"):
            return res
    except Exception as e:
        _LOGGER.debug("vehicle_status v1/global/remote/status failed: %s", e)
    return None

async def get_engine_status_17cyplus(self, vin):
    """Engine status for 21MM/24MM/17CYPLUS."""
    try:
        res = await self.api_get("v1/global/remote/engine-status", {"VIN": vin, "vin": vin})
        if res:
            return res
    except Exception as e:
        _LOGGER.debug("engine_status v1/global/remote/engine-status failed: %s", e)
    return None

async def send_refresh_request_17cyplus(self, vin):
    """Refresh status via v1/global/remote/refresh-status."""
    try:
        return await self.api_post(
            "v1/global/remote/refresh-status",
            {
                "guid": await self.auth.get_guid(),
                "deviceId": self.auth.get_device_id(),
                "vin": vin,
            },
            {"VIN": vin, "X-BRAND": "T", "x-region": "US"},
        )
    except Exception as e:
        _LOGGER.debug("refresh-status failed: %s", e)
    return None

async def remote_request_17cyplus(self, vin, command):
    """Remote command (lock, unlock, engine start, etc.) via v1/global/remote."""
    return await self.api_post(
        "v1/global/remote/command", {"command": command},
        {"VIN": vin, "X-BRAND": "T", "x-region": "US"}
    )

# Last good legacy answers per VIN. The integration rebuilds vehicles on every
# poll, so without this one failed or empty answer makes door, window and lock
# entities unavailable until the next good poll.
_last_good_status = {}
_last_good_engine = {}


async def get_vehicle_status_17cy(self, vin):
    """Legacy (17CY) vehicle status: doors, locks, windows, hood, hatch."""
    try:
        res = await self.api_get("v2/legacy/remote/status", _vehicle_headers(vin))
        if res and res.get("vehicleStatus"):
            _report_legacy("legacy door/lock status", True)
            _last_good_status[vin] = res
            return res
        _report_legacy("legacy door/lock status", False, "empty answer, keeping last status")
    except Exception as e:
        _report_legacy("legacy door/lock status", False, _short_error(e) + ", keeping last status")
    return _last_good_status.get(vin)

async def get_engine_status_17cy(self, vin):
    """Legacy (17CY) engine / remote start status."""
    try:
        res = await self.api_get("v1/legacy/remote/engine-status", _vehicle_headers(vin))
        if res:
            _report_legacy("legacy engine status", True)
            _last_good_engine[vin] = res
            return res
        _report_legacy("legacy engine status", False, "empty answer, keeping last status")
    except Exception as e:
        _report_legacy("legacy engine status", False, _short_error(e) + ", keeping last status")
    return _last_good_engine.get(vin)

async def send_refresh_request_17cy(self, vin):
    """Legacy refresh status."""
    try:
        return await self.api_post(
            "v1/legacy/remote/refresh-status",
            {
                "guid": await self.auth.get_guid(),
                "deviceId": self.auth.get_device_id(),
                "deviceType": "Android",
                "vin": vin,
            },
            _vehicle_headers(vin),
        )
    except Exception as e:
        _LOGGER.debug("v1/legacy/remote/refresh-status failed: %s", e)
        return None

async def get_electric_realtime_status(self, vin, generation="17CYPLUS"):
    try:
        realtime_electric_status = await self.api_post(
            "v2/electric/realtime-status",
            {},
            {
                "device-id": self.auth.get_device_id(),
                "vin": vin,
                "X-BRAND": "T",
                "x-region": "US",
            },
        )
        if generation == "17CYPLUS":
            return await self.get_electric_status(vin, realtime_electric_status["appRequestNo"])
        elif realtime_electric_status["returnCode"] == "ONE-RES-10000":
            return await self.get_electric_status(vin)
    except Exception as e:
        _LOGGER.debug("Electric realtime status failed: %s", e)
        return None

async def get_electric_status(self, vin, realtime_status=None):
    try:
        url = "v2/electric/status"
        if realtime_status:
            query_params = {"realtime-status": realtime_status}
            url += "?" + urlencode(query_params)

        electric_status = await self.api_get(
            url, {"VIN": vin, "X-BRAND": "T", "x-region": "US"}
        )
        if "vehicleInfo" in electric_status:
            return electric_status
    except Exception as e:
        _LOGGER.debug("Electric status failed: %s", e)
        return None

async def graphql_request(self, operation_name, query, variables):
    """Make a GraphQL request to the AppSync endpoint."""
    headers = {
        "x-api-key": APPSYNC_API_KEY,
        "x-resolver-api-key": RESOLVER_API_KEY,
        "Authorization": "Bearer " + await self.auth.get_access_token(),
        "vin": variables.get("vin", ""),
        "x-guid": await self.auth.get_guid(),
        "x-deviceid": self.auth.get_device_id(),
        "x-channel": "ONEAPP",
        **_app_headers(),
    }
    payload = json.dumps({
        "operationName": operation_name,
        "query": query,
        "variables": variables,
    })
    async with aiohttp.ClientSession() as session:
        async with session.post(GRAPHQL_ENDPOINT, headers=headers, data=payload) as resp:
            body = await resp.text()
            if resp.status >= 400:
                _LOGGER.debug("GraphQL %s error: HTTP %d: %s", operation_name, resp.status, body[:500])
                return None
            result = json.loads(body)
            if result.get("errors"):
                err = result["errors"][0]
                _LOGGER.debug("GraphQL %s error: %s: %s", operation_name, err.get("errorType"), err.get("message"))
                return None
            return result.get("data")


async def graphql_pre_wake(self, guid):
    """Send pre-wake command to wake the vehicle's telematics unit."""
    return await self.graphql_request("SendPreWakeCommand", GRAPHQL_PRE_WAKE, {"guid": guid})


async def graphql_confirm_subscription(self, vin):
    """Confirm subscription is active for this VIN."""
    return await self.graphql_request("ConfirmSubscriptionStatus", GRAPHQL_CONFIRM_SUBSCRIPTION, {"vin": vin})


async def graphql_refresh_status(self, vin):
    """Request vehicle to upload fresh status via GraphQL."""
    return await self.graphql_request("RefreshVehicleStatus", GRAPHQL_REFRESH_STATUS, {"vin": vin})


async def api_request(self, method, endpoint, header_params=None, **kwargs):
    headers = await self._auth_headers()
    if header_params:
        headers.update(header_params)

    if endpoint.startswith("/"):
        endpoint = endpoint[1:]

    url = urljoin(API_GATEWAY, endpoint)

    async with aiohttp.ClientSession() as session:
        async with session.request(
                method, url, headers=headers, **kwargs
        ) as resp:
            if resp.status >= 400:
                body = await resp.text()
                _LOGGER.debug(
                    "Toyota API error: %s %s -> %d %s | Response: %s",
                    method, url, resp.status, resp.reason, body[:500]
                )
                try:
                    resp.raise_for_status()
                except aiohttp.ClientResponseError as err:
                    err.toyota_code = _toyota_code(body)
                    raise
            resp.raise_for_status()
            try:
                resp_json = await resp.json()
                if "payload" in resp_json:
                    return resp_json["payload"]
                return resp_json
            except:
                _LOGGER.error("Error parsing response")
                raise
