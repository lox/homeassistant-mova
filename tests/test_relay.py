"""Unit tests for the lazy loopback FLV relay."""

import asyncio

import pytest
from aiohttp import ClientSession, web

from custom_components.mova.relay import Relay

FLV = b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00" + b"tag-one" + b"tag-two"


@pytest.mark.asyncio
async def test_relay_starts_lazily_and_fans_out():
    started = []
    stopped = []

    async def start():
        started.append("start")
        return upstream_url

    async def stop():
        stopped.append("stop")

    app = web.Application()
    app.router.add_get("/up", lambda request: web.Response(body=FLV))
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
        assert first == FLV  # the header and every tag arrived

        # A second consumer after the stream ended starts it again.
        second = await read_body()
        assert started == ["start", "start"]
        assert second == FLV

        await asyncio.sleep(0.15)
        assert stopped == ["stop", "stop"]

        await relay.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_relay_closes_subscribers_when_start_fails():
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


@pytest.mark.asyncio
async def test_relay_close_stops_the_upstream():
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
        return web.Response(body=FLV)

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
