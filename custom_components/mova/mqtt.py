"""The vendor's live MQTT status channel, as a minimal subscribe-only client.

The app receives push updates for state, battery and telemetry on this
channel; Home Assistant gets them the same way. MQTT 3.1.1 with QoS 0
and clean sessions is small enough to speak directly over asyncio streams,
which keeps the integration free of the paho dependency that only ships
with Home Assistant's own MQTT integration.
"""

import asyncio
import hashlib
import json
import logging
import random
import ssl
import struct
import time
from pathlib import Path

from .cloud import MODEL

_LOGGER = logging.getLogger(__name__)

# The broker drops clients that send nothing within 1.5 x keepalive, so a
# ping goes out on a fixed 25-second rhythm no matter how busy the line is.
KEEPALIVE = 50
PING_INTERVAL = 25
# No MQTT frame from this broker is anywhere near this big.
MAX_FRAME = 1 << 24
# The vendor leaf omits Authority Key Identifier, which OpenSSL's strict
# flag rejects, so the chain check cannot stay strict; the broker's exact
# server certificate is therefore pinned by digest, on top of the chain
# and hostname checks, to close what relaxing strict would open.
LEAF_SHA256 = "4c0c54787c23cde27885dbf5fed6c30fc73d5b9a4f988587c483d017280b7a71"
# The vendor leaf omits Authority Key Identifier; strict mode rejects it.
VENDOR_ROOT = Path(__file__).parent / "certs" / "vendor-root.pem"


class MqttError(RuntimeError):
    """The live channel could not be established."""


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        digit = value % 128
        value //= 128
        if value:
            out.append(digit | 0x80)
        else:
            out.append(digit)
            return bytes(out)


def _utf8(value: str) -> bytes:
    raw = value.encode()
    return struct.pack("!H", len(raw)) + raw


def build_connect(client_id: str, username: str, password: str) -> bytes:
    """MQTT 3.1.1 CONNECT with clean session and the account credentials."""
    payload = _utf8("MQTT") + bytes([4, 0x02]) + struct.pack("!H", KEEPALIVE)
    payload += _utf8(client_id)
    payload += _utf8(username) + _utf8(password)
    return bytes([0x10]) + _varint(len(payload)) + payload


def build_subscribe(packet_id: int, topic: str) -> bytes:
    body = struct.pack("!H", packet_id) + _utf8(topic) + bytes([0])
    return bytes([0x82]) + _varint(len(body)) + body


def build_pingreq() -> bytes:
    return b"\xc0\x00"


def extract_publish(frame: bytes):
    """Return the payload of one PUBLISH frame, or None for other kinds."""
    kind = frame[0] >> 4
    if kind != 3:
        return None
    offset = 1
    while frame[offset] & 0x80:  # skip the remaining-length varint
        offset += 1
    offset += 1
    if len(frame) < offset + 2:
        raise MqttError("Truncated PUBLISH frame.")
    length = struct.unpack_from("!H", frame, offset)[0]
    start = offset + 2 + length
    # QoS 0 carries no packet identifier after the topic.
    if frame[0] & 0x06:
        start += 2
    if len(frame) < start:
        raise MqttError("Truncated PUBLISH frame.")
    return frame[start:]


def decode_properties(payload: bytes):
    """Return the (siid, piid, value) triples of one push message."""
    try:
        message = json.loads(payload.decode())
    except (ValueError, UnicodeDecodeError):
        return None
    inner = message.get("data") if isinstance(message, dict) else None
    if not isinstance(inner, dict):
        return None
    if inner.get("method") != "properties_changed":
        return None
    params = inner.get("params")
    if not isinstance(params, list):
        return None
    triples = []
    for param in params:
        if not isinstance(param, dict):
            continue
        siid, piid, value = param.get("siid"), param.get("piid"), param.get("value")
        if type(siid) is int and type(piid) is int:
            triples.append((siid, piid, value))
    return triples


class LiveChannel:
    """Feed the coordinator from the vendor's status topic."""

    def __init__(self, cloud, did, on_properties):
        self._cloud = cloud
        self._did = did
        self._on_properties = on_properties
        self._reader = None
        self._writer = None
        self._subscribed = False
        self._subscribed_at = 0.0
        self._refused = False
        # Tests drive the channel over plain sockets; production always TLS.
        self._tls = True
        self._ssl = None

    def _identity(self):
        agent = "".join(random.choice("ABCDEF") for _ in range(13))
        host = (self._cloud.shard_host or "broker").split(".")[0]
        uid = getattr(self._cloud, "account_uid", None) or self._cloud.uid
        if not isinstance(uid, str) or not uid.strip():
            raise MqttError("No account uid for the live channel.")
        return (
            f"/status/{self._did}/{uid}/{MODEL}/sg/",
            f"p_{uid}_{agent}_{host}",
            uid,
        )

    async def _ssl_context(self):
        # Loading the trust stores blocks; build the context once, off the
        # event loop, and reuse it for every reconnect.
        if self._ssl is None:

            def build():
                context = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
                context.verify_flags &= ~ssl.VERIFY_X509_STRICT
                context.load_verify_locations(cadata=VENDOR_ROOT.read_text())
                return context

            self._ssl = await asyncio.to_thread(build)
        return self._ssl

    async def _read_frame(self) -> bytes:
        header = bytearray(await self._reader.readexactly(1))
        multiplier = 1
        length = 0
        while True:
            digit = (await self._reader.readexactly(1))[0]
            header.append(digit)
            length += (digit & 0x7F) * multiplier
            multiplier *= 128
            if not digit & 0x80:
                break
        if length > MAX_FRAME:
            raise MqttError("MQTT frame larger than the broker should send.")
        body = await self._reader.readexactly(length)
        return bytes(header) + body

    async def run(self):
        """Connect, subscribe, and push properties until cancelled."""
        reconnect_delay = 1.0
        while True:
            try:
                await self._session()
            except asyncio.CancelledError:
                self._close()
                raise
            except BaseException as exc:  # noqa: BLE001 - reconnect anyway
                # A session that had subscribed was healthy; its drop starts
                # the backoff over, while failures keep growing it.
                self._close()
                _LOGGER.debug("Live channel down: %s; reconnecting", exc)
                # A subscription that lived past a keepalive window was a
                # healthy session; a drop from it starts the backoff over,
                # while a broker that flaps subscriptions keeps growing it.
                if self._subscribed and (
                    time.monotonic() - self._subscribed_at > KEEPALIVE
                ):
                    reconnect_delay = 1.0
                self._subscribed = False
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 2, 300)

    def _close(self):
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        self._reader = None

    async def _session(self):
        # The handshake gets its own window; a stalled broker returns to
        # the reconnect loop instead of hanging the channel. The pump then
        # runs unbounded beside its pinger, dropping only a quiet line.
        async with asyncio.timeout(KEEPALIVE):
            await self._handshake()
        pinger = asyncio.create_task(self._ping_loop())
        try:
            await self._pump()
        finally:
            pinger.cancel()
            try:
                await pinger
            except asyncio.CancelledError:
                pass

    async def _handshake(self):
        topic, client_id, uid = self._identity()
        host, _, port = (self._cloud.shard_host or "").rpartition(":")
        if not port.isdigit():
            host, port = self._cloud.shard_host or "", 19974
        # Tests talk to plain sockets; the vendor broker always has TLS.
        context = await self._ssl_context() if self._tls else None
        self._reader, self._writer = await asyncio.open_connection(
            host, int(port), ssl=context
        )
        # The pinned identity: only this exact server certificate is
        # accepted, so the relaxed strict flag cannot admit a substitute.
        if context is not None:
            der = self._writer.transport.get_extra_info("ssl_object").getpeercert(
                binary_form=True
            )
            if hashlib.sha256(der).hexdigest() != LEAF_SHA256:
                raise MqttError("The MQTT broker's certificate is not the pinned one.")
        self._writer.write(build_connect(client_id, uid, self._cloud.token))
        await self._writer.drain()
        reply = await self._read_frame()
        if len(reply) < 4 or reply[0] >> 4 != 2 or reply[3] != 0:
            code = reply[3] if len(reply) > 3 else -1
            if code in (4, 5) and not self._refused:
                # The token rotated since sign-in; one refresh covers an
                # outage, so a persistent refusal does not re-login forever.
                self._refused = True
                await self._cloud.refresh()
            raise MqttError(f"MQTT connection refused ({code}).")
        self._writer.write(build_subscribe(1, topic))
        await self._writer.drain()
        # The broker may send matching PUBLISHes before the SUBACK, so
        # frames are read until the SUBACK itself arrives.
        while True:
            suback = await self._read_frame()
            if suback[0] >> 4 == 9:
                break
            self._deliver(suback)
        if suback[-1] == 0x80:
            raise MqttError("MQTT subscription refused.")
        self._subscribed = True
        self._subscribed_at = time.monotonic()
        self._refused = False
        _LOGGER.debug("Live channel subscribed to %s", topic)

    async def _ping_loop(self):
        # A fixed rhythm keeps the broker from timing a busy session out;
        # the read side never cancels half a frame this way either.
        while True:
            await asyncio.sleep(PING_INTERVAL)
            if self._writer is not None:
                self._writer.write(build_pingreq())
                await self._writer.drain()

    async def _pump(self):
        while True:
            # A quiet line beyond a keepalive window means the route is
            # gone (router restart, NAT rebinding): drop and reconnect.
            async with asyncio.timeout(KEEPALIVE + PING_INTERVAL):
                frame = await self._read_frame()
            self._deliver(frame)

    def _deliver(self, frame: bytes):
        payload = extract_publish(frame)
        if payload is not None:
            triples = decode_properties(payload)
            if triples:
                self._on_properties(triples)
