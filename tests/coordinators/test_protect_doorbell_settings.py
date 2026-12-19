# Copyright 2026 UniFi Insights contributors
"""Tests for Protect doorbell defaults, camera LED flags and redaction (#609)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from unifi_official_api import UniFiResponseError
from unifi_official_api.protect.models import Camera

from custom_components.unifi_insights.const import (
    DOMAIN,
    SERVICE_GET_DOORBELL_SETTINGS,
)
from custom_components.unifi_insights.coordinators.protect_lcd import (
    camera_led_overlay,
    doorbell_settings_response,
)
from custom_components.unifi_insights.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.unifi_insights.sensor import (
    async_setup_entry as sensor_setup_entry,
)
from custom_components.unifi_insights.services import async_setup_services
from custom_components.unifi_insights.switch import (
    UnifiProtectCameraLedSwitch,
)
from custom_components.unifi_insights.switch import (
    async_setup_entry as switch_setup_entry,
)
from tests.coordinators.test_protect_lcd import _make_console
from tests.fixtures.entities import EntityCollector

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_ALL_LEDS = {"isEnabled": True, "welcomeLed": True, "floodLed": False}


def _with_nvr(protect_coord: Any, facade: Any, nvr: dict[str, Any]) -> None:
    """Publish one NVR record on a console's Protect and facade snapshots."""
    protect_coord.data = {**protect_coord.data, "nvrs": {nvr["id"]: nvr}}
    facade.data = {**facade.data, "protect": protect_coord.data}


def _camera(led_settings: dict[str, Any]) -> Camera:
    """Return a library camera model with the given LED readback."""
    return Camera.model_validate(
        {"id": "cam-1", "mac": "AA:BB:CC:DD:EE:01", "ledSettings": led_settings}
    )


async def test_get_doorbell_settings_is_console_scoped(hass: HomeAssistant) -> None:
    """Each console returns only its own defaults; missing differs from empty."""
    await async_setup_services(hass)
    entry_a, protect_a, _client_a = _make_console(
        hass, entry_id="console-a", title="Console A", cameras={}
    )
    entry_b, protect_b, _client_b = _make_console(
        hass, entry_id="console-b", title="Console B", cameras={}
    )
    entry_c, protect_c, _client_c = _make_console(
        hass, entry_id="console-c", title="Console C", cameras={}
    )
    _with_nvr(
        protect_a,
        entry_a.runtime_data.coordinator,
        {
            "id": "nvr-a",
            "doorbellSettings": {
                "defaultMessageText": "WELCOME",
                "defaultMessageResetTimeoutMs": 60000,
                "customMessages": ["Back soon", "Leave at door"],
                "customImages": [
                    {"sprite": "sprite-a.png", "preview": "preview-a.png"},
                    "junk",
                ],
            },
        },
    )
    _with_nvr(
        protect_b,
        entry_b.runtime_data.coordinator,
        {"id": "nvr-b", "doorbellSettings": {"customMessages": []}},
    )
    _with_nvr(protect_c, entry_c.runtime_data.coordinator, {"id": "nvr-c"})

    async def _call(console: str) -> Any:
        return await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_DOORBELL_SETTINGS,
            {"console_id": console},
            blocking=True,
            return_response=True,
        )

    try:
        assert await _call("Console A") == {
            "available": True,
            "nvr_id": "nvr-a",
            "default_message_text": "WELCOME",
            "default_message_reset_timeout_ms": 60000,
            "custom_messages": ["Back soon", "Leave at door"],
            "custom_images": [{"sprite": "sprite-a.png", "preview": "preview-a.png"}],
        }
        response_b = await _call("Console B")
        assert response_b["custom_messages"] == []
        assert response_b["custom_images"] is None
        assert response_b["default_message_reset_timeout_ms"] is None
        assert "Back soon" not in str(response_b)
        assert await _call("Console C") == {"available": False}

        # Several Protect consoles: a request must name one.
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_GET_DOORBELL_SETTINGS,
                {},
                blocking=True,
                return_response=True,
            )
    finally:
        for entry in (entry_a, entry_b, entry_c):
            await entry.runtime_data.coordinator.async_shutdown()


async def test_led_write_sends_only_its_key_and_reconciles_readback(
    hass: HomeAssistant,
) -> None:
    """A partial write keeps sibling flags; readback wins; failure keeps state."""
    entry, protect, client = _make_console(
        hass,
        entry_id="console-led",
        title="LED Console",
        cameras={"cam-1": {"id": "cam-1", "ledSettings": dict(_ALL_LEDS)}},
    )
    try:
        # A partial readback: only the written key comes back.
        client.cameras.set_led_settings = AsyncMock(
            return_value=_camera({"welcomeLed": False})
        )
        await protect.async_set_camera_leds("cam-1", welcome_led=False)
        client.cameras.set_led_settings.assert_awaited_once_with(
            "cam-1", is_enabled=None, welcome_led=False, flood_led=None
        )
        assert protect.data["cameras"]["cam-1"]["ledSettings"] == {
            "isEnabled": True,
            "welcomeLed": False,
            "floodLed": False,
        }

        # The console reports a different value than written: it wins.
        client.cameras.set_led_settings = AsyncMock(
            return_value=_camera({"isEnabled": True, "floodLed": False})
        )
        await protect.async_set_camera_leds("cam-1", flood_led=True)
        assert protect.data["cameras"]["cam-1"]["ledSettings"]["floodLed"] is False

        # A rejected write raises and leaves the previous state intact.
        before = protect.data["cameras"]["cam-1"]["ledSettings"]
        client.cameras.set_led_settings = AsyncMock(
            side_effect=UniFiResponseError("rejected", status_code=400)
        )
        with pytest.raises(HomeAssistantError):
            await protect.async_set_camera_leds("cam-1", welcome_led=True)
        assert protect.data["cameras"]["cam-1"]["ledSettings"] == before
    finally:
        await entry.runtime_data.coordinator.async_shutdown()


async def test_led_switches_follow_reported_capability(hass: HomeAssistant) -> None:
    """LED switches exist only for reported flags, read them and write one key."""
    entry, _protect, _client = _make_console(
        hass,
        entry_id="console-switch",
        title="Switch Console",
        cameras={
            "doorbell": {
                "id": "doorbell",
                "name": "Front",
                "state": "CONNECTED",
                "ledSettings": dict(_ALL_LEDS),
            },
            "bullet": {
                "id": "bullet",
                "name": "Yard",
                "state": "CONNECTED",
                "ledSettings": {"isEnabled": True, "welcomeLed": None},
            },
            "no-leds": {"id": "no-leds", "name": "Shed", "state": "CONNECTED"},
        },
    )
    facade = entry.runtime_data.coordinator
    try:
        collected: list[Any] = []
        await switch_setup_entry(hass, entry, EntityCollector(collected))
        led_switches = {
            (ent._device_id, ent.entity_description.key): ent
            for ent in collected
            if isinstance(ent, UnifiProtectCameraLedSwitch)
        }
        assert set(led_switches) == {
            ("doorbell", "welcome_led"),
            ("doorbell", "flood_led"),
        }
        welcome = led_switches["doorbell", "welcome_led"]
        flood = led_switches["doorbell", "flood_led"]
        assert welcome.unique_id == "unifi_insights_camera_doorbell_welcome_led"
        assert welcome.is_on is True
        assert welcome.entity_description.entity_registry_enabled_default is False
        assert flood.entity_description.entity_registry_enabled_default is False
        assert flood.is_on is False

        protect_owner = MagicMock()
        protect_owner.async_set_camera_leds = AsyncMock()
        facade.require_protect_coordinator = MagicMock(return_value=protect_owner)
        await welcome.async_turn_off()
        protect_owner.async_set_camera_leds.assert_awaited_once_with(
            "doorbell", welcome_led=False
        )
        protect_owner.async_set_camera_leds.reset_mock()
        await flood.async_turn_on()
        protect_owner.async_set_camera_leds.assert_awaited_once_with(
            "doorbell", flood_led=True
        )

        # A flag that disappears reads as unknown rather than off.
        facade.data = {
            **facade.data,
            "protect": {
                **facade.data["protect"],
                "cameras": {"doorbell": {"id": "doorbell", "ledSettings": "bad"}},
            },
        }
        assert welcome.is_on is None
    finally:
        await facade.async_shutdown()


async def test_nvr_timeout_sensor_and_diagnostics_redaction(
    hass: HomeAssistant,
) -> None:
    """60000 ms reads as 60 s; a missing value is unknown; text is redacted."""
    entry, protect, _client = _make_console(
        hass, entry_id="console-nvr", title="NVR Console", cameras={}
    )
    facade = entry.runtime_data.coordinator
    _with_nvr(
        protect,
        facade,
        {
            "id": "nvr-1",
            "name": "NVR",
            "state": "CONNECTED",
            "doorbellSettings": {
                "defaultMessageText": "Ring for Alice",
                "defaultMessageResetTimeoutMs": 60000,
                "customMessages": ["Bob is out"],
                "customImages": [{"sprite": "s.png", "preview": "p.png"}],
            },
        },
    )
    try:
        collected: list[Any] = []
        await sensor_setup_entry(hass, entry, EntityCollector(collected))
        timeout = next(
            ent
            for ent in collected
            if getattr(ent, "entity_description", None) is not None
            and ent.entity_description.key == "doorbell_message_reset_timeout"
        )
        assert timeout.native_value == 60
        assert timeout.native_unit_of_measurement == "s"
        # It does not carry the NVR storage attributes, which change constantly.
        timeout._update_from_data()
        assert timeout.extra_state_attributes == {}

        diag = await async_get_config_entry_diagnostics(hass, entry)
        text = str(diag)
        assert "Alice" not in text
        assert "Bob is out" not in text
        assert "s.png" not in text

        for bad in (None, True, -1, float("inf"), "60000"):
            _with_nvr(
                protect,
                facade,
                {
                    "id": "nvr-1",
                    "state": "CONNECTED",
                    "doorbellSettings": {"defaultMessageResetTimeoutMs": bad},
                },
            )
            assert timeout.native_value is None, bad
        _with_nvr(protect, facade, {"id": "nvr-1", "state": "CONNECTED"})
        assert timeout.native_value is None
    finally:
        await facade.async_shutdown()


def test_pure_helpers_tolerate_malformed_records() -> None:
    """Malformed readbacks, NVRs and image lists are skipped, never raised."""
    assert camera_led_overlay({"welcome_led": True}, {"ledSettings": "bad"}) == {
        "ledSettings": {"welcomeLed": True}
    }
    assert camera_led_overlay(
        {"is_enabled": False, "flood_led": None},
        {"ledSettings": {"isEnabled": "yes", "floodLed": True}},
    ) == {"ledSettings": {"isEnabled": False}}
    assert doorbell_settings_response({"nvr-x": "not-a-dict"}) == {"available": False}
    assert (
        doorbell_settings_response(
            {"nvr-1": {"doorbellSettings": {"customImages": "bad"}}}
        )["custom_images"]
        is None
    )
