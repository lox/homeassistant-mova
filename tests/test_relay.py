"""Unit tests for the lazy loopback FLV relay."""

import pytest

pytestmark = pytest.mark.asyncio


def flv_tag(tag_type: int, body: bytes, timestamp: int = 0) -> bytes:
    """Frame one FLV tag: 11-byte header, body, previous-tag size."""
    size = len(body).to_bytes(3, "big")
    stamp = timestamp.to_bytes(4, "big")
    return (
        bytes([tag_type])
        + size
        + stamp
        + b"\x00\x00\x00"
        + body
        + (len(body) + 11).to_bytes(4, "big")
    )


HEADER = b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00"
# A video sequence header (AVC packet type 0) and two ordinary tags.
SEQUENCE = flv_tag(9, b"\x17\x00\x01\x02sps-pps")
KEYFRAME = flv_tag(9, b"\x17\x01\x00keyframe")
AUDIO = flv_tag(8, b"\xaf\x00audio")
STREAM = HEADER + SEQUENCE + KEYFRAME + AUDIO


async def test_relay_starts_lazily_and_fans_out():
    import asyncio

    from aiohttp import ClientSession, web

    from custom_components.mova.relay import Relay

    started = []
    stopped = []

    async def start():
        started.append("start")
        return upstream_url

    async def stop():
        stopped.append("stop")

    app = web.Application()

    async def serve(request):
        return web.Response(body=STREAM)

    app.router.add_get("/up", serve)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    upstream_url = f"http://127.0.0.1:{runner.addresses[0][1]}/up"

    async with ClientSession() as session:
        relay = Relay(session, start, stop, idle_grace=0.1)
        url = await relay.url()
        assert url.startswith("http://127.0.0.1:")
        assert started == []  # dormant until a consumer connects

        async def read_body():
            async with session.get(url) as reply:
                return await reply.read()

        first = await read_body()
        assert started == ["start"]
        assert first == STREAM  # header and every whole tag arrived

        # A second consumer after the stream ended starts it again.
        second = await read_body()
        assert started == ["start", "start"]
        assert second == STREAM

        await asyncio.sleep(0.15)
        assert stopped == ["stop", "stop"]

        await relay.close()
        await runner.cleanup()


async def test_late_subscriber_gets_codec_bootstrap():
    import asyncio

    from aiohttp import ClientSession, web

    from custom_components.mova.relay import Relay

    released = asyncio.Event()
    live = asyncio.Event()
    sent = 0

    async def start():
        return upstream_url

    async def stop():
        pass

    app = web.Application()

    async def serve(request):
        nonlocal sent
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(HEADER + SEQUENCE + KEYFRAME)
        sent = 3
        live.set()
        await released.wait()
        await response.write(AUDIO)
        return response

    app.router.add_get("/up", serve)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    upstream_url = f"http://127.0.0.1:{runner.addresses[0][1]}/up"

    async with ClientSession() as session:
        relay = Relay(session, start, stop, idle_grace=60)
        url = await relay.url()

        early_reply = await session.get(url)
        early_first = await early_reply.content.read(
            len(HEADER) + len(SEQUENCE) + len(KEYFRAME)
        )
        await live.wait()
        # A late joiner receives the header and the codec setup first.
        late_reply = await session.get(url)
        late_bootstrap = await late_reply.content.read(len(HEADER) + len(SEQUENCE))
        assert late_bootstrap == HEADER + SEQUENCE
        released.set()
        early_audio = await early_reply.content.read(len(AUDIO))
        assert early_first + early_audio == STREAM
        await early_reply.release()
        await late_reply.release()
        await relay.close()
        await runner.cleanup()


async def test_idle_after_a_cold_start_switches_off():
    import asyncio

    from aiohttp import ClientSession, web

    from custom_components.mova.relay import Relay

    release = asyncio.Event()
    stopped = []

    async def start():
        await release.wait()
        return upstream_url

    async def stop():
        stopped.append("stop")

    app = web.Application()

    async def serve(request):
        return web.Response(body=STREAM)

    app.router.add_get("/up", serve)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    upstream_url = f"http://127.0.0.1:{runner.addresses[0][1]}/up"

    async with ClientSession() as session:
        relay = Relay(session, start, stop, idle_grace=0.1)
        url = await relay.url()
        reply = await session.get(url)
        await asyncio.sleep(0.05)  # the cold start is under way
        await reply.release()  # the only viewer leaves during it
        assert stopped == []  # the early idle keeps the start alive
        release.set()  # the start completes with nobody watching
        for _ in range(100):
            if stopped:
                break
            await asyncio.sleep(0.05)
        assert stopped == ["stop"]  # idle retires it once it is live
        await relay.close()
        await runner.cleanup()


async def test_relay_closes_subscribers_when_start_fails():
    from aiohttp import ClientSession

    from custom_components.mova.relay import Relay

    async def start():
        raise RuntimeError("no camera")

    async def stop():
        pass

    async with ClientSession() as session:
        relay = Relay(session, start, stop, idle_grace=0.05)
        url = await relay.url()
        async with session.get(url) as reply:
            body = await reply.read()
        assert body == b""
        await relay.close()


async def test_relay_close_stops_the_upstream():
    import asyncio

    from aiohttp import ClientSession, web

    from custom_components.mova.relay import Relay

    started = []
    stopped = []

    async def start():
        started.append("start")
        return upstream_url

    async def stop():
        stopped.append("stop")

    app = web.Application()

    async def slow(request):
        await asyncio.sleep(60)
        return web.Response(body=STREAM)

    app.router.add_get("/up", slow)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    upstream_url = f"http://127.0.0.1:{runner.addresses[0][1]}/up"

    async with ClientSession() as session:
        relay = Relay(session, start, stop, idle_grace=60)
        url = await relay.url()
        reader = asyncio.create_task((await session.get(url)).content.read(1024))
        for _ in range(100):
            if started:
                break
            await asyncio.sleep(0.01)
        assert started == ["start"]
        await relay.close()
        body = await reader
        assert body == b""  # the subscriber's response ends cleanly
        assert stopped == ["stop"]
        await runner.cleanup()
