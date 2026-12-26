"""The TrueGuard camera as a still-image camera entity."""

import asyncio
import logging
import time

from aiohttp import ClientError
from homeassistant.components.camera import Camera
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import MovaEntity, xp2p_assets
from .cloud import CloudError, Rejected
from .video import START_TIMEOUT, Stream, VideoError

_LOGGER = logging.getLogger(__name__)

DOCKED = (6, 13)

# Home Assistant serves camera images on a timeout far shorter than one
# capture takes, so captures run in the background while the mower is away
# from its dock and every view is served from the cache.
REFRESH_SECONDS = 120

# Everything a capture can raise that users should see as one clear error.
CAPTURE_ERRORS = (Rejected, CloudError, ClientError, VideoError, TimeoutError)


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([MowerCamera(entry)])


class MowerCamera(MovaEntity, Camera):
    _attr_name = "Camera"

    def __init__(self, entry):
        MovaEntity.__init__(self, entry, "camera")
        Camera.__init__(self)
        self._last_image = None
        self._last_capture = 0.0
        self._lock = asyncio.Lock()

    @property
    def extra_state_attributes(self):
        return {"refresh": f"{REFRESH_SECONDS}s while the mower is out"}

    async def async_camera_image(self, width=None, height=None):
        # A view may want a fresher frame than the schedule has delivered.
        self._kick_capture()
        return self._last_image

    def _handle_coordinator_update(self):
        self._kick_capture()
        super()._handle_coordinator_update()

    def _kick_capture(self):
        """Schedule a capture when the mower can stream and the cache is stale."""
        if self.coordinator.data.get("activity") in DOCKED:
            return
        if self._lock.locked() or time.monotonic() - self._last_capture < (
            REFRESH_SECONDS
        ):
            return
        self.platform.config_entry.async_create_background_task(
            self.hass, self._capture(), "mova camera refresh"
        )

    async def _capture(self):
        async with self._lock:
            if time.monotonic() - self._last_capture < REFRESH_SECONDS:
                return
            self._last_capture = time.monotonic()
            try:
                image = await self._grab()
            except HomeAssistantError as exc:
                _LOGGER.warning("Camera capture failed: %s", exc)
                return
            if image is not None:
                self._last_image = image
                self.async_write_ha_state()

    async def _grab(self):
        client = self.coordinator.client
        did = self.coordinator.did
        try:
            current = (await client.read(did)).get("activity")
        except (Rejected, CloudError):
            return None
        if current in DOCKED:
            return None
        try:
            await xp2p_assets.ensure(async_get_clientsession(self.hass))
            credentials = await client.video_credentials(did)
        except (*CAPTURE_ERRORS, xp2p_assets.VideoAssetsError) as exc:
            raise HomeAssistantError("MOVA did not answer the camera request") from exc
        if not credentials.get("p2p_info"):
            # The mower only publishes stream info while it can stream.
            return None
        stream = None
        try:
            await client.camera(did, True)
            command, env = xp2p_assets.command()
            stream = Stream(
                command,
                env,
                credentials,
                xp2p_assets.ROOT / xp2p_assets.TENCENT_LIB,
            )
            # Timeouts drop the await while stop() kills the worker,
            # which releases the blocked pipe reads inside the thread.
            await asyncio.wait_for(
                asyncio.to_thread(stream.start), timeout=START_TIMEOUT + 15
            )
            return await asyncio.wait_for(asyncio.to_thread(stream.still), timeout=40)
        except (*CAPTURE_ERRORS, xp2p_assets.VideoAssetsError) as exc:
            raise HomeAssistantError(
                "The mower camera did not deliver a frame"
            ) from exc
        finally:
            if stream is not None:
                await asyncio.to_thread(stream.stop)
            try:
                await client.camera(did, False)
            except (Rejected, CloudError):
                pass  # Switching the camera off is best effort.
