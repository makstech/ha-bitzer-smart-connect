"""BitzerClient: bearer transport and device listing."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.bitzer_smart_connect.api.auth import CannotConnect
from custom_components.bitzer_smart_connect.api.client import BitzerClient


def _auth(*responses: tuple[int, str]) -> MagicMock:
    auth = MagicMock(user_id="user-1")
    auth.async_access_token = AsyncMock(return_value="token")
    auth.async_bearer_headers = AsyncMock(return_value={"Authorization": "Bearer token"})
    contexts = []
    for status, body in responses:
        resp = MagicMock(status=status)
        resp.text = AsyncMock(return_value=body)
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=resp)
        context.__aexit__ = AsyncMock(return_value=False)
        contexts.append(context)
    auth.session.get.side_effect = contexts
    return auth


async def test_rejected_token_is_renewed_once():
    auth = _auth((401, ""), (200, '{"ok": true}'))
    assert await BitzerClient(auth)._get_json("https://api.example/read") == {"ok": True}
    auth.invalidate_token.assert_called_once()


def _routed_auth(routes):
    """An auth mock whose session.get answers by URL substring: routes = {substr: (status, body)}."""
    auth = MagicMock(user_id="user-1")
    auth.async_access_token = AsyncMock(return_value="token")
    auth.async_bearer_headers = AsyncMock(return_value={"Authorization": "Bearer token"})
    calls: list[str] = []

    def get(url, **kwargs):
        calls.append(url)
        status, body = next((r for k, r in routes.items() if k in url), (404, ""))
        resp = MagicMock(status=status)
        resp.text = AsyncMock(return_value=body)
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=resp)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    auth.session.get.side_effect = get
    return auth, calls


def _param(pid, value, **extra):
    return json.dumps({"id": pid, "name": pid[6:], "actualValue": value, "minValue": "0",
                       "maxValue": "4", "readOnly": False, "displayFormt": "FORM_1",
                       "groupId": "PARAMGROUP_NAME_MAIN", "visible": True, **extra})


async def test_config_is_read_parameter_by_parameter_from_the_mobile_api():
    device = json.dumps({"deviceId": 1234, "productId": "prod-1", "online": True,
                         "widgets": [{"parameterId": "_USER.Extra.Thing"}]})
    auth, calls = _routed_auth({
        "/Device/GetDevice/1234": (200, device),
        "parameterId=_USER.Control.VentSet": (200, _param("_USER.Control.VentSet", "2")),
        "parameterId=_USER.Extra.Thing": (200, _param("_USER.Extra.Thing", "7")),
        "parameterId=_USER.Control.TempSet": (500, ""),  # unreadable ones are skipped
    })
    config = await BitzerClient(auth).async_get_config(1234)
    assert (config.device_id, config.product_id, config.online) == (1234, "prod-1", True)
    assert set(config.parameters) == {"_USER.Control.VentSet", "_USER.Extra.Thing"}
    assert config.parameters["_USER.Control.VentSet"].value == "2"
    assert config.parameters["_USER.Control.VentSet"].group_id == "PARAMGROUP_NAME_MAIN"
    assert not any("www." in url for url in calls)


async def test_config_with_no_readable_parameter_is_a_connection_error():
    auth, _ = _routed_auth({"/Device/GetDevice/": (200, '{"deviceId": 1}')})
    with pytest.raises(CannotConnect):
        await BitzerClient(auth).async_get_config(1)


def _post_ctx(status):
    resp = MagicMock(status=status)
    resp.read = AsyncMock(return_value=b"true")
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=resp)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


async def test_write_posts_to_the_mobile_endpoint_and_confirms_by_readback():
    values = iter(["2", "2", "3"])  # the config read, one stale readback, then the confirmation
    auth, _ = _routed_auth({"/Device/GetDevice/": (200, '{"deviceId": 1234}')})
    routed = auth.session.get.side_effect

    def get(url, **kwargs):
        if "parameterId=_USER.Control.VentSet" in url:
            auth_ok, _ = _routed_auth({"": (200, _param("_USER.Control.VentSet", next(values)))})
            return auth_ok.session.get(url)
        return routed(url, **kwargs)

    auth.session.get.side_effect = get
    auth.session.post = MagicMock(return_value=_post_ctx(200))
    client = BitzerClient(auth)
    config = await client.async_get_config(1234)
    with patch("custom_components.bitzer_smart_connect.api.client.asyncio.sleep", AsyncMock()):
        await client.async_set_parameters(1234, config, {"_USER.Control.VentSet": "3"})
    assert auth.session.post.call_args.args[0].endswith("/GoogleHome/update-device-parameter")
    assert auth.session.post.call_args.kwargs["json"] == {
        "DeviceId": 1234, "ParameterId": "_USER.Control.VentSet", "Value": "3"}
    assert config.parameters["_USER.Control.VentSet"].value == "3"
    assert next(values, None) is None  # it kept reading back until the unit reported the value


async def test_unconfirmed_write_is_an_error_and_is_not_resubmitted():
    auth, _ = _routed_auth({
        "/Device/GetDevice/": (200, '{"deviceId": 1234}'),
        "parameterId=_USER.Control.VentSet": (200, _param("_USER.Control.VentSet", "2", userValue="3")),
    })
    auth.session.post = MagicMock(side_effect=TimeoutError)
    client = BitzerClient(auth)
    config = await client.async_get_config(1234)
    with (
        patch("custom_components.bitzer_smart_connect.api.client.WRITE_CONFIRM_TIMEOUT", 0),
        pytest.raises(CannotConnect, match="not confirmed"),
    ):
        await client.async_set_parameters(1234, config, {"_USER.Control.VentSet": "3"})
    assert auth.session.post.call_count == 1


async def test_read_only_parameters_are_never_written():
    auth, _ = _routed_auth({
        "/Device/GetDevice/": (200, '{"deviceId": 1234}'),
        "parameterId=_USER.Control.RunAct": (200, _param("_USER.Control.RunAct", "1", readOnly=True)),
    })
    auth.session.post = MagicMock()
    client = BitzerClient(auth)
    config = await client.async_get_config(1234)
    with pytest.raises(ValueError):
        await client.async_set_parameters(1234, config, {"_USER.Control.RunAct": "0"})
    auth.session.post.assert_not_called()
