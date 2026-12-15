# Copyright 2026 UniFi Insights contributors
"""Tests for Protect doorbell LCD messages, sensor, actions, and redaction (#497)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry
from unifi_official_api import UniFiResponseError
from unifi_official_api.protect.models import (
    Camera,
    DeviceFile,
    FileType,
    LcdMessage,
    LcdMessageType,
)

from custom_components.unifi_insights.const import (
    DOMAIN,
    SERVICE_LIST_LCD_IMAGES,
    SERVICE_SET_LCD_MESSAGE,
)
from custom_components.unifi_insights.coordinators.config import (
    UnifiInsightsConfigCoordinator,
)
from custom_components.unifi_insights.coordinators.device import (
    UnifiInsightsDeviceCoordinator,
)
from custom_components.unifi_insights.coordinators.facade import (
    UnifiInsightsFacadeCoordinator,
)
from custom_components.unifi_insights.coordinators.protect import (
    UnifiInsightsProtectCoordinator,
)
from custom_components.unifi_insights.coordinators.protect_events import (
    CommandOverlay,
    DeviceFrame,
    Fetched,
    Instant,
    RestBatch,
    begin_request,
    initial_state,
    reconcile,
)
from custom_components.unifi_insights.coordinators.protect_lcd import (
    camera_lcd_message_attributes,
    camera_lcd_message_state,
    camera_supports_lcd_message,
)
from custom_components.unifi_insights.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_insights.sensor import (
    async_setup_entry as sensor_setup_entry,
)
from custom_components.unifi_insights.services import async_setup_services
from tests.fixtures.entities import EntityCollector

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def test_camera_lcd_capability_and_projection() -> None:
    """Only verified LCD doorbell types are eligible; idle omits lcdMessage -> none."""
    assert camera_supports_lcd_message({"type": "UVC G6 Pro Entry"}) is True
    assert camera_supports_lcd_message({"type": "UVC G4 Doorbell Pro"}) is True
    assert camera_supports_lcd_message({"model": "UVC G4 Doorbell Pro PoE"}) is True
    assert camera_supports_lcd_message({"type": "UVC G6 Entry"}) is False
    assert camera_supports_lcd_message({"type": "UVC G5 Bullet"}) is False
    assert camera_supports_lcd_message(None) is False

    # Idle camera with omitted or empty lcdMessage
    assert camera_lcd_message_state({"id": "cam-1"}) == "none"
    assert camera_lcd_message_attributes({"id": "cam-1"}) == {}
    assert camera_lcd_message_state({"id": "cam-1", "lcdMessage": {}}) == "none"

    # Timed custom message
    cam_custom = {
        "id": "cam-1",
        "lcdMessage": {
            "type": "CUSTOM_MESSAGE",
            "text": "Back at 3",
            "resetAt": 1797239714442,
        },
    }
    assert camera_lcd_message_state(cam_custom) == "custom_message"
    attrs = camera_lcd_message_attributes(cam_custom)
    assert attrs["text"] == "Back at 3"
    assert attrs["reset_at"].startswith("2026-12-14T09:15:14.442000")

    # Snake-case fallback and unknown message type
    cam_snake = {
        "id": "cam-1",
        "lcd_message": {"type": "FUTURE_TYPE", "text": "Hi", "reset_at": None},
    }
    assert camera_lcd_message_state(cam_snake) == "unknown"
    assert camera_lcd_message_attributes(cam_snake) == {"text": "Hi"}


def test_protect_events_lcd_reconciliation_wholesale_replace_and_partial_preserve() -> (
    None
):
    """Overlay replaces lcdMessage; partial frame preserves; full poll clears."""
    now = Instant(100.0, datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC))
    state = initial_state()
    cache: dict[str, Any] = {
        "cameras": {
            "cam-1": {
                "id": "cam-1",
                "type": "UVC G6 Pro Entry",
                "lcdMessage": {
                    "type": "CUSTOM_MESSAGE",
                    "text": "Old secret text",
                    "resetAt": 1797239714442,
                },
            }
        }
    }

    # Partial WebSocket DeviceFrame without lcdMessage preserves existing lcdMessage
    step = reconcile(
        state,
        cache,
        DeviceFrame("camera", "cam-1", {"isMotionDetected": True}),
        now,
    )
    assert step.cache["cameras"]["cam-1"]["lcdMessage"]["text"] == "Old secret text"
    assert step.cache["cameras"]["cam-1"]["isMotionDetected"] is True

    # CommandOverlay replacing custom text drops stale text and resetAt
    step2 = reconcile(
        step.state,
        step.cache,
        CommandOverlay(
            "cameras",
            "cam-1",
            {"lcdMessage": {"type": "DO_NOT_DISTURB", "resetAt": None}},
        ),
        now,
    )
    assert step2.cache["cameras"]["cam-1"]["lcdMessage"] == {
        "type": "DO_NOT_DISTURB",
        "resetAt": None,
    }
    assert "text" not in step2.cache["cameras"]["cam-1"]["lcdMessage"]

    # Full REST poll with omitted/None lcdMessage clears active LCD state back to idle
    stamp = begin_request(step2.state, "cameras", now)
    step3 = reconcile(
        step2.state,
        step2.cache,
        RestBatch(
            stamp,
            Fetched(
                {
                    "cam-1": {
                        "id": "cam-1",
                        "type": "UVC G6 Pro Entry",
                        "lcdMessage": None,
                    }
                },
                complete=True,
            ),
        ),
        now,
    )
    assert camera_lcd_message_state(step3.cache["cameras"]["cam-1"]) == "none"
    assert camera_lcd_message_attributes(step3.cache["cameras"]["cam-1"]) == {}


def _make_console(
    hass: HomeAssistant,
    *,
    entry_id: str,
    title: str,
    cameras: dict[str, dict[str, Any]],
) -> tuple[MockConfigEntry, UnifiInsightsProtectCoordinator, MagicMock]:
    """Create a console entry with a Protect coordinator and mock client."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id=entry_id,
        title=title,
        data={"host": "192.168.1.1", "api_key": "secret-key"},
        unique_id=f"console-{entry_id}",
    )
    entry.add_to_hass(hass)

    network_client = MagicMock()
    protect_client = MagicMock()
    protect_client.cameras.set_lcd_message = AsyncMock()
    protect_client.application.get_files = AsyncMock(return_value=[])

    config_coord = UnifiInsightsConfigCoordinator(
        hass=hass,
        network_client=network_client,
        protect_client=protect_client,
        entry=entry,
    )
    device_coord = UnifiInsightsDeviceCoordinator(
        hass=hass,
        network_client=network_client,
        protect_client=protect_client,
        entry=entry,
        config_coordinator=config_coord,
    )
    protect_coord = UnifiInsightsProtectCoordinator(
        hass=hass,
        network_client=network_client,
        protect_client=protect_client,
        entry=entry,
    )
    protect_coord.data = {
        **protect_coord.data,
        "cameras": cameras,
    }
    facade = UnifiInsightsFacadeCoordinator(
        hass=hass,
        network_client=network_client,
        protect_client=protect_client,
        entry=entry,
        config_coordinator=config_coord,
        device_coordinator=device_coord,
        protect_coordinator=protect_coord,
    )
    facade.data = {
        **facade.data,
        "protect": protect_coord.data,
    }  # type: ignore[assignment]
    entry.runtime_data = SimpleNamespace(
        coordinator=facade,
        config_coordinator=config_coord,
        device_coordinator=device_coord,
        protect_coordinator=protect_coord,
        innerspace_coordinator=None,
        network_client=network_client,
        protect_client=protect_client,
        access_coordinator=None,
        drive_coordinator=None,
        mobility_coordinator=None,
        carrier_fabric_coordinator=None,
        site_manager_coordinator=None,
    )
    return entry, protect_coord, protect_client


async def test_lcd_sensor_discovery_and_diagnostics_redaction(
    hass: HomeAssistant,
) -> None:
    """Idle G6 Pro Entry discovers lcd_message=none; diagnostics redacts text."""
    entry, protect_coord, _client = _make_console(
        hass,
        entry_id="entry-lcd-1",
        title="Main Console",
        cameras={
            "doorbell-pro": {
                "id": "doorbell-pro",
                "name": "Front Doorbell",
                "type": "UVC G6 Pro Entry",
                "state": "CONNECTED",
            },
            "doorbell-basic": {
                "id": "doorbell-basic",
                "name": "Side Entry",
                "type": "UVC G6 Entry",
                "state": "CONNECTED",
            },
        },
    )

    try:
        collected: list[Any] = []
        await sensor_setup_entry(hass, entry, EntityCollector(collected))
        lcd_sensors = [
            ent
            for ent in collected
            if getattr(ent, "entity_description", None) is not None
            and ent.entity_description.key == "lcd_message"
        ]
        assert len(lcd_sensors) == 1
        sensor = lcd_sensors[0]
        assert sensor._device_id == "doorbell-pro"
        assert sensor.native_value == "none"
        assert sensor.extra_state_attributes == {}

        # Update camera with sensitive custom text and verify diagnostics redaction
        protect_coord._publish_overlay(
            "cameras",
            "doorbell-pro",
            {
                "lcdMessage": {
                    "type": "CUSTOM_MESSAGE",
                    "text": "Key under mat for Alice",
                    "resetAt": 1797239714442,
                }
            },
        )
        entry.runtime_data.coordinator.data = {
            **entry.runtime_data.coordinator.data,
            "protect": {
                **protect_coord.data,
                "cameras": {**protect_coord.data["cameras"], "bad-cam": "not-a-dict"},
            },
        }
        diag = await async_get_config_entry_diagnostics(hass, entry)
        cam_diag = diag["data"]["protect"]["cameras"]["doorbell-pro"]
        assert cam_diag["lcdMessage"]["type"] == "CUSTOM_MESSAGE"
        assert cam_diag["lcdMessage"]["text"] == "**REDACTED**"
        assert diag["data"]["protect"]["cameras"]["bad-cam"] == "not-a-dict"
        assert "Alice" not in str(diag)
    finally:
        await entry.runtime_data.coordinator.async_shutdown()


async def test_lcd_services_routing_validation_and_modes(
    hass: HomeAssistant,
) -> None:
    """set_lcd_message and list_lcd_images validate, route, and update state."""
    await async_setup_services(hass)

    entry1, protect1, client1 = _make_console(
        hass,
        entry_id="console-a",
        title="Console A",
        cameras={
            "cam-shared": {
                "id": "cam-shared",
                "type": "UVC G6 Pro Entry",
                "state": "CONNECTED",
            },
            "cam-nolcd": {
                "id": "cam-nolcd",
                "type": "UVC G6 Entry",
                "state": "CONNECTED",
            },
        },
    )
    entry2, protect2, client2 = _make_console(
        hass,
        entry_id="console-b",
        title="Console B",
        cameras={
            "cam-b": {
                "id": "cam-b",
                "type": "UVC G4 Doorbell Pro",
                "state": "CONNECTED",
            },
        },
    )
    client2.application.get_files = AsyncMock(
        return_value=[
            DeviceFile(
                name="anim-1.gif", originalName="Welcome", type=FileType.ANIMATIONS
            ),
            DeviceFile(name="  ", type=FileType.ANIMATIONS),
        ]
    )

    try:
        # 1. list_lcd_images on Console B returns only non-blank assets
        resp = await hass.services.async_call(
            DOMAIN,
            SERVICE_LIST_LCD_IMAGES,
            {"console_id": "Console B"},
            blocking=True,
            return_response=True,
        )
        assert resp == {
            "images": [{"id": "anim-1.gif", "name": "Welcome", "type": "animations"}]
        }

        # 2. DO_NOT_DISTURB with default reset_mode (omitted reset_at)
        client1.cameras.set_lcd_message = AsyncMock(
            return_value=Camera.model_validate(
                {
                    "id": "cam-shared",
                    "mac": "AA:BB:CC:DD:EE:01",
                    "lcdMessage": {"type": "DO_NOT_DISTURB", "text": "DO NOT DISTURB"},
                }
            )
        )
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_LCD_MESSAGE,
            {"camera_id": "cam-shared", "message_type": "do_not_disturb"},
            blocking=True,
        )
        call_args = client1.cameras.set_lcd_message.await_args
        assert call_args is not None
        assert call_args.args == ("cam-shared", LcdMessageType.DO_NOT_DISTURB)
        assert "reset_at" not in call_args.kwargs
        assert (
            protect1.data["cameras"]["cam-shared"]["lcdMessage"]["type"]
            == "DO_NOT_DISTURB"
        )

        # 3. LEAVE_PACKAGE_AT_DOOR with reset_mode="never" (explicit None)
        client1.cameras.set_lcd_message = AsyncMock(
            return_value=Camera.model_validate(
                {
                    "id": "cam-shared",
                    "mac": "AA:BB:CC:DD:EE:01",
                    "lcdMessage": {"type": "LEAVE_PACKAGE_AT_DOOR", "resetAt": None},
                }
            )
        )
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_LCD_MESSAGE,
            {
                "camera_id": "cam-shared",
                "message_type": "leave_package_at_door",
                "reset_mode": "never",
            },
            blocking=True,
        )
        assert client1.cameras.set_lcd_message.await_args.kwargs == {"reset_at": None}  # type: ignore[union-attr]

        # 4. CUSTOM_MESSAGE with timed ISO datetime and int Unix ms
        client1.cameras.set_lcd_message = AsyncMock(
            return_value=Camera.model_validate(
                {
                    "id": "cam-shared",
                    "mac": "AA:BB:CC:DD:EE:01",
                    "lcdMessage": LcdMessage(
                        type=LcdMessageType.CUSTOM_MESSAGE,
                        text="Hello",
                        resetAt=1797239714442,
                    ),
                }
            )
        )
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_LCD_MESSAGE,
            {
                "camera_id": "cam-shared",
                "message_type": "custom_message",
                "text": "Hello",
                "reset_mode": "timed",
                "reset_at": "2026-12-14T09:15:14.442000+00:00",
            },
            blocking=True,
        )
        await_args = client1.cameras.set_lcd_message.await_args
        assert await_args is not None
        assert isinstance(await_args.kwargs["reset_at"], datetime)

        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_LCD_MESSAGE,
            {
                "camera_id": "cam-shared",
                "message_type": "custom_message",
                "text": "Hello",
                "reset_mode": "timed",
                "reset_at": 1797239714442,
            },
            blocking=True,
        )
        await_args = client1.cameras.set_lcd_message.await_args
        assert await_args is not None
        assert await_args.kwargs["reset_at"] == 1797239714442

        # 5. IMAGE validates against Console B assets and rejects missing IDs
        client2.cameras.set_lcd_message = AsyncMock(
            return_value=Camera.model_validate(
                {
                    "id": "cam-b",
                    "mac": "AA:BB:CC:DD:EE:02",
                    "lcdMessage": {"type": "IMAGE", "text": "anim-1.gif"},
                }
            )
        )
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_LCD_MESSAGE,
            {
                "camera_id": "cam-b",
                "message_type": "image",
                "text": "anim-1.gif",
            },
            blocking=True,
        )
        assert protect2.data["cameras"]["cam-b"]["lcdMessage"]["type"] == "IMAGE"

        client2.cameras.set_lcd_message.reset_mock()
        with pytest.raises(ServiceValidationError) as missing_img:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SET_LCD_MESSAGE,
                {
                    "camera_id": "cam-b",
                    "message_type": "image",
                    "text": "missing.gif",
                },
                blocking=True,
            )
        assert missing_img.value.translation_key == "lcd_image_not_found"
        client2.cameras.set_lcd_message.assert_not_awaited()

        # 6. Validation errors perform zero camera I/O
        client1.cameras.set_lcd_message.reset_mock()
        for bad_data, expected_key in (
            (
                {"camera_id": "cam-nolcd", "message_type": "do_not_disturb"},
                "lcd_message_unsupported",
            ),
            (
                {
                    "camera_id": "cam-shared",
                    "message_type": "custom_message",
                    "text": "   ",
                },
                "lcd_message_invalid_text",
            ),
            (
                {
                    "camera_id": "cam-shared",
                    "message_type": "custom_message",
                    "text": "x" * 41,
                },
                "lcd_message_text_too_long",
            ),
            (
                {
                    "camera_id": "cam-shared",
                    "message_type": "do_not_disturb",
                    "text": "Nope",
                },
                "lcd_message_text_not_allowed",
            ),
            (
                {"camera_id": "cam-shared", "message_type": "image", "text": "  "},
                "lcd_image_not_found",
            ),
            (
                {
                    "camera_id": "cam-shared",
                    "message_type": "do_not_disturb",
                    "reset_mode": "timed",
                },
                "lcd_message_invalid_reset_at",
            ),
            (
                {
                    "camera_id": "cam-shared",
                    "message_type": "do_not_disturb",
                    "reset_mode": "timed",
                    "reset_at": -5,
                },
                "lcd_message_invalid_reset_at",
            ),
            (
                {
                    "camera_id": "cam-shared",
                    "message_type": "do_not_disturb",
                    "reset_mode": "timed",
                    "reset_at": "not-a-date",
                },
                "lcd_message_invalid_reset_at",
            ),
        ):
            with pytest.raises(ServiceValidationError) as exc:
                await hass.services.async_call(
                    DOMAIN,
                    SERVICE_SET_LCD_MESSAGE,
                    bad_data,
                    blocking=True,
                )
            assert exc.value.translation_key == expected_key
        client1.cameras.set_lcd_message.assert_not_awaited()

        # 7. API error raises translated HomeAssistantError without mutating cache
        before_lcd = dict(protect1.data["cameras"]["cam-shared"]["lcdMessage"])
        client1.cameras.set_lcd_message = AsyncMock(
            side_effect=UniFiResponseError("server error", status_code=500)
        )
        with pytest.raises(HomeAssistantError) as api_err:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SET_LCD_MESSAGE,
                {"camera_id": "cam-shared", "message_type": "do_not_disturb"},
                blocking=True,
            )
        assert api_err.value.translation_key == "lcd_message_set_failed"
        assert protect1.data["cameras"]["cam-shared"]["lcdMessage"] == before_lcd

        # 8. Uncached camera and invalid message_type/reset_mode coordinator checks
        with pytest.raises(ServiceValidationError) as uncached_err:
            await protect1.async_set_lcd_message("missing-cam", "do_not_disturb")
        assert uncached_err.value.translation_key == "protect_camera_not_found"

        with pytest.raises(ServiceValidationError) as bad_type_err:
            await protect1.async_set_lcd_message("cam-shared", "INVALID")
        assert bad_type_err.value.translation_key == "lcd_message_invalid_type"

        with pytest.raises(ServiceValidationError) as bad_mode_err:
            await protect1.async_set_lcd_message(
                "cam-shared", "do_not_disturb", reset_mode="bogus"
            )
        assert bad_mode_err.value.translation_key == "lcd_message_invalid_reset_at"

        # 9. Timed reset_at edge cases and dict/None lcd_message return values
        client1.cameras.set_lcd_message = AsyncMock(
            return_value=SimpleNamespace(
                lcd_message={"type": "DO_NOT_DISTURB", "resetAt": None}
            )
        )
        await protect1.async_set_lcd_message(
            "cam-shared",
            "do_not_disturb",
            reset_mode="timed",
            reset_at=datetime(2026, 12, 14, 9, 15, 14, tzinfo=UTC),
        )
        assert protect1.data["cameras"]["cam-shared"]["lcdMessage"] == {
            "type": "DO_NOT_DISTURB",
            "resetAt": None,
        }

        # Fallback GET refreshes state when PATCH response omits lcdMessage
        client1.cameras.set_lcd_message = AsyncMock(
            return_value=SimpleNamespace(lcd_message=None)
        )
        client1.cameras.get = AsyncMock(
            return_value=SimpleNamespace(
                lcd_message={"type": "CUSTOM_MESSAGE", "text": "From GET"}
            )
        )
        await protect1.async_set_lcd_message(
            "cam-shared",
            "custom_message",
            text="From GET",
            reset_mode="timed",
            reset_at="2026-12-14T09:15:14",
        )
        client1.cameras.get.assert_awaited_once_with("cam-shared")
        assert protect1.data["cameras"]["cam-shared"]["lcdMessage"] == {
            "type": "CUSTOM_MESSAGE",
            "text": "From GET",
        }

        # Fallback GET failure does not turn a succeeded write into an error or
        # falsely clear the screen state to None.
        client1.cameras.get = AsyncMock(
            side_effect=UniFiResponseError("transient", status_code=503)
        )
        await protect1.async_set_lcd_message("cam-shared", "do_not_disturb")
        assert protect1.data["cameras"]["cam-shared"]["lcdMessage"] == {
            "type": "CUSTOM_MESSAGE",
            "text": "From GET",
        }

        for bad_reset in (
            datetime(2026, 12, 14, 9, 0, 0),  # noqa: DTZ001
            datetime(1969, 12, 31, 23, 59, 0, tzinfo=UTC),  # pre-epoch datetime
            "1969-12-31T23:59:00+00:00",  # pre-epoch ISO
            True,
            3.14,
        ):
            with pytest.raises(ServiceValidationError) as dt_err:
                await protect1.async_set_lcd_message(
                    "cam-shared",
                    "do_not_disturb",
                    reset_mode="timed",
                    reset_at=bad_reset,
                )
            assert dt_err.value.translation_key == "lcd_message_invalid_reset_at"
    finally:
        await entry1.runtime_data.coordinator.async_shutdown()
        await entry2.runtime_data.coordinator.async_shutdown()
