"""The lazy loopback FLV relay owning the mower's single camera stream.

Home Assistant's stream stack ingests the local HTTP-FLV URL that
``stream_source`` returns and serves it as HLS or WebRTC. The relay starts
the camera and the XP2P worker when the first consumer connects, tees the
FLV to every subscriber, and switches the camera off again after the last
consumer has been gone for the idle grace.
"""

import asyncio
import logging
import secrets

from aiohttp import ClientError, ClientSession, ClientTimeout, web

FLV_HEADER_START = b"FLV"
IDLE_GRACE = 15.0
QUEUE_DEPTH = 32

_LOGGER = logging.getLogger(__name__)


class RelayError(RuntimeError):
    """The relay could not serve the mower camera."""


class Relay:
    """Fan out one mower camera upstream to loopback HTTP-FLV subscribers."""

    def __init__(
        self,
        session: ClientSession,
        start_upstream,
        stop_upstream,
        idle_grace: float = IDLE_GRACE,
        create_task=None,
    ):
        self._session = session
        self._start_upstream = start_upstream
        self._stop_upstream = stop_upstream
        self._idle_grace = idle_grace
        self._create_task = create_task or asyncio.create_task
        self._runner = None
        self._url = None
        self._subscribers = set()
        self._upstream = None
        self._upstream_started = False
        self._header = None
        self._pending = b""
        self._idle_task = None

    async def url(self) -> str:
        """Bind the loopback listener once and return its FLV URL."""
        if self._url is not None:
            return self._url
        token = secrets.token_hex(16)
        application = web.Application()
        application.router.add_get(f"/{token}.flv", self._handle)
        self._runner = web.AppRunner(application, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        addresses = self._runner.addresses
        if not addresses:
            await self._runner.cleanup()
            self._runner = None
            raise RelayError("The camera relay could not bind a socket.")
        self._url = f"http://127.0.0.1:{addresses[0][1]}/{token}.flv"
        return self._url

    async def close(self):
        """Stop the upstream and the listener; drop every subscriber."""
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None
        await self._stop_upstream_if_running()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        self._url = None

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=QUEUE_DEPTH)
        self._subscribers.add(queue)
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None
        if self._upstream is None:
            self._upstream = self._create_task(self._run_upstream())
        try:
            if self._header is not None:
                await response.write(self._header)
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                await response.write(chunk)
        except (OSError, ClientError):
            pass  # A view closing ends its response; that is not an error.
        finally:
            self._subscribers.discard(queue)
            if not self._subscribers and self._idle_task is None:
                self._idle_task = self._create_task(self._idle())
        return response

    async def _idle(self):
        try:
            await asyncio.sleep(self._idle_grace)
        except asyncio.CancelledError:
            return
        if not self._subscribers:
            await self._stop_upstream_if_running()

    async def _run_upstream(self):
        upstream_url = None
        started = False
        try:
            upstream_url = await self._start_upstream()
            started = True
            timeout = ClientTimeout(total=None, sock_read=90)
            async with self._session.get(upstream_url, timeout=timeout) as reply:
                while True:
                    chunk = await reply.content.read(1 << 14)
                    if not chunk:
                        break
                    self._feed(chunk)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - subscribers end cleanly
            # Subscribers see the connection end; log why it never started.
            _LOGGER.warning("Camera relay upstream ended: %s", exc)
        finally:
            # The task that started the camera also stops it, whether it
            # ended, failed, or was cancelled by idleness and shutdown.
            if started:
                await self._stop_upstream()
            self._header = None
            self._pending = b""
            self._upstream = None
            for queue in self._subscribers:
                self._offer(queue, None)

    def _feed(self, chunk: bytes):
        if self._header is None:
            self._pending += chunk
            if not self._pending.startswith(FLV_HEADER_START):
                if len(self._pending) >= 9:
                    # Not an FLV stream at all; keep only a retry prefix.
                    self._pending = self._pending[-4:]
                return
            if len(self._pending) < 13:
                return
            length = int.from_bytes(self._pending[5:9], "big")
            if length < 9 or length > 1 << 20:
                self._pending = b""
                return
            total = length + 4
            if len(self._pending) < total:
                return
            self._header = self._pending[:total]
            chunk = self._pending[total:]
            self._pending = b""
            # Subscribers that joined before the header parsed get it now,
            # before any of the tags that follow it.
            for queue in list(self._subscribers):
                self._offer(queue, self._header)
            if not chunk:
                return
        for queue in list(self._subscribers):
            self._offer(queue, chunk)

    @staticmethod
    def _offer(queue, chunk):
        try:
            queue.put_nowait(chunk)
        except asyncio.QueueFull:
            # A subscriber that cannot keep up ends its response early.
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

    async def _stop_upstream_if_running(self):
        task, self._upstream = self._upstream, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
