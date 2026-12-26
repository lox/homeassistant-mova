"""The TrueGuard camera as a still-image camera entity."""

import asyncio

from homeassistant.components.camera import Camera
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import MovaEntity, xp2p_assets
from .cloud import CloudError, Rejected
from .video import START_TIMEOUT, Stream, VideoError

DOCKED = (6, 13)


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([MowerCamera(entry)])


class MowerCamera(MovaEntity, Camera):
    _attr_name = "Camera"

    def __init__(self, entry):
        MovaEntity.__init__(self, entry, "camera")
        Camera.__init__(self)
        self._last_image = None
        self._lock = asyncio.Lock()

    async def async_camera_image(self, width=None, height=None):
        if self.coordinator.data.get("activity") in DOCKED:
            # The mower blocks its stream in the dock; keep the last still.
            return self._last_image
        client = self.coordinator.client
        did = self.coordinator.did
        async with self._lock:
            try:
                current = (await client.read(did)).get("activity")
            except (Rejected, CloudError):
                return self._last_image
            if current in DOCKED:
                return self._last_image
            try:
                await xp2p_assets.ensure(async_get_clientsession(self.hass))
                credentials = await client.video_credentials(did)
                await client.camera(did, True)
            except (Rejected, CloudError) as exc:
                raise HomeAssistantError(
                    "MOVA did not answer the camera request"
                ) from exc
            if not credentials.get("p2p_info"):
                # The mower only publishes stream info while it can stream.
                return self._last_image
            stream = None
            try:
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
                image = await asyncio.wait_for(
                    asyncio.to_thread(stream.still), timeout=40
                )
            except (VideoError, TimeoutError) as exc:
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
            self._last_image = image
            return image
