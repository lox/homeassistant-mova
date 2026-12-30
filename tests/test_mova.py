"""Exercise Core's config flow, state machine and commands without a live account."""

import asyncio
import json
from io import BytesIO
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.request import urlopen

import pytest
from aiohttp import TCPConnector, web
from aiohttp.test_utils import TestServer
from homeassistant import auth, bootstrap, config_entries, core, loader
from homeassistant.components.image import async_get_image
from homeassistant.components.lawn_mower import LawnMowerEntityFeature
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.setup import async_setup_component
from PIL import Image

LOGIN = "/dreame-auth/oauth/token"
LIST = "/dreame-user-iot/iotuserbind/device/listV2"
READ = "/dreame-iot-com-10000/device/sendCommand"
MOWER = {
    "model": "mova.mower.g2584a",
    "did": "42",
    "ver": "4.3.6_0439",
    "bindDomain": "10000.example.invalid",
    "masterUid": "u7",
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
                {"siid": 1, "piid": 1, "value": [206] + [0] * 16 + [195, 128, 206]},
            ]
        },
    }


@pytest.mark.asyncio
async def test_failed_first_refresh_closes_local_client_on_unload():
    """A retry after a failed first refresh must not retain its session."""
    from custom_components.mova import async_setup_entry

    hass = MagicMock()
    hass.data = {}
    entry = MagicMock()
    entry.unique_id = "42"
    entry.data = {}
    client = MagicMock()
    client.close = AsyncMock()
    coordinator = MagicMock()
    coordinator.live_overlay = {}
    coordinator.async_config_entry_first_refresh = AsyncMock(
        side_effect=ConfigEntryNotReady
    )

    with (
        patch("custom_components.mova.make_client", AsyncMock(return_value=client)),
        patch("custom_components.mova.DataUpdateCoordinator", return_value=coordinator),
        pytest.raises(ConfigEntryNotReady),
    ):
        await async_setup_entry(hass, entry)

    entry.async_on_unload.assert_called_once_with(client.close)
    await entry.async_on_unload.call_args.args[0]()
    client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_make_client_builds_dedicated_local_session(tmp_path):
    """Exercise HA's real setup path, not just a directly built ClientSession."""
    from custom_components.mova import make_client

    hass = core.HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    assert await async_setup_component(hass, "network", {})
    client = None
    try:
        with patch("custom_components.mova.load_headers", side_effect=dict):
            client = await make_client(
                hass,
                {
                    "email": "test+au@example.invalid",
                    "password": "fixture-only",
                    "local_cloud": True,
                },
            )
        assert client.local_cloud is True
        assert isinstance(client.session.connector, TCPConnector)
    finally:
        if client is not None:
            await client.close()
        await hass.async_stop()


@pytest.mark.asyncio
async def test_mower(tmp_path, caplog, unused_tcp_port):
    logins = []
    reads = []
    total = "1"
    # Each request needs a fresh web.Response; aiohttp responses are one-use.
    serve = [lambda: web.json_response(reading(13, 100))]
    # A tiny FLV stream the relay can fan out from.
    flv_bytes = b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00" + b"tag-bytes"
    lawn = {
        "mapIndex": 0,
        "totalArea": 100,
        "mowingAreas": {
            "value": [
                [
                    1,
                    {
                        "path": [
                            {"x": x, "y": y}
                            for x, y in [(0, 0), (10000, 0), (10000, 10000), (0, 10000)]
                        ]
                    },
                ]
            ]
        },
        "forbiddenAreas": {"value": []},
        "paths": {"value": []},
    }
    legacy = lawn.copy()
    del legacy["mapIndex"]
    empty = {"mowingAreas": {"value": []}}
    batch = {
        "MAP.0": json.dumps([json.dumps(legacy), json.dumps(empty)]),
        "M_PATH.0": "[[100,200],[400,200],[32767,-32768],[600,200],[900,200]]",
    }
    extras = {
        "MAPL": [[0, 1, 1, 1, 0], [1, 0, 0, 0, 0]],
        "MIHIS": {"area": 301.5, "time": 72, "count": 2},
        "CFG": {"CMS": [34, 56, 78], "WRP": [1, 8, 1]},
    }
    getters = []
    commands = []
    reject = []
    no_p2p = []
    apply_switch = False
    pause_during_inventory = False

    async def handle(request):
        if request.path == LOGIN:
            logins.append(await request.post())
            if len(logins) == 1:
                return web.Response(status=401, text="private-vendor-message")
            if len(logins) == 2:
                return web.Response(status=429, text="private-vendor-message")
            return web.json_response(
                {
                    "access_token": "fixture-token",
                    "expires_in": 3600,
                    "uid": "u7",
                }
            )
        assert request.headers["dreame-auth"] == "bearer fixture-token"
        if request.path == LIST:
            return web.json_response(
                {"data": {"page": {"records": [MOWER], "total": total}}}
            )
        if request.path == "/flv":
            return web.Response(body=flv_bytes)
        if request.path == "/missing":
            return web.Response(status=404)
        if request.path == "/dreame-user-iot/iotuserdata/getDeviceData":
            assert (await request.json())["did"] == "42"
            return web.json_response({"code": 0, "data": batch})
        if request.path.startswith("/dreame-third-video/tx/"):
            payloads = {
                "accesstoken": {"token": "tx-token", "expireAt": 99, "userId": "u1"},
                "getIdentity": {
                    "deviceId": "ch1",
                    "deviceName": "dn1",
                    "productId": "p1",
                    "secretId": "sid",
                    "secretKey": "skey",
                },
                "getP2PInfo": {"p2pInfo": "p2p-text"},
            }
            kind = request.path.rsplit("/", 1)[-1]
            call = await request.json()
            assert call["os"] == 1
            if kind in ("getIdentity", "getP2PInfo"):
                assert call["did"] == "42"
                assert call["accesstoken"] == call["accessToken"] == "tx-token"
            if kind == "getIdentity":
                assert call["uid"] == "u7" and call["model"] == "mova.mower.g2584a"
            payload = {} if kind == "getP2PInfo" and no_p2p else payloads[kind]
            return web.json_response(
                {"code": 0, "success": True, "data": {"data": payload}}
            )
        assert request.path == READ
        call = await request.json()
        data = call["data"]
        if data["method"] == "get_properties" and len(data["params"]) != 3:
            reads.append(call)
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
        if data["method"] == "action":
            params = data["params"]
            if params.get("siid") == 2:
                first = params["in"][0]
                if first.get("m") == "g":
                    if first["t"] == "MAPL" and pause_during_inventory:
                        serve[0] = lambda: web.json_response(reading(3, 51))
                    getters.append(params)
                    item = {"r": 0, "t": first["t"], "d": extras.get(first["t"])}
                    return web.json_response(
                        {"code": 0, "data": {"result": {"out": [item]}}}
                    )
                # App task controls reply like reads, without the payload.
                commands.append(params)
                if first.get("o") == 200 and apply_switch:
                    target = first["d"]["idx"]
                    extras["MAPL"] = [[i, int(i == target), 1, 1, 0] for i in (0, 1)]
                return web.json_response(
                    {"code": 0, "data": {"result": {"out": [{"r": 0}]}}}
                )
            # Ordinary service-5 actions answer with the mower's envelope.
            commands.append(params)
            code = reject.pop(0) if reject else 0
            out = (
                []
                if code is None
                else [{"code": code, "value": {"m": "r", "q": 1, "r": code}}]
            )
            return web.json_response(
                {"code": 0, "data": {"result": {"code": 0, "out": out}}}
            )
        reads.append(call)
        return serve[0]()

    app = web.Application()
    app.router.add_post("/{path:.*}", handle)
    server = TestServer(app)
    await server.start_server()
    hass = core.HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    try:
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await loader.async_get_custom_components(hass)
        assert await bootstrap.async_load_base_functionality(hass)
        hass.auth = await auth.auth_manager_from_config(hass, [], [])
        for domain in ("network", "homeassistant", "persistent_notification"):
            assert await async_setup_component(hass, domain, {})
        assert await async_setup_component(
            hass,
            "http",
            {"http": {"server_host": "127.0.0.1", "server_port": unused_tcp_port}},
        )
        await hass.async_start()

        class StubLive:
            # The real channel runs forever; the camera section's
            # wait_background_tasks would never finish beside it.
            instances: ClassVar[list] = []

            def __init__(self, cloud, did, on_properties):
                self.on_properties = on_properties
                StubLive.instances.append(self)

            async def run(self):
                return  # the real client has its own suite; here it ends

        with (
            patch("custom_components.mova.cloud.BASE", str(server.make_url("/"))[:-1]),
            patch("custom_components.mova.load_headers", side_effect=dict),
            patch("custom_components.mova.LiveChannel", StubLive),
        ):
            flow = hass.config_entries.flow
            result = await flow.async_init("mova", context={"source": "user"})
            fid = result["flow_id"]
            result = await flow.async_configure(fid, ACCOUNT)
            assert result["errors"] == {"base": "invalid_auth"}
            assert not hass.config_entries.async_entries("mova")
            assert "private-vendor-message" not in caplog.text
            print("401: invalid_auth, no entry", flush=True)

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
                print(error, detail, flush=True)
            total = "1"
            result = await flow.async_configure(fid, ACCOUNT)
            await hass.async_block_till_done()
            entry = result["result"]
            assert entry.state is config_entries.ConfigEntryState.LOADED
            (mower,) = hass.states.async_all("lawn_mower")
            sensors = {s.entity_id: s.state for s in hass.states.async_all("sensor")}
            prefix = "sensor.lidax_ultra_2000_awd_"
            battery = hass.states.get(prefix + "battery")
            assert sensors[prefix + "wi_fi_signal"] == "-61"
            assert sensors[prefix + "cellular_signal"] == "unknown"
            assert sensors[prefix + "blade_usage"] == "34"
            assert sensors[prefix + "brush_usage"] == "56"
            assert sensors[prefix + "time_since_maintenance"] == "78"
            assert sensors[prefix + "rain_delay"] == "8"
            assert sensors[prefix + "mowing_sessions"] == "2"
            assert sensors[prefix + "mowing_time"] == "72"
            assert sensors[prefix + "area_mown"] == "301.5"
            assert (
                hass.states.get(
                    "binary_sensor.lidax_ultra_2000_awd_rain_protection"
                ).state
                == "on"
            )
            image = hass.states.get("image.lidax_ultra_2000_awd_mowing_map")
            png = await async_get_image(hass, image.entity_id)
            assert png.content_type == "image/png"
            pic = Image.open(BytesIO(png.content))
            assert (
                pic.getpixel((300, 845))
                != pic.getpixel((600, 845))
                == pic.getpixel((600, 700))
            )
            assert sensors[prefix + "mowing_zones"] == "1"
            assert sensors[prefix + "no_go_areas"] == "0"
            assert float(sensors[prefix + "mapped_area"]) == 100
            assert mower.attributes["supported_features"] == (
                LawnMowerEntityFeature.START_MOWING
                | LawnMowerEntityFeature.PAUSE
                | LawnMowerEntityFeature.DOCK
            )
            (button,) = hass.states.async_all("button")
            assert button.entity_id == "button.lidax_ultra_2000_awd_mow_zone_1"
            assert button.state != "unavailable"
            assert battery.attributes["unit_of_measurement"] == "%"

            def check(activity, percent):
                actual = tuple(
                    hass.states.get(s.entity_id).state for s in (mower, battery)
                )
                assert actual == (activity, percent)
                print(*actual, flush=True)

            check("docked", "100")
            # Both lawns have zone 1. Neither list order nor zone ID identifies the lawn.
            second_lawn = dict(lawn, totalArea=50, mapIndex=1)
            single = extras["MAPL"]
            dual = [[1, 1, 1, 1, 0], [0, 0, 1, 1, 0]]
            extras["MAPL"] = dual
            batch["MAP.0"] = json.dumps([json.dumps(second_lawn), json.dumps(lawn)])
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()
            other = "button.lidax_ultra_2000_awd_map_2_mow_zone_1"
            assert hass.states.get(other).state != "unavailable"
            assert hass.states.get(prefix + "active_map").state == "2"
            for i, area in [(1, 100), (2, 50)]:
                state = hass.states.get(f"image.lidax_ultra_2000_awd_map_{i}")
                assert state.attributes["mapped"] == area
            assert float(hass.states.get(prefix + "mapped_area").state) == 50
            assert hass.states.get(button.entity_id).state == "unavailable"
            assert hass.states.get("button.lidax_ultra_2000_awd_mow_zone_2") is None
            second_png = await async_get_image(hass, image.entity_id)
            assert second_png.content != png.content  # ambiguous M_PATH is omitted
            extras["MAPL"] = single
            batch["MAP.0"] = json.dumps([json.dumps(lawn)])
            await entry.runtime_data.async_refresh()
            assert entry.runtime_data.data["zone_ids"] == [1]
            assert hass.states.get(button.entity_id).state != "unavailable"
            batch.pop("M_PATH.0")
            extras["CFG"] = {"WRP": [0, 0]}
            for fresh, activity, percent in [
                (lambda: web.json_response(reading(1, 73)), "mowing", "73"),
                (lambda: web.json_response(reading(5, 73, -1)), "returning", "unknown"),
                (lambda: web.Response(status=503), "unavailable", "unavailable"),
                (lambda: web.json_response(reading(6, 0)), "docked", "0"),
            ]:
                serve[0] = fresh
                await entry.runtime_data.async_refresh()
                check(activity, percent)
                if activity == "mowing":
                    assert hass.states.get(image.entity_id).state != image.state
                    assert (
                        await async_get_image(hass, image.entity_id)
                    ).content != png.content
                    assert (
                        hass.states.get(
                            "binary_sensor.lidax_ultra_2000_awd_rain_protection"
                        ).state
                        == "off"
                    )
                    assert hass.states.get(prefix + "blade_usage").state == "unknown"
                    batch["MAP.0"] = "bad map"
                else:
                    assert hass.states.get(image.entity_id).state == "unavailable"

            batch["MAP.0"] = json.dumps([json.dumps(lawn)])
            await entry.runtime_data.async_refresh()
            assert hass.states.get(button.entity_id).state != "unavailable"
            assert len(logins) == 5
            assert logins[-1]["country"] == "AU"
            assert len(reads) == 8
            for call in reads:
                body = call["data"]
                assert body["method"] == "get_properties"
                assert body["params"] == [
                    {"did": "42", "siid": i, "piid": 1} for i in (2, 3, 1)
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
            assert len(reads[8:]) == 8
            keys = []
            for call in reads[8:]:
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
            assert len(reads) == 18 and len(logins) == 5
            check("docked", "0")
            discovery_error = None
            assert (
                getters
                == [
                    {"did": "42", "siid": 2, "aiid": 50, "in": [{"m": "g", "t": kind}]}
                    for kind in ("MIHIS", "CFG", "MAPL")
                ]
                * 7
            )

            # A live push updates the entities without touching the poll:
            # state, battery and the heartbeat's signals, with the same
            # value checks the poll applies.
            reads_before = len(reads)
            StubLive.instances[0].on_properties(
                [
                    (2, 1, 1),
                    (3, 1, 77),
                    (
                        1,
                        1,
                        [
                            206,
                            0,
                            0,
                            0,
                            0,
                            0,
                            0,
                            0,
                            0,
                            0,
                            128,
                            100,
                            1,
                            255,
                            0,
                            0,
                            241,
                            195,
                            128,
                            206,
                        ],
                    ),
                    (2, 1, "not-an-int"),
                ]
            )
            await hass.async_block_till_done()
            check("mowing", "77")
            assert sensors[prefix + "wi_fi_signal"] == "-61"
            assert len(reads) == reads_before  # no cloud read happened
            StubLive.instances[0].on_properties([(2, 1, "junk")])
            await hass.async_block_till_done()
            check("mowing", "77")  # junk values never reach the cache

            # A push that lands while a poll is running survives it: the
            # in-flight poll read older values but must not overwrite them.
            import time as _time

            serve[0] = lambda: web.json_response(reading(2, 90))
            task = asyncio.create_task(entry.runtime_data.async_refresh())
            await asyncio.sleep(0)
            entry.runtime_data.live_overlay = {
                "activity": (_time.monotonic(), 1),
                "battery": (_time.monotonic(), 64),
            }
            await task
            check("mowing", "64")

            # Commands: start from docked, resume a paused task, pause, dock.
            async def call(domain, service, entity_id):
                await hass.services.async_call(
                    domain, service, {"entity_id": entity_id}, blocking=True
                )
                await hass.async_block_till_done()

            # Standard commands still work without inventory or a map snapshot.
            extras["MAPL"] = []
            with pytest.raises(HomeAssistantError, match="active lawn"):
                await call("lawn_mower", "start_mowing", mower.entity_id)
            assert not commands
            await call("lawn_mower", "start_mowing", mower.entity_id)
            extras["MAPL"] = single
            snapshot = batch.pop("MAP.0")
            serve[0] = lambda: web.json_response(reading(2, 51))
            await entry.runtime_data.async_refresh()
            pause_during_inventory = True
            await call("lawn_mower", "start_mowing", mower.entity_id)
            pause_during_inventory = False
            batch["MAP.0"] = snapshot
            serve[0] = lambda: web.json_response(reading(1, 73))
            await entry.runtime_data.async_refresh()
            await call("lawn_mower", "pause", mower.entity_id)
            await call("lawn_mower", "dock", mower.entity_id)
            assert hass.data["button"].get_entity(button.entity_id).available
            await call("button", "press", button.entity_id)
            assert commands == [
                {"did": "42", "siid": 5, "aiid": 1, "in": []},
                {
                    "did": "42",
                    "siid": 2,
                    "aiid": 50,
                    "in": [{"m": "a", "p": 0, "o": 5}],
                },
                {"did": "42", "siid": 5, "aiid": 4, "in": []},
                {"did": "42", "siid": 5, "aiid": 2, "in": []},
                {"did": "42", "siid": 5, "aiid": 3, "in": []},
                {
                    "did": "42",
                    "siid": 2,
                    "aiid": 50,
                    "in": [{"m": "a", "p": 0, "o": 102, "d": {"region": [1]}}],
                },
            ]
            # Start skips when a fresh read says the mower is already mowing,
            # even when the coordinator's data still says docked.
            serve[0] = lambda: web.json_response(reading(6, 0))
            await entry.runtime_data.async_refresh()
            serve[0] = lambda: web.json_response(reading(1, 73))
            await call("lawn_mower", "start_mowing", mower.entity_id)
            # It also refuses to start while the mower drives between the
            # dock and a task (19), so a start cannot replace that task.
            serve[0] = lambda: web.json_response(reading(19, 100))
            with pytest.raises(HomeAssistantError):
                await call("lawn_mower", "start_mowing", mower.entity_id)
            assert len(commands) == 6
            # A command the mower rejects fails the service call, not silently.
            reject.append(1)
            with pytest.raises(HomeAssistantError):
                await call("lawn_mower", "pause", mower.entity_id)
            assert commands[-1] == {"did": "42", "siid": 5, "aiid": 4, "in": []}
            # An empty acknowledgement is not an acknowledgement either.
            reject.append(None)
            with pytest.raises(HomeAssistantError):
                await call("lawn_mower", "pause", mower.entity_id)
            # Zone buttons join when a map that failed at setup reads again,
            # and an odd index loses only its button, not the whole map.
            record = lawn["mowingAreas"]["value"][0][1]
            grown = {
                **lawn,
                "mowingAreas": {"value": [[0, record], [2, record], [3, record]]},
            }
            batch["MAP.0"] = json.dumps([json.dumps(grown)])
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()
            assert {b.entity_id for b in hass.states.async_all("button")} == {
                "button.lidax_ultra_2000_awd_mow_zone_1",
                "button.lidax_ultra_2000_awd_mow_zone_2",
                "button.lidax_ultra_2000_awd_mow_zone_3",
                other,
            }

            batch["MAP.0"] = json.dumps([json.dumps(lawn), json.dumps(second_lawn)])
            extras["MAPL"] = dual
            serve[0] = lambda: web.json_response(reading(13, 100))
            await entry.runtime_data.async_refresh()
            selector = "select.lidax_ultra_2000_awd_mowing_map"

            async def select_first():
                await hass.services.async_call(
                    "select",
                    "select_option",
                    {"entity_id": selector, "option": "Map 1"},
                    blocking=True,
                )

            before = len(commands)
            with pytest.raises(HomeAssistantError, match="did not confirm"):
                await select_first()
            assert commands[before:] == [
                {
                    "did": "42",
                    "siid": 2,
                    "aiid": 50,
                    "in": [{"m": "a", "p": 0, "o": 200, "d": {"idx": 0}}],
                }
            ]
            assert hass.states.get(selector).state == "Map 2"
            serve[0] = lambda: web.json_response(reading(3, 80))
            with pytest.raises(HomeAssistantError, match="docked"):
                await select_first()
            serve[0] = lambda: web.json_response(reading(13, 100))
            await entry.runtime_data.async_refresh()
            # The app changed lawns between HA's last poll and the press.
            extras["MAPL"] = [[0, 1, 1, 1], [1, 0, 1, 1]]
            with pytest.raises(HomeAssistantError, match="current map"):
                await call("button", "press", other)
            assert len(commands) == before + 1
            assert hass.states.get(selector).state == "Map 1"
            assert hass.states.get(prefix + "mapped_area").state == "100.0"
            await call("button", "press", button.entity_id)
            assert commands[-1]["in"][0]["d"] == {"region": [1]}
            extras["MAPL"] = dual
            with pytest.raises(HomeAssistantError, match="active lawn"):
                await call("lawn_mower", "start_mowing", mower.entity_id)
            assert len(commands) == before + 2
            apply_switch = True
            await select_first()
            assert hass.states.get(selector).state == "Map 1"
            assert hass.states.get(other).state == "unavailable"
            assert hass.states.get(button.entity_id).state != "unavailable"
            extras["MAPL"] = [[0, 1, 1, 1], [1, 1, 1, 1]]
            before = len(commands)
            with pytest.raises(HomeAssistantError, match="active lawn"):
                await call("lawn_mower", "start_mowing", mower.entity_id)
            assert hass.states.get(prefix + "active_map").state == "unknown"
            for entity in (selector, image.entity_id, button.entity_id, other):
                assert hass.states.get(entity).state == "unavailable"
            batch["MAP.0"] = json.dumps([json.dumps(lawn)])
            with pytest.raises(HomeAssistantError, match="active lawn"):
                await call("lawn_mower", "start_mowing", mower.entity_id)
            assert len(commands) == before
            extras["MAPL"] = dual
            batch["M_PATH.0"] = "[[100,200],[400,200]]"
            first = "image.lidax_ultra_2000_awd_map_1"
            for partial in ([lawn], [lawn, dict(second_lawn, totalArea=0)]):
                batch["MAP.0"] = json.dumps(list(map(json.dumps, partial)))
                await entry.runtime_data.async_refresh()
                assert (
                    await async_get_image(hass, first)
                ).content == second_png.content
                assert hass.states.get(selector).state == "unavailable"
                assert hass.states.get(prefix + "active_map").state == "2"
            await call("lawn_mower", "start_mowing", mower.entity_id)
            assert commands[-1] == {"did": "42", "siid": 5, "aiid": 1, "in": []}
            # Bad geometry on the inactive lawn does not invalidate its slot ID.
            extras["MAPL"] = [[0, 1, 1, 1], [1, 0, 1, 1]]
            await entry.runtime_data.async_refresh()
            assert hass.states.get(image.entity_id).attributes["mapped"] == 100
            assert hass.states.get(button.entity_id).state != "unavailable"
            assert hass.states.get(selector).state == "unavailable"
            # Unresolved identities leave only individually identifiable images.
            for bad in (legacy, dict(second_lawn, mapIndex=2), lawn):
                batch["MAP.0"] = json.dumps([json.dumps(bad), json.dumps(lawn)])
                await entry.runtime_data.async_refresh()
                assert (hass.states.get(first).state == "unavailable") == (bad == lawn)
                assert hass.states.get(button.entity_id).state == "unavailable"
                assert hass.states.get(selector).state == "unavailable"
            extras["MAPL"] = single
            batch["MAP.0"] = json.dumps([json.dumps(lawn)])
            await entry.runtime_data.async_refresh()
            assert (await async_get_image(hass, first)).content == second_png.content
            batch.pop("M_PATH.0")
            extras["MAPL"] = []
            # An unnumbered snapshot after a deletion could be the old lawn.
            batch["MAP.0"] = json.dumps([json.dumps(legacy), json.dumps(empty)])
            await entry.runtime_data.async_refresh()
            assert hass.states.get(image.entity_id).state == "unavailable"
            assert hass.states.get(button.entity_id).state == "unavailable"
            assert hass.states.get(prefix + "active_map").state == "unknown"
            extras["MAPL"] = single
            await entry.runtime_data.async_refresh()
            assert hass.states.get(image.entity_id).state == "unavailable"
            assert hass.states.get(prefix + "mapped_area").state == "unknown"
            assert hass.states.get(button.entity_id).state == "unavailable"
            assert hass.states.get(prefix + "active_map").state == "1"
            batch["MAP.0"] = json.dumps([json.dumps(grown)])

            # The camera entity captures on demand through the lazy FLV
            # relay, which owns the mower's single camera connection.
            from custom_components.mova import relay as relay_module
            from custom_components.mova.video import VideoError

            (camera_state,) = hass.states.async_all("camera")
            assert camera_state.entity_id == "camera.lidax_ultra_2000_awd_camera"
            assert camera_state.attributes["supported_features"] & 2  # STREAM
            events = []

            class FakeStream:
                def __init__(self, command, env, credentials, library):
                    events.append(("worker", credentials["p2p_info"], str(library)))

                def start(self):
                    events.append("start")
                    self.url = str(server.make_url("/flv"))

                def stop(self):
                    events.append("stop")

            async def fake_ensure(session):
                events.append("ensure")

            def fake_frame_from(url, timeout=25):
                events.append("ffmpeg")
                with urlopen(url) as reply:
                    reply.read(16)
                return b"jpeg-bytes"

            async def snap(name):
                await hass.services.async_call(
                    "camera",
                    "snapshot",
                    {
                        "entity_id": camera_state.entity_id,
                        "filename": str(tmp_path / name),
                    },
                    blocking=True,
                )

            on = {"m": "a", "p": 0, "o": 400, "d": {"on": True}}
            off = {"m": "a", "p": 0, "o": 400, "d": {"on": False}}

            serve[0] = lambda: web.json_response(reading(2, 90))
            await entry.runtime_data.async_refresh()
            with (
                patch("custom_components.mova.camera.Stream", FakeStream),
                patch("custom_components.mova.xp2p_assets.ensure", fake_ensure),
                patch("custom_components.mova.camera.frame_from", fake_frame_from),
                patch.object(relay_module, "IDLE_GRACE", 0.2),
            ):
                # The first view has no frame yet and starts the capture.
                await snap("empty.jpg")
                await hass.async_block_till_done(wait_background_tasks=True)
                assert events == [
                    "ffmpeg",
                    "ensure",
                    ("worker", "p2p-text", events[2][2]),
                    "start",
                    "stop",
                ]
                assert events[2][2].endswith("libiot_video_demo.so")
                assert commands[-2:] == [
                    {"did": "42", "siid": 2, "aiid": 50, "in": [on]},
                    {"did": "42", "siid": 2, "aiid": 50, "in": [off]},
                ]

                # Later views serve the cached frame; the throttle keeps
                # further captures away while the cache is fresh.
                await snap("cam.jpg")
                assert (tmp_path / "cam.jpg").read_bytes() == b"jpeg-bytes"
                await snap("cam2.jpg")
                assert len(events) == 5

                # A failed capture keeps the last frame and switches off.
                class FailingStream(FakeStream):
                    def start(self):
                        events.append("start")
                        self.url = str(server.make_url("/missing"))

                def empty_frame_from(url, timeout=25):
                    with urlopen(url) as reply:
                        reply.read(16)
                    raise VideoError("The frame extraction produced no image.")

                with (
                    patch("custom_components.mova.camera.Stream", FailingStream),
                    patch("custom_components.mova.xp2p_assets.ensure", fake_ensure),
                    patch("custom_components.mova.camera.frame_from", empty_frame_from),
                    patch.object(relay_module, "IDLE_GRACE", 0.2),
                    patch("custom_components.mova.camera.REFRESH_SECONDS", 0),
                ):
                    await snap("failed.jpg")
                    await hass.async_block_till_done(wait_background_tasks=True)
                assert (tmp_path / "failed.jpg").read_bytes() == b"jpeg-bytes"
                assert commands[-2:] == [
                    {"did": "42", "siid": 2, "aiid": 50, "in": [on]},
                    {"did": "42", "siid": 2, "aiid": 50, "in": [off]},
                ]
                assert events[-3:] == [
                    ("worker", "p2p-text", events[-3][2]),
                    "start",
                    "stop",
                ]
                assert hass.states.get(camera_state.entity_id).attributes[
                    "last_error"
                ] == ("The mower camera did not deliver a frame")

                # An empty frame is not cached, and a failing stop still
                # leaves the camera switched off.
                class EmptyStopStream(FakeStream):
                    def stop(self):
                        raise OSError("stop failed")

                with (
                    patch("custom_components.mova.camera.Stream", EmptyStopStream),
                    patch("custom_components.mova.xp2p_assets.ensure", fake_ensure),
                    patch("custom_components.mova.camera.frame_from", empty_frame_from),
                    patch.object(relay_module, "IDLE_GRACE", 0.2),
                    patch("custom_components.mova.camera.REFRESH_SECONDS", 0),
                ):
                    await snap("emptyframe.jpg")
                    assert (tmp_path / "emptyframe.jpg").read_bytes() == b"jpeg-bytes"
                    await hass.async_block_till_done(wait_background_tasks=True)
                assert commands[-2:] == [
                    {"did": "42", "siid": 2, "aiid": 50, "in": [on]},
                    {"did": "42", "siid": 2, "aiid": 50, "in": [off]},
                ]

            # While docked views serve the last frame without capturing.
            serve[0] = lambda: web.json_response(reading(6, 90))
            await entry.runtime_data.async_refresh()
            await snap("docked.jpg")
            assert (tmp_path / "docked.jpg").read_bytes() == b"jpeg-bytes"
            assert commands[-1] == {"did": "42", "siid": 2, "aiid": 50, "in": [off]}

            # A withheld p2p info captures nothing and never switches on.
            # A withheld p2p info captures nothing and never switches on.
            no_p2p.append(True)
            with (
                patch("custom_components.mova.camera.Stream", FakeStream),
                patch("custom_components.mova.xp2p_assets.ensure", fake_ensure),
                patch("custom_components.mova.camera.frame_from", empty_frame_from),
                patch.object(relay_module, "IDLE_GRACE", 0.2),
                patch("custom_components.mova.camera.REFRESH_SECONDS", 0),
            ):
                serve[0] = lambda: web.json_response(reading(2, 88))
                await entry.runtime_data.async_refresh()
                await snap("nop2p.jpg")
                assert (tmp_path / "nop2p.jpg").read_bytes() == b"jpeg-bytes"
                await hass.async_block_till_done(wait_background_tasks=True)
            assert commands[-1] == {"did": "42", "siid": 2, "aiid": 50, "in": [off]}
            assert hass.states.get(camera_state.entity_id).attributes["last_error"] == (
                "The mower camera did not deliver a frame: "
                "The mower is not publishing its camera"
            )

            # Reconfigure moves the existing entry to local mode without
            # replacing its registry entities or their dashboard IDs.
            from homeassistant.helpers import entity_registry as er

            registry = er.async_get(hass)
            extras["MAPL"] = dual
            await entry.runtime_data.async_refresh()
            extras["MAPL"] = []
            batch.pop("MAP.0")
            serve[0] = lambda: web.json_response(reading(13, 99))
            entity_ids = {
                item.entity_id
                for item in registry.entities.values()
                if item.config_entry_id == entry.entry_id
            }
            result = await flow.async_init(
                "mova",
                context={"source": "reconfigure", "entry_id": entry.entry_id},
            )
            result = await flow.async_configure(
                result["flow_id"], dict(ACCOUNT, local_cloud=True)
            )
            await hass.async_block_till_done()
            assert result["reason"] == "reconfigure_successful"
            assert entry.data["local_cloud"] is True
            assert hass.config_entries.async_get_entry(entry.entry_id) is entry
            assert entity_ids == {
                item.entity_id
                for item in registry.entities.values()
                if item.config_entry_id == entry.entry_id
            }
            assert entry.state is config_entries.ConfigEntryState.LOADED

            before = len(commands)
            with pytest.raises(HomeAssistantError, match="active lawn"):
                await call("lawn_mower", "start_mowing", mower.entity_id)
            assert len(commands) == before
            serve[0] = lambda: web.Response(status=401)
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()
            assert len(logins) == 6
            (reauth,) = flow.async_progress_by_handler("mova")
            assert reauth["context"]["source"] == "reauth"
            # Reauthentication must also retain protection without either map read.
            serve[0] = lambda: web.json_response(reading(3, 51))
            result = await flow.async_configure(reauth["flow_id"], ACCOUNT)
            await hass.async_block_till_done()
            assert result["reason"] == "reauth_successful"
            assert len(logins) == 7
            check("paused", "51")
            before = len(commands)
            with pytest.raises(HomeAssistantError, match="active lawn"):
                await call("lawn_mower", "start_mowing", mower.entity_id)
            extras["MAPL"] = [[0, 0, 1, 1], [1, 0, 1, 1]]
            with pytest.raises(HomeAssistantError, match="active lawn"):
                await call("lawn_mower", "start_mowing", mower.entity_id)
            assert len(commands) == before
            extras["MAPL"] = dual
            await entry.runtime_data.async_refresh()
            await call("lawn_mower", "start_mowing", mower.entity_id)
            assert commands[-1]["in"] == [{"m": "a", "p": 0, "o": 5}]
            await hass.config_entries.async_unload(entry.entry_id)
            assert entry.state is config_entries.ConfigEntryState.NOT_LOADED
            with pytest.raises(ServiceValidationError, match="exactly one"):
                await discover()
    finally:
        await server.close()
        await hass.async_stop(force=True)
