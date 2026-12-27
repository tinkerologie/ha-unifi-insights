# Copyright 2026 UniFi Insights contributors
"""Tests for Protect doorbell event and binary sensor entities with end time (#640)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.unifi_insights.binary_sensor import (
    BINARY_SENSOR_TYPES,
    UnifiProtectDoorbellBinarySensor,
)
from custom_components.unifi_insights.event import (
    EVENT_TYPE_DOORBELL_RING,
    UnifiProtectDoorbellEventEntity,
)
from tests.fixtures.facade_data import (
    facade_data,
    with_camera,
    with_protect_collection,
    with_protect_fields,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def _protect_coordinator(
    camera_fields: dict[str, Any] | None = None,
) -> MagicMock:
    coordinator = MagicMock()
    coordinator.data = with_camera(
        facade_data(),
        "doorbell-1",
        {
            "id": "doorbell-1",
            "name": "Front Doorbell",
            "state": "CONNECTED",
            "type": "UVC G4 Doorbell Pro PoE",
            **(camera_fields or {}),
        },
    )
    return coordinator


class TestDoorbellEventWithEndTime:
    """Event entity behavior when Protect sends ring frames with end set (#640)."""

    def test_single_frame_with_start_and_end_fires_once(self) -> None:
        """A single ring frame with both start and end fires ring exactly once."""
        coord = _protect_coordinator()
        entity = UnifiProtectDoorbellEventEntity(coord, "doorbell-1")

        coord.data = with_protect_fields(
            coord.data,
            "cameras",
            "doorbell-1",
            lastRingStart="2026-12-27T15:36:23.877000+00:00",
            lastRingEnd="2026-12-27T15:36:33.877000+00:00",
        )
        with (
            patch.object(entity, "_trigger_event") as mock_trigger,
            patch.object(entity, "async_write_ha_state"),
        ):
            entity._handle_coordinator_update()

        mock_trigger.assert_called_once_with(
            EVENT_TYPE_DOORBELL_RING, {"camera_id": "doorbell-1"}
        )

    def test_repeated_or_updated_frame_for_same_press_does_not_refire(self) -> None:
        """A repeated or updated frame for the same press must not fire again."""
        coord = _protect_coordinator()
        entity = UnifiProtectDoorbellEventEntity(coord, "doorbell-1")

        coord.data = with_protect_fields(
            coord.data,
            "cameras",
            "doorbell-1",
            lastRingStart="2026-12-27T15:36:23.877000+00:00",
            lastRingEnd="2026-12-27T15:36:33.877000+00:00",
        )
        with (
            patch.object(entity, "_trigger_event") as mock_trigger,
            patch.object(entity, "async_write_ha_state"),
        ):
            entity._handle_coordinator_update()
            entity._handle_coordinator_update()
            coord.data = with_protect_fields(
                coord.data,
                "cameras",
                "doorbell-1",
                lastRingEnd="2026-12-27T15:36:34.000000+00:00",
            )
            entity._handle_coordinator_update()

        assert mock_trigger.call_count == 1

    def test_start_only_then_end_frame_fires_once(self) -> None:
        """A start-only frame followed by a closing end frame still fires once."""
        coord = _protect_coordinator()
        entity = UnifiProtectDoorbellEventEntity(coord, "doorbell-1")

        with (
            patch.object(entity, "_trigger_event") as mock_trigger,
            patch.object(entity, "async_write_ha_state"),
        ):
            coord.data = with_protect_fields(
                coord.data,
                "cameras",
                "doorbell-1",
                lastRingStart=1766849783877,
                lastRingEnd=None,
            )
            entity._handle_coordinator_update()
            coord.data = with_protect_fields(
                coord.data,
                "cameras",
                "doorbell-1",
                lastRingStart=1766849783877,
                lastRingEnd=1766849793877,
            )
            entity._handle_coordinator_update()

        assert mock_trigger.call_count == 1

    def test_two_separate_presses_fire_twice(self) -> None:
        """Two distinct presses (both with end set) fire twice."""
        coord = _protect_coordinator()
        entity = UnifiProtectDoorbellEventEntity(coord, "doorbell-1")

        with (
            patch.object(entity, "_trigger_event") as mock_trigger,
            patch.object(entity, "async_write_ha_state"),
        ):
            coord.data = with_protect_fields(
                coord.data,
                "cameras",
                "doorbell-1",
                lastRingStart="2026-12-27T15:36:23.877000+00:00",
                lastRingEnd="2026-12-27T15:36:33.877000+00:00",
            )
            entity._handle_coordinator_update()
            coord.data = with_protect_fields(
                coord.data,
                "cameras",
                "doorbell-1",
                lastRingStart="2026-12-27T15:37:00.000000+00:00",
                lastRingEnd="2026-12-27T15:37:10.000000+00:00",
            )
            entity._handle_coordinator_update()

        assert mock_trigger.call_count == 2

    def test_older_overlapping_press_frame_does_not_refire(self) -> None:
        """An already-consumed overlapping press must not re-trigger the event."""
        coord = _protect_coordinator()
        entity = UnifiProtectDoorbellEventEntity(coord, "doorbell-1")

        with (
            patch.object(entity, "_trigger_event") as mock_trigger,
            patch.object(entity, "async_write_ha_state"),
        ):
            coord.data = with_protect_fields(
                coord.data,
                "cameras",
                "doorbell-1",
                lastRingEventId="ring-a",
                lastRingStart="2026-12-27T15:36:20.000000+00:00",
                lastRingEnd=None,
            )
            entity._handle_coordinator_update()
            coord.data = with_protect_fields(
                coord.data,
                "cameras",
                "doorbell-1",
                lastRingEventId="ring-b",
                lastRingStart="2026-12-27T15:36:24.000000+00:00",
                lastRingEnd="2026-12-27T15:36:34.000000+00:00",
            )
            entity._handle_coordinator_update()
            # Late closing frame for press A carries its already-consumed key
            coord.data = with_protect_fields(
                coord.data,
                "cameras",
                "doorbell-1",
                lastRingEventId="ring-a",
                lastRingStart="2026-12-27T15:36:20.000000+00:00",
                lastRingEnd="2026-12-27T15:36:30.000000+00:00",
            )
            entity._handle_coordinator_update()

        assert mock_trigger.call_count == 2

    def test_backward_clock_correction_new_press_still_fires(self) -> None:
        """A genuine new press with an earlier timestamp after NTP step still fires."""
        coord = _protect_coordinator()
        entity = UnifiProtectDoorbellEventEntity(coord, "doorbell-1")

        with (
            patch.object(entity, "_trigger_event") as mock_trigger,
            patch.object(entity, "async_write_ha_state"),
        ):
            coord.data = with_protect_fields(
                coord.data,
                "cameras",
                "doorbell-1",
                lastRingEventId="ring-before-ntp",
                lastRingStart="2026-12-27T16:00:00.000000+00:00",
                lastRingEnd="2026-12-27T16:00:10.000000+00:00",
            )
            entity._handle_coordinator_update()
            # Console clock stepped back 1 hour; new press has earlier timestamp
            coord.data = with_protect_fields(
                coord.data,
                "cameras",
                "doorbell-1",
                lastRingEventId="ring-after-ntp",
                lastRingStart="2026-12-27T15:00:05.000000+00:00",
                lastRingEnd="2026-12-27T15:00:15.000000+00:00",
            )
            entity._handle_coordinator_update()

        assert mock_trigger.call_count == 2

    def test_reload_does_not_repeat_existing_press(self) -> None:
        """Initializing the entity with an already-stored press does not re-fire."""
        coord = _protect_coordinator(
            {
                "lastRingStart": "2026-12-27T15:36:23.877000+00:00",
                "lastRingEnd": "2026-12-27T15:36:33.877000+00:00",
            }
        )
        entity = UnifiProtectDoorbellEventEntity(coord, "doorbell-1")

        with (
            patch.object(entity, "_trigger_event") as mock_trigger,
            patch.object(entity, "async_write_ha_state"),
        ):
            entity._handle_coordinator_update()

        mock_trigger.assert_not_called()


class TestDoorbellRingBinarySensorWithEndTime:
    """Binary sensor turns on for bounded rings and auto-clears via timer (#640)."""

    async def test_bounded_ring_turns_on_and_auto_clears_when_end_passes(
        self, hass: HomeAssistant, freezer: Any
    ) -> None:
        """Sensor turns on for a future end time and turns off automatically."""
        description = next(
            d for d in BINARY_SENSOR_TYPES if d.key == "camera_doorbell_ring"
        )
        now = datetime(2026, 12, 27, 15, 36, 23, tzinfo=UTC)
        freezer.move_to(now)
        end = now + timedelta(seconds=10)
        coord = _protect_coordinator()
        sensor = UnifiProtectDoorbellBinarySensor(
            coordinator=coord,
            description=description,
            device_id="doorbell-1",
        )
        sensor.hass = hass
        sensor.entity_id = "binary_sensor.front_doorbell_ring"

        await sensor.async_added_to_hass()
        assert sensor.is_on is False

        coord.data = with_protect_fields(
            coord.data,
            "cameras",
            "doorbell-1",
            lastRingStart=now.isoformat(),
            lastRingEnd=end.isoformat(),
            lastRingActiveUntil=end.timestamp(),
        )
        with patch.object(sensor, "async_write_ha_state") as mock_write:
            sensor._handle_coordinator_update()
            # Repeated update with same active_until does not churn timer
            sensor._handle_coordinator_update()
            assert sensor.is_on is True
            assert mock_write.call_count == 2

            # Advance time past end without any further coordinator update
            freezer.move_to(end + timedelta(seconds=1))
            async_fire_time_changed(hass, end + timedelta(seconds=1))
            await hass.async_block_till_done()

            assert sensor.is_on is False
            assert mock_write.call_count == 3

            # A new press clears the expired marker and turns on again
            next_start = end + timedelta(seconds=5)
            next_end = next_start + timedelta(seconds=10)
            coord.data = with_protect_fields(
                coord.data,
                "cameras",
                "doorbell-1",
                lastRingStart=next_start.isoformat(),
                lastRingEnd=next_end.isoformat(),
                lastRingActiveUntil=next_end.timestamp(),
            )
            sensor._handle_coordinator_update()
            assert sensor.is_on is True

        sensor.async_entity_id_changed("binary_sensor.old_front_doorbell_ring")
        await sensor.async_remove()

    def test_doorbell_sensor_missing_camera_and_pre_add_sync(self) -> None:
        """Missing camera returns None and pre-add timer sync is a safe no-op."""
        description = next(
            d for d in BINARY_SENSOR_TYPES if d.key == "camera_doorbell_ring"
        )
        coord = _protect_coordinator()
        coord.data = with_protect_collection(coord.data, "cameras", {})
        sensor = UnifiProtectDoorbellBinarySensor(
            coordinator=coord,
            description=description,
            device_id="missing-cam",
        )
        assert sensor.is_on is None
        sensor._sync_ring_timer()

    def test_past_end_without_active_until_is_off_and_future_end_is_on(self) -> None:
        """Fallback uses lastRingEnd directly when lastRingActiveUntil is absent."""
        description = next(
            d for d in BINARY_SENSOR_TYPES if d.key == "camera_doorbell_ring"
        )
        now = dt_util.utcnow()
        coord = _protect_coordinator(
            {
                "lastRingStart": (now - timedelta(seconds=20)).isoformat(),
                "lastRingEnd": (now - timedelta(seconds=10)).isoformat(),
            }
        )
        sensor = UnifiProtectDoorbellBinarySensor(
            coordinator=coord,
            description=description,
            device_id="doorbell-1",
        )
        assert sensor.is_on is False

        coord.data = with_protect_fields(
            coord.data,
            "cameras",
            "doorbell-1",
            lastRingStart=now.isoformat(),
            lastRingEnd=(now + timedelta(seconds=10)).isoformat(),
        )
        assert sensor.is_on is True
