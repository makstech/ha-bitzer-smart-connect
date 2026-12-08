"""REST client for Bitzer Smart Connect: reads and writes through the mobile app's API (Bearer)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
from decimal import Decimal, InvalidOperation

import aiohttp

from ..const import (
    API_BASE,
    KNOWN_PARAMETER_IDS,
    WRITE_CONFIRM_TIMEOUT,
    WRITE_HTTP_TIMEOUT,
)
from .auth import BitzerAuth, CannotConnect
from .models import Boundary, Device, DeviceConfig, Parameter

_PARAM_ID_RE = re.compile(r"^_USER\.[A-Za-z0-9]+\.[A-Za-z0-9_]+$")
_READ_CONCURRENCY = 4

_LOGGER = logging.getLogger(__name__)


class BitzerClient:
    """High-level cloud operations on top of :class:`BitzerAuth`."""

    def __init__(self, auth: BitzerAuth) -> None:
        self._auth = auth
        self._write_lock = asyncio.Lock()

    @property
    def auth(self) -> BitzerAuth:
        return self._auth

    # -- reads (Bearer) ---------------------------------------------------------

    async def async_get_boundaries(self) -> list[Boundary]:
        uid = self._auth.user_id
        await self._auth.async_access_token()
        uid = uid or self._auth.user_id
        if not uid:
            raise CannotConnect("no user id in token")
        data = await self._get_json(f"{API_BASE}/Boundary/GetUserBoundaries/{uid}")
        return [Boundary.from_json(b) for b in (data or [])]

    async def async_get_user_devices(self) -> list[Device]:
        """List the account's devices.

        Device/GetUserDevices carries names; the UserDevice/GetUserDevicesWithClaimTypes/<userId>
        fallback only device ids, so callers may still allow a manual device id.
        """
        await self._auth.async_access_token()
        try:
            data = await self._get_json(f"{API_BASE}/Device/GetUserDevices")
        except CannotConnect:
            data = None
        devices = [Device.from_json(d) for d in data or [] if isinstance(d, dict)]
        if devices:
            return devices
        uid = self._auth.user_id
        if not uid:
            return []
        try:
            data = await self._get_json(
                f"{API_BASE}/UserDevice/GetUserDevicesWithClaimTypes/{uid}"
            )
        except CannotConnect:
            return []
        by_id: dict[int, Device] = {}
        for entry in data or []:
            did = entry.get("deviceId") if isinstance(entry, dict) else None
            if did is None or did in by_id:
                continue
            by_id[did] = Device(id=did, name=f"Device {did}")
        return list(by_id.values())

    async def async_get_config(self, device_id: int) -> DeviceConfig:
        """One configuration snapshot, read parameter by parameter through the mobile API.

        The www ``Configurations/AsJSON`` page this used to read is gone since the platform moved
        to Keycloak and a new web app; ``GoogleHome/get-device-parameter`` returns the same
        per-parameter fields (actualValue, min/max, readOnly, displayFormt, groupId, ...).
        """
        device = await self._get_json(f"{API_BASE}/Device/GetDevice/{device_id}")
        device = device if isinstance(device, dict) else {}
        ids = list(dict.fromkeys([*_parameter_ids_in(device), *KNOWN_PARAMETER_IDS]))
        gate = asyncio.Semaphore(_READ_CONCURRENCY)

        async def read(pid: str) -> dict | None:
            async with gate:
                try:
                    data = await self._get_parameter(device_id, pid)
                except CannotConnect as err:
                    _LOGGER.debug("parameter %s not readable: %s", pid, err)
                    return None
            return data if isinstance(data, dict) and data.get("id") else None

        params: dict[str, Parameter] = {}
        for data in await asyncio.gather(*(read(pid) for pid in ids)):
            if data is not None:
                group = data.get("groupId") or ""
                param = Parameter.from_json(data, group, group)
                params[param.id] = param
        if not params:
            raise CannotConnect(f"no parameters readable for device {device_id}")
        return DeviceConfig(
            device_id=device.get("deviceId") or device.get("id") or device_id,
            product_id=device.get("productId"),
            online=bool(device.get("online", False)),
            parameters=params,
        )

    async def _get_parameter(self, device_id: int, parameter_id: str):
        query = urllib.parse.urlencode({"parameterId": parameter_id})
        return await self._get_json(
            f"{API_BASE}/GoogleHome/get-device-parameter/{device_id}?{query}"
        )

    async def async_get_status(self, device_id: int) -> bool:
        data = await self._get_json(f"{API_BASE}/devicedata/{device_id}/status")
        return bool(data)

    async def async_get_localization(self, product_id: str) -> dict[str, str]:
        try:
            data = await self._get_json(f"{API_BASE}/Localization/ProductStrings/{product_id}")
        except CannotConnect:
            return {}
        return data if isinstance(data, dict) else {}

    # -- write (mobile API, confirmed by reading the value back) -----------------

    async def async_set_parameters(
        self, device_id: int, config: DeviceConfig, changes: dict[str, str]
    ) -> None:
        """Write parameters one at a time through the mobile app's endpoint.

        ``changes`` maps Parameter.id -> new string value. The endpoint can wait about a minute for
        the gateway; an HTTP success is not proof the unit took the value, so each write is
        confirmed by reading the parameter back. A timed-out write is never resubmitted.
        """
        for pid in changes:
            param = config.parameters.get(pid)
            if param is None or param.read_only:
                raise ValueError(f"unknown or read-only parameter {pid}")
        async with self._write_lock:
            for pid, value in changes.items():
                await self._write_parameter(device_id, pid, str(value))
                config.parameters[pid].value = str(value)

    async def _write_parameter(self, device_id: int, pid: str, value: str) -> None:
        url = f"{API_BASE}/GoogleHome/update-device-parameter"
        body = {"DeviceId": device_id, "ParameterId": pid, "Value": value}
        for attempt in range(2):
            headers = {**await self._auth.async_bearer_headers(), "Accept": "application/json"}
            try:
                async with self._auth.session.post(
                    url,
                    json=body,
                    headers=headers,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=WRITE_HTTP_TIMEOUT),
                ) as resp:
                    status = resp.status
                    await resp.read()
            except TimeoutError:
                _LOGGER.debug("write of %s timed out; checking the reported value", pid)
                break  # it may have reached the unit: never resubmit, check below
            except aiohttp.ClientError as err:
                raise CannotConnect(f"update-device-parameter: {err}") from err
            if status == 401 and attempt == 0:
                self._auth.invalidate_token()
                continue
            if status >= 300:
                raise CannotConnect(f"update-device-parameter -> {status}")
            break

        loop = asyncio.get_running_loop()
        deadline = loop.time() + WRITE_CONFIRM_TIMEOUT
        reported = pending = None
        while True:
            data = await self._get_parameter(device_id, pid)
            if isinstance(data, dict):
                reported, pending = data.get("actualValue"), data.get("userValue")
                if _same_value(reported, value):
                    return
            if loop.time() >= deadline:
                raise CannotConnect(
                    f"write of {pid}={value} not confirmed: unit reports {reported}, "
                    f"pending {pending}"
                )
            await asyncio.sleep(1)

    # -- low level --------------------------------------------------------------

    async def _get_json(self, url: str, headers: dict[str, str] | None = None):
        """Bearer-authed GET; a rejected token is renewed once."""
        path = urllib.parse.urlsplit(url).path

        async def send() -> tuple[int, str]:
            bearer = await self._auth.async_bearer_headers()
            try:
                async with self._auth.session.get(
                    url, headers={"Accept": "application/json", **(headers or {}), **bearer}, allow_redirects=False
                ) as resp:
                    return resp.status, await resp.text()
            except (aiohttp.ClientError, TimeoutError) as err:
                raise CannotConnect(f"{path}: {err}") from err

        status, text = await send()
        if status == 401:
            self._auth.invalidate_token()
            status, text = await send()
        if status >= 300:
            raise CannotConnect(f"{path} -> {status}")
        try:
            return json.loads(text) if text else None
        except ValueError as err:
            raise CannotConnect(f"{path}: bad JSON") from err


def _parameter_ids_in(data: object) -> list[str]:
    """Every ``_USER.Group.Name`` parameter id mentioned anywhere in a JSON document."""
    found: list[str] = []
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str) and _PARAM_ID_RE.match(item):
            found.append(item)
    return found


def _same_value(actual: object, expected: str) -> bool:
    if actual is None:
        return False
    if str(actual) == expected:
        return True
    try:
        a, b = Decimal(str(actual)), Decimal(expected)
    except InvalidOperation:
        return False
    return a.is_finite() and b.is_finite() and a == b
