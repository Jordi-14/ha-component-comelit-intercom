"""Button entities for door opening."""

from __future__ import annotations

import logging
import time

from homeassistant.components.button import ButtonEntity
from homeassistant.components.websocket_api import current_connection
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import ComelitLocalConfigEntry, ComelitLocalCoordinator
from .entity import ComelitEntity
from .exceptions import VideoCallError
from .identity import door_unique_id
from .models import Door

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitLocalConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up door open and video button entities."""
    coordinator = entry.runtime_data
    config = coordinator.device_config
    if not config:
        return

    entities: list[ButtonEntity] = [ComelitDoorButton(coordinator, door, entry.entry_id) for door in config.doors]

    if config is not None:
        entities.append(ComelitStartVideoButton(coordinator, entry.entry_id))
        entities.append(ComelitStopVideoButton(coordinator, entry.entry_id))
        entities.append(ComelitAnswerDoorbellButton(coordinator, entry.entry_id))
        if entry.options.get("multi_entrance", False):
            entities.append(ComelitSwitchCameraButton(coordinator, entry.entry_id))

    async_add_entities(entities)


class ComelitDoorButton(ComelitEntity, ButtonEntity):
    """Button entity to open a Comelit door."""

    _attr_translation_key = "door"

    def __init__(
        self,
        coordinator: ComelitLocalCoordinator,
        door: Door,
        entry_id: str,
    ) -> None:
        """Initialize the door button entity."""
        super().__init__(coordinator, entry_id)
        self._door = door
        self._attr_unique_id = door_unique_id(coordinator.config_entry.unique_id or coordinator.host, door)
        self._attr_name = door.name

    async def async_press(self) -> None:
        """Open the door when pressed."""
        _LOGGER.info("Opening door: %s", self._door.name)
        try:
            await self.coordinator.async_open_door(self._door)
        except Exception:
            _LOGGER.exception("Failed to open door %s", self._door.name)
            raise

        # Releasing the door is not a hangup. Some panels stop media when the
        # relay activates; keep recovery enabled while the caller is watching.


class ComelitStartVideoButton(ComelitEntity, ButtonEntity):
    """Button entity to start intercom video feed."""

    _attr_translation_key = "video_start"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True

    def __init__(
        self,
        coordinator: ComelitLocalCoordinator,
        entry_id: str,
    ) -> None:
        """Initialize the start video button entity."""
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_video_start"

    async def async_press(self) -> None:
        """Start intercom video when pressed."""
        if not self.coordinator.device_config:
            return
        t0 = time.monotonic()
        user_stop_generation = self.coordinator._user_stop_generation
        _LOGGER.debug("Starting intercom video (user action)")
        try:
            if self.coordinator.inbound_ring_pending:
                # View an actual ring passively; never replace it with a manual call.
                await self.coordinator.async_ensure_video(enable_audio=False)
            else:
                try:
                    await self.coordinator.async_start_video(by_user=True)
                except Exception:
                    if (
                        not self.coordinator.inbound_ring_pending
                        or self.coordinator._user_stop_generation != user_stop_generation
                    ):
                        raise
                    await self.coordinator.async_ensure_video(enable_audio=False)
            _LOGGER.debug("Video ready in %.1fs", time.monotonic() - t0)
        except VideoCallError:
            raise
        except Exception as err:
            _LOGGER.exception("Failed to start intercom video after %.1fs", time.monotonic() - t0)
            raise VideoCallError("No se pudo iniciar el vídeo del portero") from err


class ComelitStopVideoButton(ComelitEntity, ButtonEntity):
    """Button entity to stop intercom video feed."""

    _attr_translation_key = "video_stop"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True

    def __init__(
        self,
        coordinator: ComelitLocalCoordinator,
        entry_id: str,
    ) -> None:
        """Initialize the stop video button entity."""
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_video_stop"

    async def async_press(self) -> None:
        """Stop intercom video when pressed."""
        _LOGGER.info("Stopping intercom video")
        self.coordinator.conversation.require_owner(current_connection.get())
        try:
            self.coordinator.request_video_stop()
            await self.coordinator.async_stop_video()
        except Exception:
            _LOGGER.exception("Failed to stop intercom video")


class ComelitAnswerDoorbellButton(ComelitEntity, ButtonEntity):
    """Button entity to answer an active inbound doorbell call with two-way audio."""

    _attr_translation_key = "answer_doorbell"

    def __init__(
        self,
        coordinator: ComelitLocalCoordinator,
        entry_id: str,
    ) -> None:
        """Initialize the answer doorbell button entity."""
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_answer_doorbell"

    async def async_press(self) -> None:
        """Start two-way audio for the active inbound call."""
        _LOGGER.info("Answering doorbell — starting audio")
        self.coordinator.conversation.require_owner(current_connection.get())
        try:
            if not await self.coordinator.async_answer_inbound():
                raise VideoCallError("The intercom did not accept the audio connection")
        except VideoCallError:
            raise
        except Exception as err:
            _LOGGER.exception("Failed to answer doorbell")
            raise VideoCallError("No se pudo activar el audio de la llamada del portero") from err


class ComelitSwitchCameraButton(ComelitEntity, ButtonEntity):
    """Button entity to advance the entrance panel's camera/door selector.

    The panel alternates between its two physical cameras (and routes the
    door strike to the corresponding door) on every new call, so "switching"
    is a full video-session restart. The `select.comelit_*_camera_selector`
    entity shows which camera is active and offers the same toggle through
    a proper stateful control.
    """

    _attr_translation_key = "switch_camera"

    def __init__(
        self,
        coordinator: ComelitLocalCoordinator,
        entry_id: str,
    ) -> None:
        """Initialize the switch camera button entity."""
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_switch_camera"

    async def async_press(self) -> None:
        """Toggle the camera/door selector when pressed."""
        _LOGGER.info("Switching entrance camera/door (selector toggle)")
        try:
            slot = await self.coordinator.async_toggle_camera_selection()
            if slot is None:
                _LOGGER.info("Selector toggled — camera identification pending first video frame")
            else:
                _LOGGER.info("Selector toggled — active camera is now %s", slot)
        except RuntimeError as err:
            if "already in progress" in str(err):
                _LOGGER.info("Camera switch ignored: %s", err)
                return
            _LOGGER.exception("Failed to switch entrance camera/door")
        except Exception:
            _LOGGER.exception("Failed to switch entrance camera/door")
