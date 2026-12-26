"""The lazy loopback FLV relay owning the mower's single camera stream.

Home Assistant's stream stack ingests the local HTTP-FLV URL that
``stream_source`` returns and serves it as HLS or WebRTC. The relay starts
the camera and the XP2P worker when the first consumer connects, tees whole
FLV tags to every subscriber with the header and codec setup first, and
switches the camera off again after the last consumer has been gone for
the idle grace.
"""

import asyncio
import logging
import secrets

from aiohttp import ClientError, ClientSession, ClientTimeout, web

IDLE_GRACE = 15.0
# After a cold start finishes with no viewers, bridge the stream stack's
# growing retry gaps so the camera is not cycled on and off.
RETRY_GRACE = 90.0
# A subscriber that falls this far behind is dropped, not buffered forever.
SUBSCRIBER_BYTES = 4 << 20

_LOGGER = logging.getLogger(__name__)

_TAG_HEADER = 11
_PREVIOUS_SIZE = 4


class RelayError(RuntimeError):
    """The relay could not serve the mower camera."""


class _Subscriber:
    """One consumer's bounded chunk mailbox."""

    def __init__(self):
        self.chunks = []
        self.bytes = 0
        self.dropped = False
        self.event = asyncio.Event()

    def offer(self, chunk: bytes | None):
        if self.dropped:
            return  # already behind: no more backlog behind the marker
        self.chunks.append(chunk)
        self.bytes += len(chunk or b"")
        # The limit is the backlog, not everything ever sent, so a live
        # viewer that keeps up never falls over it.
        if chunk is not None and self.bytes > SUBSCRIBER_BYTES:
            self.chunks.append(None)  # too far behind: end the response
            self.dropped = True
        self.event.set()

    async def take(self) -> bytes | None:
        while not self.chunks:
            await self.event.wait()
        chunk = self.chunks.pop(0)
        self.bytes -= len(chunk or b"")
        if not self.chunks:
            # Keep the drained event from spinning a later wait.
            self.event.clear()
        return chunk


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
        self._upstream_live = False
        self._upstream_error = None
        self._header = None
        self._sequence = {}  # codec setup tags by kind, for late joiners
        self._pending = b""
        self._idle_task = None
        self._bind_lock = asyncio.Lock()

    async def url(self) -> str:
        """Bind the loopback listener once and return its FLV URL."""
        async with self._bind_lock:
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
        subscriber = _Subscriber()
        self._subscribers.add(subscriber)
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None
        if self._upstream is None or self._upstream.done():
            self._upstream = self._create_task(self._run_upstream())
        try:
            if self._header is not None:
                await response.write(self._bootstrap())
            while True:
                chunk = await subscriber.take()
                if chunk is None:
                    break
                # A consumer that stops reading must not hold the stream.
                await asyncio.wait_for(response.write(chunk), timeout=30)
        except (OSError, ClientError, TimeoutError):
            pass  # A view closing ends its response; that is not an error.
        finally:
            self._subscribers.discard(subscriber)
            if not self._subscribers and self._idle_task is None:
                self._idle_task = self._create_task(self._idle())
        return response

    async def _idle(self, grace: float | None = None):
        try:
            await asyncio.sleep(self._idle_grace if grace is None else grace)
        except asyncio.CancelledError:
            return
        if self._subscribers:
            return
        if self._upstream is not None and not self._upstream_live:
            # A cold start with no viewers keeps connecting; a reconnect
            # reuses it instead of paying for another one.
            return
        await self._stop_upstream_if_running()

    @property
    def last_error(self) -> str | None:
        """The last reason an upstream ended, for the entity to surface."""
        return self._upstream_error

    async def _run_upstream(self):
        upstream_url = None
        started = False
        try:
            upstream_url = await self._start_upstream()
            started = True
            self._upstream_live = True
            self._upstream_error = None
            if self._idle_task is not None and self._idle_task.done():
                self._idle_task = None
            if not self._subscribers and self._idle_task is None:
                # Every viewer left during the cold start; arm the idle
                # retirement now that the camera is finally running, with
                # a longer bridge than the stream stack's first retry gap.
                self._idle_task = self._create_task(self._idle(RETRY_GRACE))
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
            # Subscribers see the connection end; keep the cause for the
            # entity's error reporting as well as the log.
            self._upstream_error = str(exc)
            _LOGGER.warning("Camera relay upstream ended: %s", exc)
        finally:
            # The task that started the camera also stops it, whether it
            # ended, failed, or was cancelled by idleness and shutdown.
            if started:
                await self._stop_upstream()
            self._header = None
            self._sequence = {}
            self._pending = b""
            self._upstream_live = False
            self._upstream = None
            for subscriber in self._subscribers:
                subscriber.offer(None)

    def _feed(self, chunk: bytes):
        self._pending += chunk
        if self._header is None:
            if len(self._pending) < 13:
                return
            if not self._pending.startswith(b"FLV"):
                self._pending = b""
                return
            length = int.from_bytes(self._pending[5:9], "big")
            if length < 9 or length > 1 << 20:
                self._pending = b""
                return
            total = length + 4
            if len(self._pending) < total:
                return
            self._header = self._pending[:total]
            self._pending = self._pending[total:]
            # Subscribers that joined before the header parsed get it now,
            # before any of the tags that follow it.
            for subscriber in self._subscribers:
                subscriber.offer(self._header)
        # Whole FLV tags only, so a subscriber can join at any boundary.
        while True:
            if len(self._pending) < _TAG_HEADER:
                return
            size = int.from_bytes(self._pending[1:4], "big")
            if size > 1 << 24:
                self._pending = b""
                return
            end = _TAG_HEADER + size + _PREVIOUS_SIZE
            if len(self._pending) < end:
                return
            tag, self._pending = self._pending[:end], self._pending[end:]
            kind = self._sequence_kind(tag)
            if kind is not None:
                self._sequence[kind] = tag
            for subscriber in self._subscribers:
                subscriber.offer(tag)

    @staticmethod
    def _sequence_kind(tag: bytes) -> int | None:
        """Return the kind for codec-setup tags late joiners must receive."""
        tag_type = tag[0]
        body = tag[_TAG_HEADER:]
        if len(body) < 2:
            return None
        if tag_type == 8 and body[0] & 0xF0 == 0xA0 and body[1] == 0:
            return 8  # AAC sequence header
        if tag_type == 9 and body[0] & 0x0F == 7 and body[1] == 0:
            return 9  # AVC sequence header with SPS/PPS
        return None

    def _bootstrap(self) -> bytes:
        header = self._header or b""
        parts = [header]
        parts.extend(self._sequence[kind] for kind in sorted(self._sequence))
        return b"".join(parts)

    async def _stop_upstream_if_running(self):
        # The task's own finally clears _upstream after it has stopped the
        # camera, so a viewer racing the teardown reuses or retries rather
        # than starting a second worker beside the dying one. The shield
        # keeps an idle-task cancellation from cutting the camera-off short.
        task = self._upstream
        if task is not None:
            task.cancel()
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.done():
                    raise
