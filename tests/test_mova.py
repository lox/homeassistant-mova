"""Exercise Core's config flow and state machine without a live account."""

from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant import bootstrap, config_entries, core, loader
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.setup import async_setup_component

LOGIN = "/dreame-auth/oauth/token"
LIST = "/dreame-user-iot/iotuserbind/device/listV2"
READ = "/dreame-iot-com-10000/device/sendCommand"
MOWER = {
    "model": "mova.mower.g2584a",
    "did": "42",
    "ver": "4.3.6_0439",
    "bindDomain": "10000.example.invalid",
}
ACCOUNT = {"email": "test+au@example.invalid", "password": "fixture-only"}


def reading(state, battery, code=0):
    return {
        "code": 0,
        "data": {
            "result": [
                {"did": "other", "siid": 3, "piid": 1, "value": 17},
                {"did": "42", "siid": 3, "piid": 1, "value": battery, "code": code},
                {"siid": 2, "piid": 1, "value": state},
            ]
        },
    }


@pytest.mark.asyncio
async def test_mower(tmp_path, caplog):
    logins = []
    reads = []
    total = "1"
    response = web.json_response(reading(13, 100))

    async def handle(request):
        if request.path == LOGIN:
            logins.append(await request.post())
            if len(logins) == 1:
                return web.Response(status=401, text="private-vendor-message")
            if len(logins) == 2:
                return web.Response(status=429, text="private-vendor-message")
            return web.json_response(
                {"access_token": "fixture-token", "expires_in": 3600}
            )
        assert request.headers["dreame-auth"] == "bearer fixture-token"
        if request.path == LIST:
            return web.json_response(
                {"data": {"page": {"records": [MOWER], "total": total}}}
            )
        assert request.path == READ
        reads.append(await request.json())
        if (
            len(reads[-1]["data"]["params"]) > 2
            or reads[-1]["data"]["params"][0]["siid"] == 10001
        ):
            if discovery_error:
                return web.Response(status=discovery_error, text="private-message")
            return web.json_response(
                {
                    "code": 0,
                    "data": {
                        "result": [
                            {"siid": 3, "piid": 1, "value": 83},
                            {"siid": 3, "piid": 1, "did": "other", "value": 21},
                            {"siid": 2, "piid": 2, "value": 0},
                            {"siid": 9, "piid": 2, "code": -1, "value": 90},
                            {"siid": 6, "piid": 8, "value": [{"url": "private-map"}]},
                            {"siid": 8, "piid": 2, "value": "private-schedule"},
                            {"siid": 10001, "piid": 1, "value": False},
                        ]
                    },
                }
            )
        return response

    app = web.Application()
    app.router.add_post("/{path:.*}", handle)
    server = TestServer(app)
    await server.start_server()
    hass = core.HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    try:
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await loader.async_get_custom_components(hass)
        assert await bootstrap.async_load_base_functionality(hass)
        for domain in ("network", "homeassistant", "persistent_notification"):
            assert await async_setup_component(hass, domain, {})
        await hass.async_start()
        with (
            patch("custom_components.mova.cloud.BASE", str(server.make_url("/"))[:-1]),
            patch("custom_components.mova.load_headers", side_effect=dict),
        ):
            flow = hass.config_entries.flow
            result = await flow.async_init("mova", context={"source": "user"})
            fid = result["flow_id"]
            result = await flow.async_configure(fid, ACCOUNT)
            assert result["errors"] == {"base": "invalid_auth"}
            assert not hass.config_entries.async_entries("mova")
            assert "private-vendor-message" not in caplog.text
            print("401: invalid_auth, no entry")

            for total, error, detail in [
                ("1", "cannot_connect", "Sign-in: HTTP 429."),
                (
                    "private-vendor-message",
                    "cannot_connect",
                    "Device discovery: invalid device count.",
                ),
                ("2", "inventory", ""),
            ]:
                result = await flow.async_configure(fid, ACCOUNT)
                assert result["errors"] == {"base": error}
                assert result["description_placeholders"] == {"detail": detail}
                assert not hass.config_entries.async_entries("mova")
                assert "private-vendor-message" not in caplog.text
                print(error, detail)
            total = "1"
            result = await flow.async_configure(fid, ACCOUNT)
            await hass.async_block_till_done()
            entry = result["result"]
            assert entry.state is config_entries.ConfigEntryState.LOADED
            (mower,) = hass.states.async_all("lawn_mower")
            (battery,) = hass.states.async_all("sensor")
            assert mower.attributes["supported_features"] == 0
            assert battery.attributes["unit_of_measurement"] == "%"

            def check(activity, percent):
                actual = tuple(
                    hass.states.get(s.entity_id).state for s in (mower, battery)
                )
                assert actual == (activity, percent)
                print(*actual)

            check("docked", "100")
            for response, activity, percent in [
                (web.json_response(reading(1, 73)), "mowing", "73"),
                (web.json_response(reading(5, 73, -1)), "returning", "unknown"),
                (web.Response(status=503), "unavailable", "unavailable"),
                (web.json_response(reading(6, 0)), "docked", "0"),
            ]:
                await entry.runtime_data.async_refresh()
                check(activity, percent)

            assert len(logins) == 5
            assert logins[-1]["country"] == "AU"
            assert len(reads) == 5
            for call in reads:
                body = call["data"]
                assert body["method"] == "get_properties"
                assert body["params"] == [
                    {"did": "42", "siid": i, "piid": 1} for i in (2, 3)
                ]

            async def discover():
                return await hass.services.async_call(
                    "mova", "discover", {}, blocking=True, return_response=True
                )

            discovery_error = None
            report = await discover()
            groups = report["groups"]
            assert report["firmware"] == "4.3.6_0439"
            assert groups["status"]["battery"] == 83
            assert groups["status"]["fault"] == 0
            assert groups["maintenance"]["blades_left"] == "rejected"
            assert groups["maintenance"]["blade_time_left"] == "omitted"
            assert groups["maps"]["map_list"] == {"type": "list", "length": 1}
            assert groups["camera"]["stream_status"] is False
            assert "private" not in str(report) and "fixture" not in str(report)
            assert len(reads[5:]) == 8
            keys = []
            for call in reads[5:]:
                assert call["data"]["method"] == "get_properties"
                assert len(call["data"]["params"]) <= 8
                for p in call["data"]["params"]:
                    assert set(p) == {"did", "siid", "piid"} and p["did"] == "42"
                    keys.append((p["siid"], p["piid"]))
            assert len(keys) == len(set(keys)) == 45
            print("Discovery:", len(keys), "properties in", len(groups), "groups")
            discovery_error = 429
            assert (await discover())["stopped_at"] == "status"
            discovery_error = 401
            with pytest.raises(HomeAssistantError, match="rejected"):
                await discover()
            assert len(reads) == 15 and len(logins) == 5
            check("docked", "0")
            response = web.Response(status=401)
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()
            assert len(logins) == 5
            (reauth,) = flow.async_progress_by_handler("mova")
            assert reauth["context"]["source"] == "reauth"
            response = web.json_response(reading(3, 51))
            result = await flow.async_configure(reauth["flow_id"], ACCOUNT)
            assert result["reason"] == "reauth_successful"
            await hass.async_block_till_done()
            assert len(logins) == 6
            check("paused", "51")
            await hass.config_entries.async_unload(entry.entry_id)
            assert entry.state is config_entries.ConfigEntryState.NOT_LOADED
            with pytest.raises(ServiceValidationError, match="exactly one"):
                await discover()
    finally:
        await server.close()
        await hass.async_stop(force=True)
