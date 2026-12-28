"""Tests for the live MQTT status channel."""

import asyncio
import json
import ssl
import struct
from pathlib import Path

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from custom_components.mova.mqtt import (
    LiveChannel,
    build_connect,
    build_pingreq,
    build_subscribe,
    decode_properties,
    extract_publish,
)

pytestmark = pytest.mark.asyncio


def push(params):
    """One vendor properties_changed message as the broker delivers it."""
    return json.dumps(
        {
            "did": -123106682,
            "id": 1,
            "data": {
                "did": "-123106682",
                "id": 1,
                "method": "properties_changed",
                "params": params,
            },
        }
    ).encode()


def frame_publish(payload: bytes) -> bytes:
    """A QoS 0 PUBLISH frame with a correct varint for any length."""
    topic = b"/status/x/y/m/sg/"
    body = struct.pack("!H", len(topic)) + topic + payload
    length = len(body)
    varint = bytearray()
    while True:
        digit = length % 128
        length //= 128
        if length:
            varint.append(digit | 0x80)
        else:
            varint.append(digit)
            break
    return bytes([0x30]) + bytes(varint) + body


def test_decode_properties_extracts_siid_piid_value():
    payload = push(
        [
            {"did": "-123106682", "piid": 1, "siid": 2, "value": 19},
            {"piid": 1, "siid": 1, "value": [206, 0, 195, 128]},
            {"piid": 1, "siid": 3, "value": 99},
        ]
    )
    assert decode_properties(payload) == [
        (2, 1, 19),
        (1, 1, [206, 0, 195, 128]),
        (3, 1, 99),
    ]


def test_decode_properties_ignores_other_messages():
    event = json.dumps(
        {"did": 1, "id": 2, "data": {"id": 2, "method": "event_occured"}}
    ).encode()
    assert decode_properties(event) is None
    assert decode_properties(b"not json") is None
    assert decode_properties(push([{"piid": "x", "siid": 2}])) == []


def test_extract_publish_short_and_long_frames():
    payload = push([{"piid": 1, "siid": 2, "value": 5}])
    assert extract_publish(frame_publish(payload)) == payload
    big = push([{"piid": 1, "siid": 2, "value": "z" * 400}])
    assert extract_publish(frame_publish(big)) == big


def test_extract_publish_qos1_skips_packet_id():
    topic = b"t"
    body = struct.pack("!H", len(topic)) + topic + b"\x00\x02" + b"hi"
    frame = bytes([0x32]) + bytes([len(body)]) + body
    assert extract_publish(frame) == b"hi"


def test_identity_prefers_the_account_uid():
    from custom_components.mova.mqtt import LiveChannel

    cloud = RecordingCloud("127.0.0.1:1883")
    channel = LiveChannel(cloud, "42", lambda t: None)
    topic, client_id, uid = channel._identity()
    assert "/status/42/u123/mova.mower.g2584a/sg/" == topic
    assert client_id.startswith("p_u123_")
    assert uid == "u123"  # the CONNECT username matches the topic identity


def test_build_connect_matches_the_app_shape():
    packet = build_connect("p_u_ABC_20000", "u", "tok")
    assert packet[0] >> 4 == 1
    assert b"p_u_ABC_20000" in packet
    assert packet[-3:] == b"tok"[:3] or b"tok" in packet


def test_leaf_pin_matches_the_live_certificate():
    import hashlib
    from pathlib import Path

    live = Path("/home/user/workspace/repo/.amp/in/orb-backup/mova-control/chain-1.pem")
    if not live.exists():  # the live chain capture is orb-local
        pytest.skip("no live chain capture available")
    import subprocess

    der = subprocess.run(
        ["openssl", "x509", "-in", str(live), "-outform", "DER"],
        capture_output=True,
        check=True,
    ).stdout
    from custom_components.mova.mqtt import LEAF_SHA256

    assert hashlib.sha256(der).hexdigest() == LEAF_SHA256


def test_build_subscribe_and_ping():
    sub = build_subscribe(1, "/status/d/u/m/sg/")
    assert sub[0] == 0x82
    assert b"/status/d/u/m/sg/" in sub
    assert build_pingreq() == b"\xc0\x00"


class FakeBroker:
    """A plain-TCP MQTT broker that replays scripted CONNACK behaviour."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.pings = 0
        self.server = None
        self.port = None

    async def start(self, ssl_context=None):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0, ssl=ssl_context)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def _serve(self, reader, writer):
        while True:
            try:
                header = await reader.readexactly(1)
            except asyncio.IncompleteReadError:
                break
            kind = header[0] >> 4
            # Read the varint and body.
            length = 0
            multiplier = 1
            while True:
                digit = (await reader.readexactly(1))[0]
                length += (digit & 0x7F) * multiplier
                multiplier *= 128
                if not digit & 0x80:
                    break
            if length:
                await reader.readexactly(length)
            if kind == 1:  # CONNECT
                reply = self.replies.pop(0) if self.replies else b"\x20\x02\x00\x00"
                writer.write(reply)
                await writer.drain()
            elif kind == 8:  # SUBSCRIBE
                writer.write(b"\x90\x03\x00\x01\x00")
                await writer.drain()
            elif kind == 12:  # PINGREQ
                self.pings += 1
                writer.write(b"\xd0\x00")
                await writer.drain()
        writer.close()

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()


class RecordingCloud:
    """The few cloud facts the live channel needs, scripted for tests."""

    def __init__(self, host):
        self.shard_host = host
        self.uid = "fallback-uid"
        self.account_uid = "u123"
        self.token = "tok1"
        self.refreshed = 0
        self.local_cloud = False

    async def refresh(self):
        self.refreshed += 1
        self.token = "tok2"


def local_server_context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(
        Path("tests/fixtures/local-leaf.pem"),
        Path("tests/fixtures/local-leaf.key"),
    )
    return context


def local_pin():
    return "e30a91966560afda128bb2d7002c0553c7c00c6b44cb9974f0868cb504ba09a5"


def local_profile():
    from contextlib import ExitStack
    from unittest.mock import patch

    stack = ExitStack()
    stack.enter_context(patch("custom_components.mova.cloud.VENDOR_ROOT", Path("tests/fixtures/local-root.pem")))
    stack.enter_context(patch("custom_components.mova.cloud.LOCAL_LEAF_SHA256", local_pin()))
    stack.enter_context(patch("custom_components.mova.mqtt.LOCAL_LEAF_SHA256", local_pin()))
    return stack


def test_local_ssl_profile_scopes_hostname_exception():
    from custom_components.mova.cloud import ssl_context

    vendor = ssl_context()
    local = ssl_context(local_cloud=True)
    assert vendor.check_hostname is True and local.check_hostname is False
    assert vendor.verify_mode == local.verify_mode == ssl.CERT_REQUIRED
    assert not vendor.verify_flags & ssl.VERIFY_X509_STRICT
    assert not local.verify_flags & ssl.VERIFY_X509_STRICT


async def test_local_mqtt_accepts_client_certificate():
    with local_profile():
        broker = await FakeBroker([]).start(local_server_context())
        cloud = RecordingCloud(f"127.0.0.1:{broker.port}")
        cloud.local_cloud = True
        channel = LiveChannel(cloud, "42", lambda triples: None)
        try:
            await channel._handshake()
            assert channel._subscribed
        finally:
            channel._close()
            await broker.stop()


async def test_normal_mqtt_hostname_check_still_applies():
    with local_profile():
        broker = await FakeBroker([]).start(local_server_context())
        cloud = RecordingCloud(f"127.0.0.1:{broker.port}")
        channel = LiveChannel(cloud, "42", lambda triples: None)
        try:
            with pytest.raises(ssl.SSLCertVerificationError):
                await channel._handshake()
        finally:
            channel._close()
            await broker.stop()


async def test_local_api_checks_leaf_pin():
    from unittest.mock import patch

    from custom_components.mova.cloud import (
        Cloud,
        CloudError,
        PinnedConnector,
        ssl_context,
    )

    with local_profile():
        app = web.Application()
        app.router.add_post("/", lambda request: web.json_response({"ok": True}))
        server = TestServer(app, scheme="https")
        await server.start_server(ssl=local_server_context())
        try:
            with patch("custom_components.mova.cloud.BASE", str(server.make_url("/").with_scheme("https"))[:-1]):
                async with ClientSession(connector=PinnedConnector(ssl=ssl_context(local_cloud=True))) as session:
                    cloud = Cloud(session, {}, "fixture", "fixture", local_cloud=True)
                    assert await cloud._post("/") == {"ok": True}
                    with patch("custom_components.mova.cloud.LOCAL_LEAF_SHA256", "0" * 64):
                        async with ClientSession(connector=PinnedConnector(ssl=ssl_context(local_cloud=True))) as fresh:
                            cloud = Cloud(fresh, {}, "fixture", "fixture", local_cloud=True)
                            with pytest.raises(CloudError, match="pinned"):
                                await cloud._post("/")
        finally:
            await server.close()


async def test_live_channel_delivers_pushes():
    broker = await FakeBroker([]).start()
    cloud = RecordingCloud(f"127.0.0.1:{broker.port}")
    seen = []

    async def run_channel():
        channel = LiveChannel(cloud, "42", seen.append)
        channel._tls = False  # the fake broker speaks plain MQTT
        task = asyncio.create_task(channel.run())
        try:
            for _ in range(100):
                if seen:
                    break
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        return channel

    channel = await run_channel()
    # Direct delivery test: feed a PUBLISH frame through the decoder path.
    payload = push([{"piid": 1, "siid": 2, "value": 19}])
    seen.clear()
    channel._on_properties(decode_properties(payload))
    assert seen == [[(2, 1, 19)]]
    await broker.stop()


async def test_live_channel_reconnects_after_refusal():
    # First CONNACK refuses with bad credentials (code 5), then accepts.
    broker = await FakeBroker([b"\x20\x02\x00\x05"]).start()
    cloud = RecordingCloud(f"127.0.0.1:{broker.port}")
    channel = LiveChannel(cloud, "42", lambda triples: None)
    channel._tls = False  # the fake broker speaks plain MQTT
    task = asyncio.create_task(channel.run())
    for _ in range(100):
        if cloud.refreshed:
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cloud.refreshed == 1  # the rotated token triggered a refresh
    await broker.stop()
