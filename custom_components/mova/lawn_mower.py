"""Mower activity with start, pause and dock control."""

import asyncio

from homeassistant.components.lawn_mower import (
    LawnMowerActivity,
    LawnMowerEntity,
    LawnMowerEntityFeature,
)
from homeassistant.exceptions import HomeAssistantError

from . import MovaEntity
from .cloud import RESUME_TASK, CloudError, Rejected

ACTIVITIES = {
    1: LawnMowerActivity.MOWING,
    2: LawnMowerActivity.IDLE,
    3: LawnMowerActivity.PAUSED,
    4: LawnMowerActivity.ERROR,
    5: LawnMowerActivity.RETURNING,
    6: LawnMowerActivity.DOCKED,
    13: LawnMowerActivity.DOCKED,
    # 19 is the app-driven transit drive: leaving for a task or heading home.
    19: LawnMowerActivity.IDLE,
}

# A task is running in these states, so docking ends it first, like the app.
TASK_STATES = {1, 3, 5, 19}


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([Mower(entry, "mower")])


class Mower(MovaEntity, LawnMowerEntity):
    _attr_name = None
    _attr_supported_features = (
        LawnMowerEntityFeature.START_MOWING
        | LawnMowerEntityFeature.PAUSE
        | LawnMowerEntityFeature.DOCK
    )

    @property
    def activity(self):
        return ACTIVITIES.get(self.coordinator.data["activity"])

    async def _control(self, coro):
        try:
            await coro
        except (Rejected, CloudError) as exc:
            raise HomeAssistantError("MOVA did not acknowledge the command") from exc
        await self.coordinator.async_request_refresh()

    async def _current_activity(self):
        # Coordinator data can be five minutes old; commands branch on now.
        try:
            return (await self.coordinator.client.read(self.coordinator.did)).get(
                "activity"
            )
        except (Rejected, CloudError) as exc:
            raise HomeAssistantError("MOVA did not answer before the command") from exc

    async def async_start_mowing(self):
        activity = await self._current_activity()
        if activity == 1:
            return
        if activity == 3:
            # Resume the paused task where it stopped.
            await self._control(
                self.coordinator.client.task(self.coordinator.did, RESUME_TASK)
            )
            return
        if activity == 19:
            # Transit covers leaving for a task and heading home; starting
            # could replace a task, so the caller retries once it settles.
            raise HomeAssistantError(
                "The mower is moving to or from a task; start it again shortly"
            )
        await self._control(
            self.coordinator.client.command(self.coordinator.did, "start")
        )

    async def async_pause(self):
        await self._control(
            self.coordinator.client.command(self.coordinator.did, "pause")
        )

    async def async_dock(self):
        if await self._current_activity() in TASK_STATES:
            await self._control(
                self.coordinator.client.command(self.coordinator.did, "stop")
            )
            # A dock sent while the task is still ending is acknowledged but
            # dropped; one live test lost it at zero delay and none at 1.5 s.
            await asyncio.sleep(1.5)
        await self._control(
            self.coordinator.client.command(self.coordinator.did, "dock")
        )
