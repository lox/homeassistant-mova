"""The TrueGuard camera as a live and still-image camera entity."""

import asyncio
import logging
import time
from datetime import UTC, datetime

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import MovaEntity, xp2p_assets
from . import relay as relay_module
from .cloud import CloudError, Rejected
from .relay import Relay, RelayError
from .video import START_TIMEOUT, Stream, VideoError, frame_from

_LOGGER = logging.getLogger(__name__)

DOCKED = (6, 13)

# Home Assistant serves camera images on a timeout far shorter than one
# capture takes, so a view only starts a capture and is served from the
# cache; the next view sees the newer frame.
REFRESH_SECONDS = 120

# Everything a capture can raise that users should see as one clear error.
CAPTURE_ERRORS = (Rejected, CloudError, VideoError, TimeoutError, OSError)


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([MowerCamera(entry)])


class MowerCamera(MovaEntity, Camera):
    _attr_name = "Camera"
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, entry):
        MovaEntity.__init__(self, entry, "camera")
        Camera.__init__(self)
        self._last_image = None
        self._last_capture = 0.0
        self._capturing = False
        self._captured_at = None
        self._last_error = None
        self._relay = None
        self._stream = None

    @property
    def extra_state_attributes(self):
        return {
            "last_capture": (
                self._captured_at.isoformat() if self._captured_at else None
            ),
            "last_error": self._last_error,
        }

    async def async_will_remove_from_hass(self):
        if self._relay is not None:
            await self._relay.close()

    async def stream_source(self):
        """Return the dormant relay url Home Assistant streams from.

        Binding the relay touches neither the cloud nor the mower; the
        camera and the XP2P worker start when a consumer first connects.
        """
        if self.coordinator.data.get("activity") in DOCKED:
            return None
        return await self._ensure_relay().url()

    async def async_camera_image(self, width=None, height=None):
        # A view starts a capture when the mower can stream and the cached
        # frame went stale, and is served from the cache.
        self._kick_capture()
        return self._last_image

    def _kick_capture(self):
        """Schedule a capture when the mower can stream and the cache is stale."""
        if self.coordinator.data.get("activity") in DOCKED:
            return
        if self._capturing or time.monotonic() - self._last_capture < (REFRESH_SECONDS):
            return
        self._capturing = True
        self.platform.config_entry.async_create_background_task(
            self.hass, self._capture(), "mova camera refresh"
        )

    async def _capture(self):
        if time.monotonic() - self._last_capture < REFRESH_SECONDS:
            return
        try:
            image = await self._grab()
        except HomeAssistantError as exc:
            self._last_error = str(exc)
            _LOGGER.warning("Camera capture failed: %s", exc)
            self.async_write_ha_state()
        else:
            if image is not None:
                self._last_image = image
                self._last_error = None
                self._captured_at = datetime.now(tz=UTC)
                self.async_write_ha_state()
            else:
                # A view happened but the mower sent no stream: say so,
                # instead of leaving an old frame looking current.
                self._last_error = "The mower is not publishing its camera"
                self.async_write_ha_state()
        finally:
            # The throttle counts from the end, so captures rest.
            self._last_capture = time.monotonic()
            self._capturing = False

    async def _grab(self):
        """Capture one frame through the relay, which owns the camera."""
        try:
            url = await self._ensure_relay().url()
        except RelayError as exc:
            raise HomeAssistantError("The mower camera relay did not start") from exc
        try:
            # The first frame of a cold stream waits for the worker, so
            # ffmpeg must outlive the worker's own startup budget.
            return await asyncio.wait_for(
                asyncio.to_thread(frame_from, url, START_TIMEOUT + 50),
                timeout=START_TIMEOUT + 55,
            )
        except CAPTURE_ERRORS as exc:
            cause = self._relay.last_error if self._relay else None
            raise HomeAssistantError(
                f"The mower camera did not deliver a frame: {cause}"
                if cause
                else "The mower camera did not deliver a frame"
            ) from exc

    def _ensure_relay(self) -> Relay:
        if self._relay is None:
            self._relay = Relay(
                async_get_clientsession(self.hass),
                self._start_upstream,
                self._stop_upstream,
                idle_grace=relay_module.IDLE_GRACE,
                create_task=lambda coro: (
                    self.platform.config_entry.async_create_background_task(
                        self.hass, coro, "mova camera relay"
                    )
                ),
            )
        return self._relay

    async def _start_upstream(self) -> str:
        """Switch the camera on and start the worker; return its FLV url."""
        client = self.coordinator.client
        did = self.coordinator.did
        try:
            current = (await client.read(did)).get("activity")
        except (Rejected, CloudError):
            current = None
        if current in DOCKED:
            raise HomeAssistantError("The mower is in its dock")
        try:
            await xp2p_assets.ensure(async_get_clientsession(self.hass))
            credentials = await client.video_credentials(did)
        except (*CAPTURE_ERRORS, xp2p_assets.VideoAssetsError) as exc:
            raise HomeAssistantError("MOVA did not answer the camera request") from exc
        if not credentials.get("p2p_info"):
            # The mower only publishes stream info while it can stream.
            raise HomeAssistantError("The mower is not publishing its camera")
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
        except BaseException:
            if stream is not None:
                try:
                    await asyncio.to_thread(stream.stop)
                except (OSError, VideoError):
                    pass
            await self._camera_off()
            raise
        self._stream = stream
        return stream.url

    async def _stop_upstream(self):
        """Stop the worker and switch the camera off."""
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                await asyncio.to_thread(stream.stop)
            except (OSError, VideoError):
                pass  # The camera still has to be switched off.
        await self._camera_off()

    async def _camera_off(self):
        client = self.coordinator.client
        try:
            await client.camera(self.coordinator.did, False)
        except (Rejected, CloudError):
            pass  # Switching the camera off is best effort.
