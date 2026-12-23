# Copyright 2026 UniFi Insights contributors
"""Tests for passive gateway speedtest and test-server sensors (#590)."""

from __future__ import annotations

import copy
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorExtraStoredData,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    STATE_UNKNOWN,
    EntityCategory,
    UnitOfDataRate,
    UnitOfTime,
)
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import mock_restore_cache_with_extra_data
from unifi_official_api.exceptions import (
    UniFiConnectionError,
    UniFiNotFoundError,
    UniFiResponseError,
    UniFiUnsupportedError,
)
from unifi_official_api.network import SpeedtestResult, UniFiNetworkClient
from unifi_official_api.protect import UniFiProtectClient

from custom_components.unifi_insights.const import DOMAIN
from custom_components.unifi_insights.coordinators.device import MAX_STATS_REUSE_POLLS
from custom_components.unifi_insights.data_transforms import (
    SPEEDTEST_ATTRIBUTION_VERSION,
    normalize_legacy_speedtest,
    normalize_speedtest_interface,
    normalize_v2_speedtest_records,
    reconcile_gateway_speedtest,
    speedtest_download_value,
    speedtest_last_run_value,
    speedtest_ping_value,
    speedtest_server_city_value,
    speedtest_server_country_value,
    speedtest_server_provider_url_value,
    speedtest_server_provider_value,
    speedtest_timestamp_advanced,
    speedtest_timestamp_snapshot,
    speedtest_upload_value,
    validate_restored_speedtest_state,
    wan_speedtest_attribution,
    wan_speedtest_record,
    wan_speedtest_value,
)
from custom_components.unifi_insights.sensor import (
    PER_WAN_SPEEDTEST_SENSOR_TYPES,
    UnifiInsightsWanSpeedtestSensor,
)
from tests.fixtures.command_owners import (
    autospec_client,
    seed_network_client,
    seed_protect_client,
)
from tests.fixtures.library_responses import (
    SAMPLE_PDU_DEVICE,
    SAMPLE_PDU_LEGACY_DEVICE,
    SAMPLE_UDM_PRO_OVERVIEW_API,
    SAMPLE_UDM_PRO_STATS,
)

if TYPE_CHECKING:
    from unittest.mock import NonCallableMagicMock

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

_GATEWAY_ID = SAMPLE_UDM_PRO_OVERVIEW_API["id"]
_GATEWAY_MAC = SAMPLE_UDM_PRO_OVERVIEW_API["macAddress"]
_PDU_ID = SAMPLE_PDU_DEVICE["id"]

_SPEEDTEST_KEYS = (
    "speedtest_download",
    "speedtest_upload",
    "speedtest_ping",
    "speedtest_last_run",
    "speedtest_server_provider",
    "speedtest_server_provider_url",
    "speedtest_server_city",
    "speedtest_server_country",
)
_PER_WAN_SPEEDTEST_PRIMARY_KEYS = (
    "wan_speedtest_download",
    "wan_speedtest_upload",
    "wan_speedtest_ping",
)
_PER_WAN_SPEEDTEST_DIAGNOSTIC_KEYS = (
    "wan_speedtest_last_run",
    "wan_speedtest_server_provider",
    "wan_speedtest_server_provider_url",
    "wan_speedtest_server_city",
    "wan_speedtest_server_country",
)
_PER_WAN_SPEEDTEST_KEYS = (
    *_PER_WAN_SPEEDTEST_PRIMARY_KEYS,
    *_PER_WAN_SPEEDTEST_DIAGNOSTIC_KEYS,
)


def _network_client_with_legacy(
    legacy_gateway: dict[str, Any],
    *,
    include_non_gateway: bool = False,
) -> NonCallableMagicMock:
    """Return a Network client seeded with one UDM Pro gateway and legacy payload."""
    client = autospec_client(UniFiNetworkClient)
    seed_network_client(client)
    devices: list[dict[str, Any]] = [copy.deepcopy(SAMPLE_UDM_PRO_OVERVIEW_API)]
    legacy_devices: list[dict[str, Any]] = [{"mac": _GATEWAY_MAC, **legacy_gateway}]
    if include_non_gateway:
        devices.append(copy.deepcopy(SAMPLE_PDU_DEVICE))
        legacy_devices.append(copy.deepcopy(SAMPLE_PDU_LEGACY_DEVICE))
    client.devices.get_all.return_value = devices
    client.devices.get_statistics.return_value = copy.deepcopy(SAMPLE_UDM_PRO_STATS)
    client.devices.get_legacy_site_devices.return_value = legacy_devices
    return client


def _protect_client() -> NonCallableMagicMock:
    """Return a seeded Protect client mock."""
    protect = autospec_client(UniFiProtectClient)
    seed_protect_client(protect)
    return protect


async def _setup_network_entry(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    network: NonCallableMagicMock,
) -> None:
    """Set up a config entry backed by the given mocked Network client."""
    protect = _protect_client()
    mock_config_entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.unifi_insights.UniFiNetworkClient",
            MagicMock(return_value=network),
        ),
        patch(
            "custom_components.unifi_insights.UniFiProtectClient",
            MagicMock(return_value=protect),
        ),
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED


async def _reload_network_entry(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    network: NonCallableMagicMock,
) -> None:
    """Reload a config entry backed by the given mocked Network client."""
    with (
        patch(
            "custom_components.unifi_insights.UniFiNetworkClient",
            MagicMock(return_value=network),
        ),
        patch(
            "custom_components.unifi_insights.UniFiProtectClient",
            MagicMock(return_value=_protect_client()),
        ),
    ):
        await hass.config_entries.async_reload(mock_config_entry.entry_id)
        await hass.async_block_till_done()


def test_normalize_legacy_speedtest_complete_speedtest_status() -> None:
    """Complete speedtest-status payload normalizes metrics, timestamp, and server."""
    rundate = 1734140400  # 2024-12-14T01:40:00+00:00
    result = normalize_legacy_speedtest(
        {
            "speedtest-status": {
                "xput_download": 932.45,
                "xput_upload": 112.8,
                "latency": 7,
                "rundate": rundate,
                "source_interface": "if!eth8",
                "server": {
                    "provider": "Exascale",
                    "provider_url": "speedtest.exascale.co.uk",
                    "city": "London",
                    "country": "United Kingdom",
                },
            }
        }
    )

    assert result == {
        "source": "speedtest_status",
        "download_mbps": 932.45,
        "upload_mbps": 112.8,
        "ping_ms": 7.0,
        "last_run": float(rundate),
        "source_interface": "if!eth8",
        "server": {
            "provider": "Exascale",
            "provider_url": "speedtest.exascale.co.uk",
            "city": "London",
            "country": "United Kingdom",
        },
    }

    device = {"speedtest": result}
    assert speedtest_download_value(device) == 932.45
    assert speedtest_upload_value(device) == 112.8
    assert speedtest_ping_value(device) == 7.0
    assert speedtest_last_run_value(device) == datetime(
        2024, 12, 14, 1, 40, 0, tzinfo=UTC
    )
    assert speedtest_server_provider_value(device) == "Exascale"
    assert speedtest_server_provider_url_value(device) == "speedtest.exascale.co.uk"
    assert speedtest_server_city_value(device) == "London"
    assert speedtest_server_country_value(device) == "United Kingdom"


async def test_gateway_speedtest_sensors_end_to_end_complete_payload(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Gateway exposes primary speedtest sensors enabled and metadata disabled."""
    rundate = 1734140400  # 2024-12-14T01:40:00+00:00
    network = _network_client_with_legacy(
        {
            "speedtest-status": {
                "xput_download": 932.45,
                "xput_upload": 112.8,
                "latency": 7,
                "rundate": rundate,
                "server": {
                    "provider": "Exascale",
                    "provider_url": "speedtest.exascale.co.uk",
                    "city": "London",
                    "country": "United Kingdom",
                },
            }
        },
        include_non_gateway=True,
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    # Non-gateway device must never receive gateway speedtest sensors.
    for key in _SPEEDTEST_KEYS:
        assert (
            entity_registry.async_get_entity_id(
                "sensor", DOMAIN, f"default_{_PDU_ID}_{key}"
            )
            is None
        )

    # Primary speedtest metrics: enabled by default, proper units/device/state classes.
    download_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_download"
    )
    upload_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_upload"
    )
    ping_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_ping"
    )
    assert download_id is not None
    assert upload_id is not None
    assert ping_id is not None

    for eid in (download_id, upload_id, ping_id):
        reg = entity_registry.async_get(eid)
        assert reg is not None
        assert reg.disabled_by is None
        assert reg.entity_category is None

    dl_state = hass.states.get(download_id)
    ul_state = hass.states.get(upload_id)
    ping_state = hass.states.get(ping_id)
    assert dl_state is not None
    assert ul_state is not None
    assert ping_state is not None

    assert dl_state.state == "932.45"
    assert (
        dl_state.attributes["unit_of_measurement"] == UnitOfDataRate.MEGABITS_PER_SECOND
    )
    assert dl_state.attributes["device_class"] == SensorDeviceClass.DATA_RATE
    assert dl_state.attributes["state_class"] == SensorStateClass.MEASUREMENT

    assert ul_state.state == "112.8"
    assert (
        ul_state.attributes["unit_of_measurement"] == UnitOfDataRate.MEGABITS_PER_SECOND
    )
    assert ul_state.attributes["device_class"] == SensorDeviceClass.DATA_RATE
    assert ul_state.attributes["state_class"] == SensorStateClass.MEASUREMENT

    assert ping_state.state == "7.0"
    assert ping_state.attributes["unit_of_measurement"] == UnitOfTime.MILLISECONDS
    assert ping_state.attributes["device_class"] == SensorDeviceClass.DURATION
    assert ping_state.attributes["state_class"] == SensorStateClass.MEASUREMENT

    # Diagnostic metadata sensors: EntityCategory.DIAGNOSTIC and disabled by default.
    diagnostic_keys = (
        "speedtest_last_run",
        "speedtest_server_provider",
        "speedtest_server_provider_url",
        "speedtest_server_city",
        "speedtest_server_country",
    )
    diag_ids: dict[str, str] = {}
    for key in diagnostic_keys:
        eid = entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"default_{_GATEWAY_ID}_{key}"
        )
        assert eid is not None
        reg = entity_registry.async_get(eid)
        assert reg is not None
        assert reg.entity_category is EntityCategory.DIAGNOSTIC
        assert reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        diag_ids[key] = eid
        entity_registry.async_update_entity(eid, disabled_by=None)

    await _reload_network_entry(hass, mock_config_entry, network)

    last_run_state = hass.states.get(diag_ids["speedtest_last_run"])
    assert last_run_state is not None
    assert last_run_state.state == "2024-12-14T01:40:00+00:00"
    assert last_run_state.attributes["device_class"] == SensorDeviceClass.TIMESTAMP

    assert hass.states.get(diag_ids["speedtest_server_provider"]).state == "Exascale"  # type: ignore[union-attr]
    assert (
        hass.states.get(diag_ids["speedtest_server_provider_url"]).state  # type: ignore[union-attr]
        == "speedtest.exascale.co.uk"
    )
    assert hass.states.get(diag_ids["speedtest_server_city"]).state == "London"  # type: ignore[union-attr]
    assert (
        hass.states.get(diag_ids["speedtest_server_country"]).state  # type: ignore[union-attr]
        == "United Kingdom"
    )


def test_normalize_legacy_speedtest_partial_status_never_mixes_uplink() -> None:
    """Partial speedtest-status stays atomic and never borrows fields from uplink."""
    result = normalize_legacy_speedtest(
        {
            "speedtest-status": {
                "xput_download": 610.2,
                "xput_upload": 95.4,
            },
            "uplink": {
                "xput_down": 300.0,
                "xput_up": 40.0,
                "speedtest_ping": 19,
                "speedtest_lastrun": 1700000000,
            },
        }
    )

    assert result == {
        "source": "speedtest_status",
        "download_mbps": 610.2,
        "upload_mbps": 95.4,
    }
    device = {"speedtest": result}
    assert speedtest_download_value(device) == 610.2
    assert speedtest_upload_value(device) == 95.4
    assert speedtest_ping_value(device) is None
    assert speedtest_last_run_value(device) is None
    assert speedtest_server_provider_value(device) is None


async def test_gateway_speedtest_partial_payload_never_mixes_uplink_end_to_end(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """End-to-end: partial speedtest-status keeps missing fields unknown."""
    network = _network_client_with_legacy(
        {
            "speedtest-status": {
                "xput_download": 610.2,
                "xput_upload": 95.4,
            },
            "uplink": {
                "xput_down": 300.0,
                "xput_up": 40.0,
                "speedtest_ping": 19,
                "speedtest_lastrun": 1700000000,
            },
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    last_run_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_last_run"
    )
    assert last_run_id is not None
    entity_registry.async_update_entity(last_run_id, disabled_by=None)
    await _reload_network_entry(hass, mock_config_entry, network)

    dl_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_download"
    )
    ul_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_upload"
    )
    ping_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_ping"
    )
    assert dl_id is not None
    assert ul_id is not None
    assert ping_id is not None

    assert hass.states.get(dl_id).state == "610.2"  # type: ignore[union-attr]
    assert hass.states.get(ul_id).state == "95.4"  # type: ignore[union-attr]
    assert hass.states.get(ping_id).state == STATE_UNKNOWN  # type: ignore[union-attr]
    assert hass.states.get(last_run_id).state == STATE_UNKNOWN  # type: ignore[union-attr]


def test_normalize_legacy_speedtest_uplink_fallback_when_status_absent() -> None:
    """Fall back atomically to legacy uplink only when speedtest-status is absent."""
    uplink_payload = {
        "xput_down": 420.5,
        "xput_up": 88.0,
        "speedtest_ping": 11,
        "speedtest_lastrun": 1734140400,
        # Subscriber/outer keys on uplink must never leak as server details.
        "provider": "Outer ISP",
        "city": "Outer City",
        "country": "Outer Country",
        "server": {"provider": "Ignored Uplink Server"},
    }
    for absent_status in ({}, None, "invalid"):
        legacy: dict[str, Any] = {"uplink": uplink_payload}
        if absent_status is not None or "speedtest-status" not in legacy:
            legacy["speedtest-status"] = absent_status
        result = normalize_legacy_speedtest(legacy)
        assert result == {
            "source": "uplink",
            "download_mbps": 420.5,
            "upload_mbps": 88.0,
            "ping_ms": 11.0,
            "last_run": 1734140400.0,
        }

    # Completely missing speedtest-status key also falls back cleanly.
    result_missing = normalize_legacy_speedtest({"uplink": uplink_payload})
    assert result_missing is not None
    assert result_missing["source"] == "uplink"
    assert "server" not in result_missing


async def test_gateway_speedtest_legacy_uplink_fallback_end_to_end(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """End-to-end: legacy uplink fallback populates metrics and last_run, not server."""
    network = _network_client_with_legacy(
        {
            "uplink": {
                "xput_down": 420.5,
                "xput_up": 88.0,
                "speedtest_ping": 11,
                "speedtest_lastrun": 1734140400,
            }
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    diag_keys = (
        "speedtest_last_run",
        "speedtest_server_provider",
        "speedtest_server_provider_url",
        "speedtest_server_city",
        "speedtest_server_country",
    )
    diag_ids: dict[str, str] = {}
    for key in diag_keys:
        eid = entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"default_{_GATEWAY_ID}_{key}"
        )
        assert eid is not None
        diag_ids[key] = eid
        entity_registry.async_update_entity(eid, disabled_by=None)

    await _reload_network_entry(hass, mock_config_entry, network)

    dl_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_download"
    )
    ul_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_upload"
    )
    ping_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_ping"
    )
    assert dl_id is not None
    assert ul_id is not None
    assert ping_id is not None

    assert hass.states.get(dl_id).state == "420.5"  # type: ignore[union-attr]
    assert hass.states.get(ul_id).state == "88.0"  # type: ignore[union-attr]
    assert hass.states.get(ping_id).state == "11.0"  # type: ignore[union-attr]
    assert (
        hass.states.get(diag_ids["speedtest_last_run"]).state  # type: ignore[union-attr]
        == "2024-12-14T01:40:00+00:00"
    )
    for key in diag_keys[1:]:
        assert hass.states.get(diag_ids[key]).state == STATE_UNKNOWN  # type: ignore[union-attr]


def test_normalize_legacy_speedtest_unrun_zero_stubs_vs_legitimate_zero_values() -> (
    None
):
    """Unrun all-zero stubs map to None; legitimate 0 values on real runs survive."""
    # Unrun speedtest-status with stale uplink must not report 0s or fall back.
    assert (
        normalize_legacy_speedtest(
            {
                "speedtest-status": {
                    "xput_download": 0,
                    "xput_upload": 0,
                    "latency": 0,
                    "rundate": 0,
                    "status_summary": 0,
                },
                "uplink": {
                    "xput_down": 250.0,
                    "xput_up": 50.0,
                    "speedtest_ping": 15,
                    "speedtest_lastrun": 1700000000,
                },
            }
        )
        is None
    )

    # Unrun legacy uplink with all zeros maps to None.
    assert (
        normalize_legacy_speedtest(
            {
                "uplink": {
                    "xput_down": 0,
                    "xput_up": 0,
                    "speedtest_ping": 0,
                    "speedtest_lastrun": 0,
                }
            }
        )
        is None
    )

    # Real UDM-Pro cleared/reset speedtest-status payload (floats 0.0 + rundate=0)
    assert (
        normalize_legacy_speedtest(
            {
                "speedtest-status": {
                    "xput_download": 0.0,
                    "xput_upload": 0.0,
                    "latency": 0,
                    "rundate": 0,
                    "status_download": 0,
                    "status_upload": 0,
                    "status_ping": 0,
                    "status_summary": 0,
                }
            }
        )
        is None
    )

    # Cleared/reset block with rundate=0 and 0.0 download/upload drops ping too
    assert (
        normalize_legacy_speedtest(
            {
                "speedtest-status": {
                    "xput_download": 0.0,
                    "xput_upload": 0.0,
                    "latency": 12,
                    "rundate": 0,
                    "status_summary": 0,
                }
            }
        )
        is None
    )

    # Valid run with real rundate > 0 preserves legitimate 0.0 throughput and 0 ms ping
    real_zero_run = normalize_legacy_speedtest(
        {
            "speedtest-status": {
                "xput_download": 0.0,
                "xput_upload": 0.0,
                "latency": 0,
                "rundate": 1734140400,
                "status_summary": 2,
            }
        }
    )
    assert real_zero_run == {
        "source": "speedtest_status",
        "download_mbps": 0.0,
        "upload_mbps": 0.0,
        "ping_ms": 0.0,
        "last_run": 1734140400.0,
    }

    # Valid run (positive rundate) preserves legitimate 0 upload and 0 ms ping!
    valid_zero = normalize_legacy_speedtest(
        {
            "speedtest-status": {
                "xput_download": 940.0,
                "xput_upload": 0,
                "latency": 0,
                "rundate": 1734140400,
            }
        }
    )
    assert valid_zero == {
        "source": "speedtest_status",
        "download_mbps": 940.0,
        "upload_mbps": 0.0,
        "ping_ms": 0.0,
        "last_run": 1734140400.0,
    }
    device = {"speedtest": valid_zero}
    assert speedtest_upload_value(device) == 0.0
    assert speedtest_ping_value(device) == 0.0


def test_normalize_legacy_speedtest_server_strict_sub_object_only() -> None:
    """Server details read strictly from speedtest-status['server'], not outer keys."""
    result = normalize_legacy_speedtest(
        {
            "geo_info": {
                "WAN": {
                    "isp_name": "Subscriber Fiber",
                    "city": "Subscriber City",
                    "country_name": "Subscriber Land",
                }
            },
            "speedtest-status": {
                "xput_download": 500.0,
                "xput_upload": 100.0,
                "latency": 9,
                "rundate": 1734140400,
                # Outer subscriber-side / non-server keys that MUST be ignored:
                "provider": "Subscriber ISP",
                "provider_url": "https://subscriber.example",
                "city": "Subscriber Town",
                "country": "Subscriber Country",
                "server_desc": "Legacy Desc",
                # Partial server sub-object: only provider and city present.
                "server": {
                    "provider": "Test Host Co",
                    "city": "Frankfurt",
                    "provider_url": "   ",
                    "country": 123,
                },
            },
        }
    )

    assert result is not None
    assert result["server"] == {
        "provider": "Test Host Co",
        "city": "Frankfurt",
    }
    device = {"speedtest": result}
    assert speedtest_server_provider_value(device) == "Test Host Co"
    assert speedtest_server_provider_url_value(device) is None
    assert speedtest_server_city_value(device) == "Frankfurt"
    assert speedtest_server_country_value(device) is None

    # Non-mapping server sub-object is ignored even when outer fields exist.
    no_server = normalize_legacy_speedtest(
        {
            "speedtest-status": {
                "xput_download": 500.0,
                "provider": "Outer Provider",
                "city": "Outer City",
                "country": "Outer Country",
                "provider_url": "outer.example",
                "server": "not-a-dict",
            }
        }
    )
    assert no_server == {"source": "speedtest_status", "download_mbps": 500.0}
    assert speedtest_server_provider_value({"speedtest": no_server}) is None

    # Server-only speedtest-status preserves server without borrowing uplink metrics.
    server_only = normalize_legacy_speedtest(
        {
            "speedtest-status": {
                "xput_download": 0,
                "rundate": 0,
                "server": {"provider": "Only Server"},
            },
            "uplink": {"xput_down": 200.0, "speedtest_lastrun": 1700000000},
        }
    )
    assert server_only == {
        "source": "speedtest_status",
        "server": {"provider": "Only Server"},
    }


def test_normalize_legacy_speedtest_defensive_hardening_and_edge_cases() -> None:
    """Malformed types, NaN/Inf, bools, ms/ISO/huge epochs, and long text are safe."""
    long_provider = "P" * 256
    long_url = "https://example.test/" + "a" * 250
    max_city = "C" * 255
    result = normalize_legacy_speedtest(
        {
            "speedtest-status": {
                "xput_download": " 812.5 ",
                "xput_upload": True,  # bool rejected
                "latency": "14.5",
                "rundate": 1734140400000,  # millisecond epoch -> seconds
                "server": {
                    "provider": long_provider,
                    "provider_url": long_url,
                    "city": max_city,
                },
            }
        }
    )
    assert result is not None
    assert result["download_mbps"] == 812.5
    assert "upload_mbps" not in result
    assert result["ping_ms"] == 14.5
    assert result["last_run"] == 1734140400.0
    # Overlong (> 255 chars) strings are rejected (None), not silently truncated.
    assert result["server"] == {"city": max_city}

    # ISO-8601 timestamp string and stringified numeric epoch both work.
    iso_result = normalize_legacy_speedtest(
        {
            "speedtest-status": {
                "rundate": "2024-12-14T01:40:00Z",
                "xput_download": float("nan"),
                "xput_upload": float("inf"),
                "latency": -5,
            }
        }
    )
    assert iso_result == {
        "source": "speedtest_status",
        "last_run": 1734140400.0,
    }

    # Numeric string timestamp and invalid/huge/bool/empty values rejected cleanly.
    str_ts = normalize_legacy_speedtest({"speedtest-status": {"rundate": "1734140400"}})
    assert str_ts == {"source": "speedtest_status", "last_run": 1734140400.0}

    assert (
        normalize_legacy_speedtest(
            {
                "speedtest-status": {
                    "xput_download": "",
                    "xput_upload": "not-a-number",
                    "latency": ["bad"],
                    "rundate": 1e20,
                }
            }
        )
        is None
    )
    assert (
        normalize_legacy_speedtest(
            {
                "speedtest-status": {
                    "rundate": True,
                    "xput_download": -10,
                }
            }
        )
        is None
    )
    assert (
        normalize_legacy_speedtest(
            {
                "speedtest-status": {
                    "rundate": "",
                }
            }
        )
        is None
    )
    assert (
        normalize_legacy_speedtest(
            {
                "speedtest-status": {
                    "rundate": "not-a-timestamp",
                }
            }
        )
        is None
    )
    assert (
        normalize_legacy_speedtest(
            {
                "speedtest-status": {
                    "rundate": {"bad": 1},
                }
            }
        )
        is None
    )
    assert normalize_legacy_speedtest({}) is None

    # Accessors tolerate absent/non-mapping speedtest, naive/aware datetimes, bad ts.
    assert speedtest_download_value({}) is None
    assert speedtest_download_value({"speedtest": "bad"}) is None
    assert speedtest_upload_value({}) is None
    assert speedtest_ping_value({}) is None
    assert speedtest_last_run_value({}) is None
    assert speedtest_last_run_value({"speedtest": {"last_run": "bad"}}) is None
    naive = datetime(2024, 12, 14, 1, 40, 0)  # noqa: DTZ001
    assert speedtest_last_run_value({"speedtest": {"last_run": naive}}) == datetime(
        2024, 12, 14, 1, 40, 0, tzinfo=UTC
    )
    aware = datetime(2024, 12, 14, 1, 40, 0, tzinfo=UTC)
    assert speedtest_last_run_value({"speedtest": {"last_run": aware}}) == aware
    assert speedtest_server_provider_value({}) is None
    assert speedtest_server_provider_value({"speedtest": {"server": "bad"}}) is None


async def test_gateway_speedtest_absent_payload_and_transient_legacy_reuse(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Absent speedtest is unknown; transient legacy failure reuses last good run."""
    network = _network_client_with_legacy({"wan1": {"ifname": "eth8", "up": True}})
    await _setup_network_entry(hass, mock_config_entry, network)

    ids: dict[str, str] = {}
    for key in _SPEEDTEST_KEYS:
        eid = entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"default_{_GATEWAY_ID}_{key}"
        )
        assert eid is not None
        ids[key] = eid
        reg = entity_registry.async_get(eid)
        if reg is not None and reg.disabled_by is not None:
            entity_registry.async_update_entity(eid, disabled_by=None)

    await _reload_network_entry(hass, mock_config_entry, network)

    # All 8 sensors exist and report unknown when no speedtest payload is present.
    for key in _SPEEDTEST_KEYS:
        assert hass.states.get(ids[key]).state == STATE_UNKNOWN  # type: ignore[union-attr]

    # Controller reports a completed speedtest on the next poll.
    network.devices.get_legacy_site_devices.return_value = [
        {
            "mac": _GATEWAY_MAC,
            "wan1": {"ifname": "eth8", "up": True},
            "speedtest-status": {
                "xput_download": 800.0,
                "xput_upload": 90.0,
                "latency": 6,
                "rundate": 1734140400,
                "server": {
                    "provider": "FiberTest",
                    "provider_url": "speed.fibertest.example",
                    "city": "Sydney",
                    "country": "Australia",
                },
            },
        }
    ]
    device_coord = mock_config_entry.runtime_data.coordinator.device_coordinator
    await device_coord.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(ids["speedtest_download"]).state == "800.0"  # type: ignore[union-attr]
    assert hass.states.get(ids["speedtest_upload"]).state == "90.0"  # type: ignore[union-attr]
    assert hass.states.get(ids["speedtest_ping"]).state == "6.0"  # type: ignore[union-attr]
    assert hass.states.get(ids["speedtest_server_city"]).state == "Sydney"  # type: ignore[union-attr]

    # Transient legacy fetch failure reuses previous speedtest up to the reuse limit.
    network.devices.get_legacy_site_devices.side_effect = UniFiConnectionError(
        "transient legacy error"
    )
    for _ in range(MAX_STATS_REUSE_POLLS):
        await device_coord.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(ids["speedtest_download"]).state == "800.0"  # type: ignore[union-attr]

    # Exceeding the reuse bound drops the stale speedtest cleanly to unknown.
    await device_coord.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(ids["speedtest_download"]).state == STATE_UNKNOWN  # type: ignore[union-attr]


# --- Slice 2: v2 per-WAN normalization, strict attribution & restore validation ---


def test_normalize_speedtest_interface_strips_prefix_and_bounds() -> None:
    """Strip optional if! prefix, lowercase, and reject blank/malformed/overlong."""
    assert normalize_speedtest_interface("if!eth8") == "eth8"
    assert normalize_speedtest_interface("IF!ETH9 ") == "eth9"
    assert normalize_speedtest_interface(" ppp0 ") == "ppp0"
    assert normalize_speedtest_interface("if!") is None
    assert normalize_speedtest_interface("   ") is None
    assert normalize_speedtest_interface(None) is None
    assert normalize_speedtest_interface(123) is None
    assert normalize_speedtest_interface("a" * 256) is None


def test_normalize_v2_speedtest_records_selects_newest_per_wan() -> None:
    """Normalize SpeedtestResult models by wan_networkgroup, interface, or sole WAN."""
    legacy_dual = {
        "wan1": {"ifname": "eth8", "up": True},
        "wan2": {"ifname": "eth9", "up": True},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
    }
    records = [
        # Older WAN1 record
        SpeedtestResult(
            wan_networkgroup="WAN",
            interface_name="eth8",
            download_mbps=400.0,
            upload_mbps=40.0,
            latency_ms=5.0,
            timestamp=datetime(2026, 12, 14, 0, 0, tzinfo=UTC),
        ),
        # Newer WAN1 record (should win over older)
        SpeedtestResult(
            wan_networkgroup="WAN",
            interface_name="if!eth8",
            download_mbps=508.0,
            upload_mbps=46.0,
            latency_ms=2.0,
            timestamp=datetime(2026, 12, 14, 1, 0, tzinfo=UTC),
        ),
        # WAN2 identified strictly via interface_name (no wan_networkgroup)
        SpeedtestResult(
            interface_name="eth9",
            download_mbps=120.5,
            upload_mbps=25.0,
            latency_ms=11.0,
            timestamp=datetime(2026, 12, 14, 1, 30, tzinfo=UTC),
            server={"provider": "BackupHost", "city": "Dublin"},
        ),
        # Multi-WAN record without wan_networkgroup/interface -> ignored.
        # Even if requested_wan is present in extra fields, NEVER trust it.
        SpeedtestResult.model_validate(
            {
                "download_mbps": 999.0,
                "upload_mbps": 999.0,
                "latency_ms": 1.0,
                "timestamp": 1797210000000,
                "requested_wan": "WAN2",
            }
        ),
        # Unrun zero stub -> ignored
        SpeedtestResult(
            wan_networkgroup="WAN2",
            download_mbps=0.0,
            upload_mbps=0.0,
            latency_ms=0.0,
            timestamp=None,
        ),
    ]

    normalized = normalize_v2_speedtest_records(records, legacy_device=legacy_dual)
    assert set(normalized) == {"WAN1", "WAN2"}
    assert normalized["WAN1"] == {
        "source": "v2_history",
        "download_mbps": 508.0,
        "upload_mbps": 46.0,
        "ping_ms": 2.0,
        "last_run": datetime(2026, 12, 14, 1, 0, tzinfo=UTC).timestamp(),
        "source_interface": "if!eth8",
        "attributed_by": "v2_history",
    }
    assert normalized["WAN2"] == {
        "source": "v2_history",
        "download_mbps": 120.5,
        "upload_mbps": 25.0,
        "ping_ms": 11.0,
        "last_run": datetime(2026, 12, 14, 1, 30, tzinfo=UTC).timestamp(),
        "source_interface": "eth9",
        "attributed_by": "v2_interface",
        "server": {"provider": "BackupHost", "city": "Dublin"},
        "server_last_run": datetime(2026, 12, 14, 1, 30, tzinfo=UTC).timestamp(),
        "server_attributed_by": "v2_interface",
    }

    # Single-WAN gateway attributes an unlabeled v2 record to the sole WAN.
    single_legacy = {
        "wan1": {"ifname": "eth8", "up": True},
        "last_wan_status": {"WAN": "online"},
    }
    single_norm = normalize_v2_speedtest_records(
        [
            {
                "download_mbps": 300.0,
                "upload_mbps": 50.0,
                "latency_ms": 9.0,
                "timestamp": 1734140400000,
            },
            "not-a-record",
        ],
        legacy_device=single_legacy,
    )
    assert single_norm["WAN1"]["attributed_by"] == "single_wan"
    assert single_norm["WAN1"]["download_mbps"] == 300.0


def test_reconcile_gateway_speedtest_strict_attribution_and_monotonic_latching() -> (
    None
):
    """Enforce evidence-based attribution, strict server isolation, and monotonicity."""
    dual_legacy = {
        "wan1": {"ifname": "eth8", "up": True, "ip": "198.51.100.1"},
        "wan2": {"ifname": "eth9", "up": True, "ip": "203.0.113.2"},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "last_wan_interfaces": {
            "WAN": {"ip": "198.51.100.1", "alive": True},
            "WAN2": {"ip": "203.0.113.2", "alive": True},
        },
        "speedtest-status": {
            "xput_download": 500.0,
            "xput_upload": 50.0,
            "latency": 8,
            "rundate": 1734140400,
            "requested_wan": "WAN2",  # MUST NEVER be trusted!
            "server": {
                "provider": "AmbiguousServer",
                "provider_url": "speed.ambiguous.test",
                "city": "Paris",
                "country": "France",
            },
        },
    }

    # 1. Multi-WAN with v2 available=True and NO source_interface:
    #    speedtest-status MUST NOT attribute to WAN1 or WAN2 (throughput or server),
    #    nor leak unattributed status onto gateway-wide sensors.
    gw_v2_on, by_wan_v2_on = reconcile_gateway_speedtest(
        dual_legacy,
        v2_records=[],
        v2_available=True,
        active_wan_id="WAN1",
    )
    assert by_wan_v2_on == {}
    assert gw_v2_on is None

    # 2. Multi-WAN with v2 available=False and NO source_interface:
    #    Active WAN (WAN1) gets throughput via active_wan_fallback; NEVER server!
    #    WAN2 gets nothing (requested_wan ignored!).
    gw_v2_off, by_wan_v2_off = reconcile_gateway_speedtest(
        dual_legacy,
        v2_records=None,
        v2_available=False,
        active_wan_id="WAN1",
    )
    assert set(by_wan_v2_off) == {"WAN1"}
    assert by_wan_v2_off["WAN1"]["attributed_by"] == "active_wan_fallback"
    assert by_wan_v2_off["WAN1"]["download_mbps"] == 500.0
    assert "server" not in by_wan_v2_off["WAN1"]
    assert gw_v2_off is not None
    assert gw_v2_off["download_mbps"] == 500.0
    assert "server" not in gw_v2_off

    # 3. Explicit source_interface='if!eth8' attributes throughput & server to WAN1;
    #    combining with newer v2 keeps both v2 throughput and verified WAN1 server.
    dual_with_iface = copy.deepcopy(dual_legacy)
    dual_with_iface["speedtest-status"]["source_interface"] = "if!eth8"
    v2_both = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            interface_name="eth8",
            download_mbps=508.0,
            upload_mbps=46.0,
            latency_ms=2.0,
            timestamp=datetime.fromtimestamp(1734140400.4, tz=UTC),
        ),
        SpeedtestResult(
            wan_networkgroup="WAN2",
            interface_name="eth9",
            download_mbps=110.0,
            upload_mbps=20.0,
            latency_ms=15.0,
            timestamp=datetime.fromtimestamp(1734140500.0, tz=UTC),
        ),
    ]
    gw_combined, by_wan_combined = reconcile_gateway_speedtest(
        dual_with_iface,
        v2_records=v2_both,
        v2_available=True,
        active_wan_id="WAN1",
    )
    assert set(by_wan_combined) == {"WAN1", "WAN2"}
    assert by_wan_combined["WAN1"]["download_mbps"] == 508.0
    assert by_wan_combined["WAN1"]["attributed_by"] == "v2_history"
    assert by_wan_combined["WAN1"]["server"]["provider"] == "AmbiguousServer"
    assert by_wan_combined["WAN1"]["server_attributed_by"] == "source_interface"
    assert by_wan_combined["WAN2"]["download_mbps"] == 110.0
    assert "server" not in by_wan_combined["WAN2"]
    assert gw_combined is not None
    assert gw_combined["download_mbps"] == 508.0
    assert gw_combined["server"]["provider"] == "AmbiguousServer"

    # 4. Monotonic protection: older runs never overwrite newer throughput or server.
    older_legacy = copy.deepcopy(dual_with_iface)
    older_legacy["speedtest-status"]["xput_download"] = 100.0
    older_legacy["speedtest-status"]["rundate"] = 1734100000
    older_legacy["speedtest-status"]["server"]["provider"] = "StaleOlderServer"
    older_v2 = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            download_mbps=200.0,
            upload_mbps=20.0,
            latency_ms=99.0,
            timestamp=datetime.fromtimestamp(1734100000.0, tz=UTC),
        )
    ]
    gw_mono, by_wan_mono = reconcile_gateway_speedtest(
        older_legacy,
        v2_records=older_v2,
        v2_available=True,
        active_wan_id="WAN1",
        previous_by_wan=by_wan_combined,
        previous_gateway=gw_combined,
    )
    assert by_wan_mono["WAN1"]["download_mbps"] == 508.0
    assert by_wan_mono["WAN1"]["server"]["provider"] == "AmbiguousServer"
    assert by_wan_mono["WAN2"]["download_mbps"] == 110.0
    assert gw_mono is not None
    assert gw_mono["download_mbps"] == 508.0

    # 5. Failover to WAN2 switches gateway-wide sensors to WAN2 (no WAN1 server leak).
    cleared_legacy = copy.deepcopy(dual_with_iface)
    cleared_legacy["speedtest-status"] = {
        "xput_download": 0.0,
        "xput_upload": 0.0,
        "latency": 0,
        "rundate": 0,
    }
    gw_failover, by_wan_failover = reconcile_gateway_speedtest(
        cleared_legacy,
        v2_records=[],
        v2_available=True,
        active_wan_id="WAN2",
        previous_by_wan=by_wan_mono,
        previous_gateway=gw_mono,
    )
    assert gw_failover is not None
    assert gw_failover["download_mbps"] == 110.0
    assert "server" not in gw_failover
    assert by_wan_failover["WAN1"]["download_mbps"] == 508.0

    # 6. Per-WAN accessors read normalized records cleanly.
    device = {"speedtest": gw_combined, "speedtest_by_wan": by_wan_combined}
    assert wan_speedtest_record(device, "wan") == by_wan_combined["WAN1"]
    assert wan_speedtest_record(device, "wan2") == by_wan_combined["WAN2"]
    assert wan_speedtest_record(device, "invalid") is None
    assert wan_speedtest_value(device, "wan", "download_mbps") == 508.0
    assert (
        wan_speedtest_value(device, "wan", "provider", is_server_field=True)
        == "AmbiguousServer"
    )
    assert wan_speedtest_value(device, "wan2", "provider", is_server_field=True) is None
    assert wan_speedtest_attribution(device, "wan") == ("v2_history", 1734140400.4)
    assert wan_speedtest_attribution(device, "wan", is_server_field=True) == (
        "source_interface",
        1734140400.0,
    )


def test_validate_restored_speedtest_state_schema_and_attribution_guards() -> None:
    """Accept valid v2 restored state; reject old schema and unsafe attributions."""
    ts_iso = "2026-12-14T01:00:00+00:00"
    ts_epoch = datetime(2026, 12, 14, 1, 0, tzinfo=UTC).timestamp()

    # Valid v2 throughput restore from SensorExtraStoredData
    valid_dl = validate_restored_speedtest_state(
        "508.0",
        508.0,
        {
            "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
            "attributed_by": "v2_history",
            "last_run": ts_iso,
        },
        field="download_mbps",
    )
    assert valid_dl == (508.0, "v2_history", ts_epoch)

    # Valid v2 timestamp restore from string state fallback
    valid_ts = validate_restored_speedtest_state(
        ts_iso,
        None,
        {
            "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
            "attributed_by": "source_interface",
        },
        field="last_run",
    )
    assert valid_ts == (
        datetime(2026, 12, 14, 1, 0, tzinfo=UTC),
        "source_interface",
        ts_epoch,
    )

    # Valid v2 server restore from source_interface
    valid_srv = validate_restored_speedtest_state(
        "Exascale",
        "Exascale",
        {
            "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
            "attributed_by": "source_interface",
            "last_run": ts_iso,
        },
        field="provider",
        is_server_field=True,
    )
    assert valid_srv == ("Exascale", "source_interface", ts_epoch)

    # Reject missing / old / bool / string schema versions
    for bad_version in (None, 1, 3, True, "2"):
        assert (
            validate_restored_speedtest_state(
                "508.0",
                508.0,
                {"attribution_version": bad_version, "attributed_by": "v2_history"},
                field="download_mbps",
            )
            is None
        )

    # Reject requested_wan and unknown attributions
    for bad_attr in (None, "", "requested_wan", "guessed"):
        assert (
            validate_restored_speedtest_state(
                "508.0",
                508.0,
                {
                    "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                    "attributed_by": bad_attr,
                },
                field="download_mbps",
            )
            is None
        )

    # Reject active_wan_fallback on server metadata sensors!
    assert (
        validate_restored_speedtest_state(
            "Exascale",
            "Exascale",
            {
                "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                "attributed_by": "active_wan_fallback",
            },
            field="provider",
            is_server_field=True,
        )
        is None
    )

    # Reject unknown/unavailable/malformed values
    assert (
        validate_restored_speedtest_state(
            STATE_UNKNOWN,
            None,
            {
                "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                "attributed_by": "v2_history",
            },
            field="download_mbps",
        )
        is None
    )
    assert (
        validate_restored_speedtest_state(
            "-5.0",
            -5.0,
            {
                "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                "attributed_by": "v2_history",
            },
            field="download_mbps",
        )
        is None
    )


# --- Slice 3: DeviceCoordinator v2 polling, capability latching & failover ---


async def test_udm_pro_cleared_status_uses_v2_history_and_rides_out_transient(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Cleared UDM-Pro status reads v2 history and rides out transient errors."""
    t1 = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)
    network = _network_client_with_legacy(
        {
            "uplink": {"ip": "198.51.100.10", "name": "eth8", "up": True},
            "wan1": {"ifname": "eth8", "ip": "198.51.100.10", "up": True},
            "last_wan_status": {"WAN": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.10", "alive": True},
            },
            "speedtest-status": {
                "xput_download": 0.0,
                "xput_upload": 0.0,
                "latency": 0,
                "rundate": 0,
                "status_summary": 0,
            },
        }
    )
    network.speedtest.get_history.return_value = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            interface_name="eth8",
            download_mbps=508.0,
            upload_mbps=46.0,
            latency_ms=2.0,
            timestamp=t1,
        )
    ]
    await _setup_network_entry(hass, mock_config_entry, network)

    device_coord = mock_config_entry.runtime_data.coordinator.device_coordinator
    assert device_coord.v2_speedtest_supported is True

    dl_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_download"
    )
    ul_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_upload"
    )
    ping_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_ping"
    )
    assert dl_id is not None
    assert ul_id is not None
    assert ping_id is not None

    assert hass.states.get(dl_id).state == "508.0"  # type: ignore[union-attr]
    assert hass.states.get(ul_id).state == "46.0"  # type: ignore[union-attr]
    assert hass.states.get(ping_id).state == "2.0"  # type: ignore[union-attr]

    # Transient v2 error must NOT latch unsupported and must preserve latched result.
    network.speedtest.get_history.side_effect = UniFiConnectionError("transient v2")
    await device_coord.async_refresh()
    await hass.async_block_till_done()
    assert device_coord.v2_speedtest_supported is True
    assert hass.states.get(dl_id).state == "508.0"  # type: ignore[union-attr]

    # Recovery on next poll updates to newer v2 result.
    network.speedtest.get_history.side_effect = None
    network.speedtest.get_history.return_value = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            interface_name="eth8",
            download_mbps=612.5,
            upload_mbps=55.0,
            latency_ms=3.0,
            timestamp=t2,
        )
    ]
    await device_coord.async_refresh()
    await hass.async_block_till_done()
    assert device_coord.v2_speedtest_supported is True
    assert hass.states.get(dl_id).state == "612.5"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "error",
    [
        UniFiNotFoundError("not found"),
        UniFiUnsupportedError("method not allowed"),
        UniFiResponseError("method not allowed", status_code=405),
    ],
)
async def test_v2_speedtest_404_405_latches_unsupported_without_log_spam(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
    *,
    error: Exception,
    enable_custom_integrations: None,
) -> None:
    """HTTP 404/405 latches v2_speedtest_supported=False once with zero log spam."""
    network = _network_client_with_legacy(
        {
            "wan1": {"ifname": "eth8", "up": True},
            "last_wan_status": {"WAN": "online"},
            "speedtest-status": {
                "xput_download": 750.0,
                "xput_upload": 80.0,
                "latency": 6,
                "rundate": 1734140400,
            },
        }
    )
    network.speedtest.get_history.side_effect = error

    with caplog.at_level(logging.INFO, logger="custom_components.unifi_insights"):
        await _setup_network_entry(hass, mock_config_entry, network)
        device_coord = mock_config_entry.runtime_data.coordinator.device_coordinator
        assert device_coord.v2_speedtest_supported is False
        assert network.speedtest.get_history.call_count == 1

        # Subsequent refreshes must NOT call get_history again or log again.
        await device_coord.async_refresh()
        await device_coord.async_refresh()
        await hass.async_block_till_done()

    assert device_coord.v2_speedtest_supported is False
    assert network.speedtest.get_history.call_count == 1
    info_msgs = [
        rec.message
        for rec in caplog.records
        if rec.levelno == logging.INFO and "v2 speedtest" in rec.message.lower()
    ]
    assert len(info_msgs) == 1

    dl_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_download"
    )
    assert dl_id is not None
    assert hass.states.get(dl_id).state == "750.0"  # type: ignore[union-attr]


async def test_gateway_speedtest_mid_run_rewrite_latches_and_failover_tracks_active_wan(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Gateway sensors survive mid-run zero rewrites and follow Active WAN failover."""
    t1 = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 14, 1, 5, tzinfo=UTC)
    dual_wan1_active = {
        "uplink": {"ip": "198.51.100.10", "name": "eth8", "up": True},
        "wan1": {"ifname": "eth8", "ip": "198.51.100.10", "up": True},
        "wan2": {"ifname": "eth9", "ip": "203.0.113.20", "up": True},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "last_wan_interfaces": {
            "WAN": {"ip": "198.51.100.10", "alive": True},
            "WAN2": {"ip": "203.0.113.20", "alive": True},
        },
        "speedtest-status": {
            "xput_download": 508.0,
            "xput_upload": 46.0,
            "latency": 2,
            "rundate": int(t1.timestamp()),
            "source_interface": "if!eth8",
            "server": {"provider": "Exascale", "city": "London"},
        },
    }
    network = _network_client_with_legacy(dual_wan1_active)
    network.speedtest.get_history.return_value = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            interface_name="eth8",
            download_mbps=508.0,
            upload_mbps=46.0,
            latency_ms=2.0,
            timestamp=t1,
        ),
        SpeedtestResult(
            wan_networkgroup="WAN2",
            interface_name="eth9",
            download_mbps=120.0,
            upload_mbps=30.0,
            latency_ms=14.0,
            timestamp=t2,
        ),
    ]
    await _setup_network_entry(hass, mock_config_entry, network)

    srv_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_server_provider"
    )
    assert srv_id is not None
    entity_registry.async_update_entity(srv_id, disabled_by=None)
    await _reload_network_entry(hass, mock_config_entry, network)

    dl_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_download"
    )
    assert dl_id is not None
    assert hass.states.get(dl_id).state == "508.0"  # type: ignore[union-attr]
    assert hass.states.get(srv_id).state == "Exascale"  # type: ignore[union-attr]

    # Mid-run gateway rewrite clears speedtest-status to zeros and v2 returns empty.
    cleared = copy.deepcopy(dual_wan1_active)
    cleared["speedtest-status"] = {
        "xput_download": 0.0,
        "xput_upload": 0.0,
        "latency": 0,
        "rundate": 0,
    }
    network.devices.get_legacy_site_devices.return_value = [
        {"mac": _GATEWAY_MAC, **cleared}
    ]
    network.speedtest.get_history.return_value = []
    device_coord = mock_config_entry.runtime_data.coordinator.device_coordinator
    await device_coord.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(dl_id).state == "508.0"  # type: ignore[union-attr]
    assert hass.states.get(srv_id).state == "Exascale"  # type: ignore[union-attr]

    # Failover to WAN2: gateway-wide tracks WAN2 immediately (no WAN1 server).
    failover = copy.deepcopy(cleared)
    failover["uplink"] = {"ip": "203.0.113.20", "name": "eth9", "up": True}
    network.devices.get_legacy_site_devices.return_value = [
        {"mac": _GATEWAY_MAC, **failover}
    ]
    await device_coord.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(dl_id).state == "120.0"  # type: ignore[union-attr]
    assert hass.states.get(srv_id).state == STATE_UNKNOWN  # type: ignore[union-attr]


# --- Slice 4: Multi-WAN per-WAN speedtest sensors & RestoreSensor persistence ---


async def test_single_wan_gateway_omits_per_wan_speedtest_sensors(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Single-WAN gateways must never create per-WAN speedtest or server sensors."""
    network = _network_client_with_legacy(
        {
            "uplink": {"ip": "198.51.100.10", "name": "eth8", "up": True},
            "wan1": {"ifname": "eth8", "ip": "198.51.100.10", "up": True},
            "last_wan_status": {"WAN": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.10", "alive": True},
            },
        }
    )
    await _setup_network_entry(hass, mock_config_entry, network)

    for key in _PER_WAN_SPEEDTEST_KEYS:
        assert (
            entity_registry.async_get_entity_id(
                "sensor", DOMAIN, f"default_{_GATEWAY_ID}_{key}_wan"
            )
            is None
        )


async def test_multi_wan_per_wan_speedtest_and_server_sensors_end_to_end(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Multi-WAN gateways create isolated per-WAN speedtest and server sensors."""
    t1 = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 14, 1, 15, tzinfo=UTC)
    network = _network_client_with_legacy(
        {
            "uplink": {"ip": "198.51.100.10", "name": "eth8", "up": True},
            "wan1": {"ifname": "eth8", "ip": "198.51.100.10", "up": True},
            "wan2": {"ifname": "eth9", "ip": "203.0.113.20", "up": True},
            "last_wan_status": {"WAN": "online", "WAN2": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.10", "alive": True},
                "WAN2": {"ip": "203.0.113.20", "alive": True},
            },
            "speedtest-status": {
                "xput_download": 508.0,
                "xput_upload": 46.0,
                "latency": 2,
                "rundate": int(t1.timestamp()),
                "source_interface": "if!eth8",
                "server": {
                    "provider": "Exascale",
                    "provider_url": "speedtest.exascale.co.uk",
                    "city": "London",
                    "country": "United Kingdom",
                },
            },
        }
    )
    network.speedtest.get_history.return_value = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            interface_name="eth8",
            download_mbps=508.0,
            upload_mbps=46.0,
            latency_ms=2.0,
            timestamp=t1,
        ),
        SpeedtestResult(
            wan_networkgroup="WAN2",
            interface_name="eth9",
            download_mbps=120.0,
            upload_mbps=30.0,
            latency_ms=14.0,
            timestamp=t2,
        ),
    ]
    await _setup_network_entry(hass, mock_config_entry, network)

    # Verify enabled-by-default primary sensors and disabled-by-default diagnostics.
    ids: dict[tuple[str, str], str] = {}
    for wan_key in ("wan", "wan2"):
        for key in _PER_WAN_SPEEDTEST_PRIMARY_KEYS:
            eid = entity_registry.async_get_entity_id(
                "sensor", DOMAIN, f"default_{_GATEWAY_ID}_{key}_{wan_key}"
            )
            assert eid is not None
            reg = entity_registry.async_get(eid)
            assert reg is not None
            assert reg.disabled_by is None
            assert reg.entity_category is None
            ids[(wan_key, key)] = eid

        for key in _PER_WAN_SPEEDTEST_DIAGNOSTIC_KEYS:
            eid = entity_registry.async_get_entity_id(
                "sensor", DOMAIN, f"default_{_GATEWAY_ID}_{key}_{wan_key}"
            )
            assert eid is not None
            reg = entity_registry.async_get(eid)
            assert reg is not None
            assert reg.entity_category is EntityCategory.DIAGNOSTIC
            assert reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION
            ids[(wan_key, key)] = eid
            entity_registry.async_update_entity(eid, disabled_by=None)

    await _reload_network_entry(hass, mock_config_entry, network)

    # WAN1 primary metrics + attribution metadata
    w1_dl = hass.states.get(ids[("wan", "wan_speedtest_download")])
    w1_ul = hass.states.get(ids[("wan", "wan_speedtest_upload")])
    w1_ping = hass.states.get(ids[("wan", "wan_speedtest_ping")])
    w1_last = hass.states.get(ids[("wan", "wan_speedtest_last_run")])
    assert w1_dl is not None
    assert w1_ul is not None
    assert w1_ping is not None
    assert w1_last is not None
    assert w1_dl.state == "508.0"
    assert w1_dl.attributes["attribution_version"] == SPEEDTEST_ATTRIBUTION_VERSION
    assert w1_dl.attributes["attributed_by"] == "v2_history"
    assert w1_dl.attributes["restored"] is False
    assert w1_dl.attributes["unit_of_measurement"] == UnitOfDataRate.MEGABITS_PER_SECOND
    assert w1_dl.attributes["device_class"] == SensorDeviceClass.DATA_RATE
    assert w1_dl.attributes["state_class"] == SensorStateClass.MEASUREMENT
    assert w1_ul.state == "46.0"
    assert w1_ping.state == "2.0"
    assert w1_ping.attributes["unit_of_measurement"] == UnitOfTime.MILLISECONDS
    assert w1_last.state == t1.isoformat()
    assert w1_last.attributes["device_class"] == SensorDeviceClass.TIMESTAMP

    # WAN1 server sensors populated via explicit source_interface match
    w1_srv = hass.states.get(ids[("wan", "wan_speedtest_server_provider")])
    assert w1_srv is not None
    assert w1_srv.state == "Exascale"
    assert w1_srv.attributes["attribution_version"] == SPEEDTEST_ATTRIBUTION_VERSION
    assert w1_srv.attributes["attributed_by"] == "source_interface"
    assert w1_srv.attributes["restored"] is False
    assert (
        hass.states.get(ids[("wan", "wan_speedtest_server_provider_url")]).state  # type: ignore[union-attr]
        == "speedtest.exascale.co.uk"
    )
    assert (
        hass.states.get(ids[("wan", "wan_speedtest_server_city")]).state == "London"  # type: ignore[union-attr]
    )
    assert (
        hass.states.get(ids[("wan", "wan_speedtest_server_country")]).state  # type: ignore[union-attr]
        == "United Kingdom"
    )

    # WAN2 has its own v2 throughput and NEVER borrows WAN1's server metadata
    assert (
        hass.states.get(ids[("wan2", "wan_speedtest_download")]).state == "120.0"  # type: ignore[union-attr]
    )
    assert (
        hass.states.get(ids[("wan2", "wan_speedtest_upload")]).state == "30.0"  # type: ignore[union-attr]
    )
    assert (
        hass.states.get(ids[("wan2", "wan_speedtest_ping")]).state == "14.0"  # type: ignore[union-attr]
    )
    assert (
        hass.states.get(ids[("wan2", "wan_speedtest_last_run")]).state  # type: ignore[union-attr]
        == t2.isoformat()
    )
    for srv_key in (
        "wan_speedtest_server_provider",
        "wan_speedtest_server_provider_url",
        "wan_speedtest_server_city",
        "wan_speedtest_server_country",
    ):
        srv_state = hass.states.get(ids[("wan2", srv_key)])
        assert srv_state is not None
        assert srv_state.state == STATE_UNKNOWN
        assert "attributed_by" not in srv_state.attributes


async def test_per_wan_speedtest_restore_sensor_across_restarts_and_schema_guard(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """RestoreSensor recovers verified v2 per-WAN state and rejects unverified/old."""
    t_saved = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    t_older = datetime(2026, 12, 14, 0, 30, tzinfo=UTC)
    t_newer = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)
    cleared_dual_legacy = {
        "uplink": {"ip": "198.51.100.10", "name": "eth8", "up": True},
        "wan1": {"ifname": "eth8", "ip": "198.51.100.10", "up": True},
        "wan2": {"ifname": "eth9", "ip": "203.0.113.20", "up": True},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "last_wan_interfaces": {
            "WAN": {"ip": "198.51.100.10", "alive": True},
            "WAN2": {"ip": "203.0.113.20", "alive": True},
        },
        "speedtest-status": {
            "xput_download": 0.0,
            "xput_upload": 0.0,
            "latency": 0,
            "rundate": 0,
        },
    }
    network = _network_client_with_legacy(cleared_dual_legacy)
    network.speedtest.get_history.return_value = []
    await _setup_network_entry(hass, mock_config_entry, network)

    # Enable diagnostic sensors so we can test restoring last_run and server provider.
    w1_dl_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_speedtest_download_wan"
    )
    w1_last_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_speedtest_last_run_wan"
    )
    w1_srv_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_speedtest_server_provider_wan"
    )
    w2_dl_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_speedtest_download_wan2"
    )
    w2_ul_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_speedtest_upload_wan2"
    )
    w2_srv_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_speedtest_server_provider_wan2"
    )
    assert all(
        eid is not None
        for eid in (w1_dl_id, w1_last_id, w1_srv_id, w2_dl_id, w2_ul_id, w2_srv_id)
    )
    for diag_id in (w1_last_id, w1_srv_id, w2_srv_id):
        assert diag_id is not None
        entity_registry.async_update_entity(diag_id, disabled_by=None)

    # Unload before seeding RestoreStateData so async_will_remove_from_hass does
    # not overwrite the simulated on-disk restore cache with "unknown".
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # Seed Home Assistant RestoreState cache simulating a restart.
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(
                    w1_dl_id,  # type: ignore[arg-type]
                    "508.0",
                    {
                        "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                        "attributed_by": "v2_history",
                        "restored": False,
                        "last_run": t_saved.isoformat(),
                    },
                ),
                SensorExtraStoredData(
                    508.0, UnitOfDataRate.MEGABITS_PER_SECOND
                ).as_dict(),
            ),
            (
                State(
                    w1_last_id,  # type: ignore[arg-type]
                    t_saved.isoformat(),
                    {
                        "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                        "attributed_by": "v2_history",
                        "restored": False,
                        "last_run": t_saved.isoformat(),
                    },
                ),
                SensorExtraStoredData(t_saved, None).as_dict(),
            ),
            (
                State(
                    w1_srv_id,  # type: ignore[arg-type]
                    "Exascale",
                    {
                        "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                        "attributed_by": "source_interface",
                        "restored": False,
                        "last_run": t_saved.isoformat(),
                    },
                ),
                SensorExtraStoredData("Exascale", None).as_dict(),
            ),
            # Old schema version (v1) -> MUST BE REJECTED!
            (
                State(
                    w2_dl_id,  # type: ignore[arg-type]
                    "250.0",
                    {
                        "attribution_version": 1,
                        "attributed_by": "v2_history",
                        "last_run": t_saved.isoformat(),
                    },
                ),
                SensorExtraStoredData(
                    250.0, UnitOfDataRate.MEGABITS_PER_SECOND
                ).as_dict(),
            ),
            # Unverified requested_wan attribution -> MUST BE REJECTED!
            (
                State(
                    w2_ul_id,  # type: ignore[arg-type]
                    "40.0",
                    {
                        "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                        "attributed_by": "requested_wan",
                        "last_run": t_saved.isoformat(),
                    },
                ),
                SensorExtraStoredData(
                    40.0, UnitOfDataRate.MEGABITS_PER_SECOND
                ).as_dict(),
            ),
            # Server metadata with active_wan_fallback -> MUST BE REJECTED!
            (
                State(
                    w2_srv_id,  # type: ignore[arg-type]
                    "WrongServer",
                    {
                        "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                        "attributed_by": "active_wan_fallback",
                        "last_run": t_saved.isoformat(),
                    },
                ),
                SensorExtraStoredData("WrongServer", None).as_dict(),
            ),
        ],
    )

    with (
        patch(
            "custom_components.unifi_insights.UniFiNetworkClient",
            MagicMock(return_value=network),
        ),
        patch(
            "custom_components.unifi_insights.UniFiProtectClient",
            MagicMock(return_value=_protect_client()),
        ),
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    # Verified WAN1 sensors restored cleanly.
    w1_dl = hass.states.get(w1_dl_id)  # type: ignore[arg-type]
    w1_last = hass.states.get(w1_last_id)  # type: ignore[arg-type]
    w1_srv = hass.states.get(w1_srv_id)  # type: ignore[arg-type]
    assert w1_dl is not None
    assert w1_last is not None
    assert w1_srv is not None
    assert w1_dl.state == "508.0"
    assert w1_dl.attributes["restored"] is True
    assert w1_dl.attributes["attribution_version"] == SPEEDTEST_ATTRIBUTION_VERSION
    assert w1_dl.attributes["attributed_by"] == "v2_history"
    assert w1_last.state == t_saved.isoformat()
    assert w1_last.attributes["restored"] is True
    assert w1_srv.state == "Exascale"
    assert w1_srv.attributes["restored"] is True
    assert w1_srv.attributes["attributed_by"] == "source_interface"

    # Unverified / old-schema WAN2 sensors remain unknown.
    assert hass.states.get(w2_dl_id).state == STATE_UNKNOWN  # type: ignore[arg-type, union-attr]
    assert hass.states.get(w2_ul_id).state == STATE_UNKNOWN  # type: ignore[arg-type, union-attr]
    assert hass.states.get(w2_srv_id).state == STATE_UNKNOWN  # type: ignore[arg-type, union-attr]

    # Monotonic guard: an OLDER live v2 record must NOT overwrite restored WAN1 state!
    device_coord = mock_config_entry.runtime_data.coordinator.device_coordinator
    network.speedtest.get_history.return_value = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            download_mbps=300.0,
            upload_mbps=20.0,
            latency_ms=15.0,
            timestamp=t_older,
        )
    ]
    await device_coord.async_refresh()
    await hass.async_block_till_done()
    w1_dl_after_older = hass.states.get(w1_dl_id)  # type: ignore[arg-type]
    assert w1_dl_after_older is not None
    assert w1_dl_after_older.state == "508.0"
    assert w1_dl_after_older.attributes["restored"] is True

    # A NEWER live v2 record supersedes the restored state and clears restored=False.
    network.speedtest.get_history.return_value = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            download_mbps=710.0,
            upload_mbps=65.0,
            latency_ms=3.0,
            timestamp=t_newer,
        )
    ]
    await device_coord.async_refresh()
    await hass.async_block_till_done()
    w1_dl_after_newer = hass.states.get(w1_dl_id)  # type: ignore[arg-type]
    assert w1_dl_after_newer is not None
    assert w1_dl_after_newer.state == "710.0"
    assert w1_dl_after_newer.attributes["restored"] is False
    assert w1_dl_after_newer.attributes["attributed_by"] == "v2_history"


def test_reconcile_and_v2_edge_case_matrix() -> None:
    """Cover interface precedence, tie-breaking, bounds, and restore edge cases."""
    pppoe_legacy = {
        "wan1": {"ifname": "eth8", "uplink_ifname": "ppp0", "up": True},
        "wan2": {"ifname": "eth9", "up": True},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
    }
    # 1. uplink_ifname (ppp0) matches WAN1; canonical label "WAN2" matches WAN2;
    #    unknown interface "eth99" is ignored; >512 records stop at bound.
    many_records: list[dict[str, Any]] = [
        {
            "interface_name": "if!ppp0",
            "download_mbps": 500.0,
            "timestamp": datetime(2026, 12, 14, 1, 0),  # noqa: DTZ001 (naive dt)
            "server": {"provider": "PppServer"},
        },
        {
            "interface_name": "WAN2",
            "download_mbps": 120.0,
            "timestamp": 1734140400,
        },
        {
            "interface_name": "eth99",
            "download_mbps": 999.0,
            "timestamp": 1734140400,
        },
        # Equal timestamp with more metrics on WAN2 replaces fewer metrics
        {
            "wan_networkgroup": "WAN2",
            "download_mbps": 125.0,
            "upload_mbps": 25.0,
            "timestamp": 1734140400,
        },
        # Timestamp-less record must NOT overwrite timestamped WAN2
        {
            "wan_networkgroup": "WAN2",
            "download_mbps": 999.0,
        },
    ]
    # Add >512 trailing records to exercise _SPEEDTEST_MAX_V2_RECORDS cap.
    many_records.extend(
        {"wan_networkgroup": "WAN3", "download_mbps": float(i + 1)} for i in range(520)
    )
    norm = normalize_v2_speedtest_records(
        many_records,
        legacy_device=pppoe_legacy,
        known_wan_ids=("WAN1", "invalid-wan"),
    )
    assert norm["WAN1"]["attributed_by"] == "v2_interface"
    assert norm["WAN1"]["download_mbps"] == 500.0
    assert norm["WAN2"]["download_mbps"] == 125.0
    assert norm["WAN2"]["upload_mbps"] == 25.0
    assert norm["WAN3"]["download_mbps"] == 1.0  # equal-rank/equal-metric keeps first

    # 2. Timestamped record replaces timestamp-less current; server-only does not
    #    clobber throughput; server timestamp precedence (equal/newer/timestamp-less).
    prev_by_wan: dict[str, Any] = {
        "WAN1": {
            "source": "speedtest_status",
            "download_mbps": 200.0,
            "attributed_by": "source_interface",
            "server": {"provider": "InitialServer"},
            "server_attributed_by": "source_interface",
        },
        "bad-key": {"download_mbps": 1.0},
        "WAN2": "not-a-mapping",
    }
    legacy_server_update = {
        "wan1": {"ifname": "eth8", "up": True},
        "last_wan_status": {"WAN": "online"},
        "speedtest-status": {
            "xput_download": 0,
            "rundate": 0,
            "server": {"provider": "NewerNoTsServer"},
        },
    }
    gw_srv, by_srv = reconcile_gateway_speedtest(
        legacy_server_update,
        previous_by_wan=prev_by_wan,
        active_wan_id="WAN1",
    )
    assert gw_srv is not None
    assert by_srv["WAN1"]["download_mbps"] == 200.0
    assert by_srv["WAN1"]["server"]["provider"] == "NewerNoTsServer"

    # Timestamped server replaces timestamp-less; equal-ts higher rank wins.
    legacy_ts_server = {
        "wan1": {"ifname": "eth8", "up": True},
        "last_wan_status": {"WAN": "online"},
        "speedtest-status": {
            "xput_download": 350.0,
            "rundate": 1734140400,
            "server": {"provider": "TimestampedServer"},
        },
    }
    _, by_ts_srv = reconcile_gateway_speedtest(
        legacy_ts_server,
        previous_by_wan=by_srv,
        active_wan_id="WAN1",
    )
    assert by_ts_srv["WAN1"]["download_mbps"] == 350.0
    assert by_ts_srv["WAN1"]["server"]["provider"] == "TimestampedServer"

    # Equal-timestamp v2 server supersedes single_wan; timestamp-less ignored.
    _, by_eq_srv = reconcile_gateway_speedtest(
        legacy_server_update,
        v2_records=[
            {
                "wan_networkgroup": "WAN",
                "download_mbps": 360.0,
                "timestamp": 1734140400,
                "server": {"provider": "V2EqualTsServer"},
            }
        ],
        v2_available=True,
        previous_by_wan=by_ts_srv,
        active_wan_id="WAN1",
    )
    assert by_eq_srv["WAN1"]["server"]["provider"] == "V2EqualTsServer"

    # 3. Multi-WAN v2_available=False with server-only status -> no WAN fallback
    #    and no stale server leak onto gateway-wide sensors.
    dual_server_only = {
        "wan1": {"ifname": "eth8", "up": True},
        "wan2": {"ifname": "eth9", "up": True},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "speedtest-status": {
            "xput_download": 0,
            "rundate": 0,
            "server": {"provider": "ServerOnly"},
        },
    }
    gw_srv_only, by_srv_only = reconcile_gateway_speedtest(
        dual_server_only,
        v2_available=False,
        active_wan_id="WAN1",
    )
    assert by_srv_only == {}
    assert gw_srv_only is None

    # 3b. Multi-WAN failover to untested WAN2 with v2_available=True must NOT
    #     fall through to unattributed status_record (throughput or server).
    dual_unattributed = {
        "wan1": {"ifname": "eth8", "up": True},
        "wan2": {"ifname": "eth9", "up": True},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "speedtest-status": {
            "xput_download": 888.0,
            "xput_upload": 120.0,
            "latency": 6,
            "rundate": 1734140500,
            "server": {"provider": "LeakedServer"},
        },
    }
    gw_wan1_v2, by_wan_wan1_v2 = reconcile_gateway_speedtest(
        dual_unattributed,
        v2_records=[
            {
                "wan_networkgroup": "WAN",
                "download_mbps": 880.0,
                "timestamp": 1734140500,
            }
        ],
        v2_available=True,
        active_wan_id="WAN1",
    )
    assert gw_wan1_v2 is not None
    assert gw_wan1_v2["wan_id"] == "WAN1"
    gw_failover_untested, by_wan_failover_untested = reconcile_gateway_speedtest(
        dual_unattributed,
        v2_records=[],
        v2_available=True,
        active_wan_id="WAN2",
        previous_by_wan=by_wan_wan1_v2,
        previous_gateway=gw_wan1_v2,
    )
    assert gw_failover_untested is None
    assert "WAN2" not in by_wan_failover_untested

    # 3c. Single/no-candidate gateway with explicit active_wan_id still reads status.
    gw_no_cand, by_no_cand = reconcile_gateway_speedtest(
        {
            "speedtest-status": {
                "xput_download": 321.0,
                "rundate": 1734140500,
                "server": {"provider": "SoloServer"},
            }
        },
        v2_available=True,
        active_wan_id="WAN1",
    )
    assert by_no_cand == {}
    assert gw_no_cand is not None
    assert gw_no_cand["download_mbps"] == 321.0
    assert gw_no_cand["server"]["provider"] == "SoloServer"
    assert gw_no_cand["wan_id"] == "WAN1"

    # 4. Previous gateway carry-over on active WAN without per-WAN record, and on
    #    no-WAN legacy gateway (with sole v2 WAN or previous_gateway).
    prev_gw_active = {
        "source": "speedtest_status",
        "download_mbps": 444.0,
        "wan_id": "WAN1",
        "server": {"provider": "CarriedServer"},
    }
    gw_carried, _ = reconcile_gateway_speedtest(
        {"wan1": {"ifname": "eth8"}, "wan2": {"ifname": "eth9"}},
        v2_available=True,
        active_wan_id="WAN1",
        previous_gateway=prev_gw_active,
    )
    assert gw_carried is not None
    assert gw_carried["download_mbps"] == 444.0
    assert gw_carried["server"]["provider"] == "CarriedServer"

    gw_sole_v2, _ = reconcile_gateway_speedtest(
        {},
        v2_records=[{"wan_networkgroup": "WAN", "download_mbps": 512.0}],
        v2_available=True,
    )
    assert gw_sole_v2 is not None
    assert gw_sole_v2["download_mbps"] == 512.0

    gw_prev_only, _ = reconcile_gateway_speedtest(
        {},
        previous_gateway={
            "source": "speedtest_status",
            "download_mbps": 333.0,
            "server": {"provider": "Prev"},
        },
    )
    assert gw_prev_only is not None
    assert gw_prev_only["download_mbps"] == 333.0

    # 5. wan_speedtest_value datetime handling & restore validation edge cases.
    naive_dt = datetime(2026, 12, 14, 1, 0)  # noqa: DTZ001
    assert wan_speedtest_value(
        {"speedtest_by_wan": {"WAN1": {"last_run": naive_dt}}},
        "wan",
        "last_run",
    ) == datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    assert (
        validate_restored_speedtest_state(
            "   ",
            "   ",
            {
                "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                "attributed_by": "source_interface",
            },
            field="provider",
            is_server_field=True,
        )
        is None
    )
    assert (
        validate_restored_speedtest_state(
            "1969-01-01T00:00:00+00:00",
            datetime(1969, 1, 1, tzinfo=UTC),
            {
                "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                "attributed_by": "v2_history",
            },
            field="last_run",
        )
        is None
    )
    assert (
        validate_restored_speedtest_state(
            "not-a-ts",
            None,
            {
                "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                "attributed_by": "v2_history",
            },
            field="last_run",
        )
        is None
    )


async def test_v2_transient_5xx_and_per_wan_legacy_reuse_and_missing_device(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Transient 5xx keeps v2 enabled, legacy reuse keeps per-WAN, missing dev safe."""
    dual_legacy = {
        "uplink": {"ip": "198.51.100.10", "name": "eth8", "up": True},
        "wan1": {"ifname": "eth8", "ip": "198.51.100.10", "up": True},
        "wan2": {"ifname": "eth9", "ip": "203.0.113.20", "up": True},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "last_wan_interfaces": {
            "WAN": {"ip": "198.51.100.10", "alive": True},
            "WAN2": {"ip": "203.0.113.20", "alive": True},
        },
    }
    network = _network_client_with_legacy(dual_legacy)
    # 503 on first poll is transient -> must NOT latch v2_speedtest_supported = False
    network.speedtest.get_history.side_effect = UniFiResponseError(
        "service unavailable", status_code=503
    )
    await _setup_network_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.coordinator.device_coordinator
    assert device_coord.v2_speedtest_supported is None

    # Next poll succeeds with timestamp-less v2 record (verifies attr without last_run)
    network.speedtest.get_history.side_effect = None
    network.speedtest.get_history.return_value = [
        SpeedtestResult(wan_networkgroup="WAN", download_mbps=450.0),
    ]
    await device_coord.async_refresh()
    await hass.async_block_till_done()
    assert device_coord.v2_speedtest_supported is True

    w1_dl_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_speedtest_download_wan"
    )
    assert w1_dl_id is not None
    state = hass.states.get(w1_dl_id)
    assert state is not None
    assert state.state == "450.0"
    assert "last_run" not in state.attributes

    # Transient legacy fetch error reuses speedtest_by_wan
    network.devices.get_legacy_site_devices.side_effect = UniFiConnectionError(
        "transient legacy"
    )
    await device_coord.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(w1_dl_id).state == "450.0"  # type: ignore[union-attr]

    # Missing device in snapshot returns None cleanly on UnifiInsightsWanSpeedtestSensor
    facade = mock_config_entry.runtime_data.coordinator
    sensor = UnifiInsightsWanSpeedtestSensor(
        facade,
        PER_WAN_SPEEDTEST_SENSOR_TYPES[0],
        "default",
        _GATEWAY_ID,
        wan_key="wan",
        wan_label="WAN1",
    )
    sensor._device_id = "nonexistent-device-id"
    assert sensor.native_value is None
    assert sensor.extra_state_attributes is None


async def test_v2_transient_error_does_not_latch_active_wan_fallback_before_recovery(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Transient v2 failure on poll 1 must not poison WAN1 via active_wan_fallback."""
    dual_legacy = {
        "uplink": {"ip": "198.51.100.10", "name": "eth8", "up": True},
        "wan1": {"ifname": "eth8", "ip": "198.51.100.10", "up": True},
        "wan2": {"ifname": "eth9", "ip": "203.0.113.20", "up": True},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "last_wan_interfaces": {
            "WAN": {"ip": "198.51.100.10", "alive": True},
            "WAN2": {"ip": "203.0.113.20", "alive": True},
        },
        # Unattributed Classic status with a NEWER rundate than poll 2's v2 record.
        "speedtest-status": {
            "xput_download": 999.0,
            "xput_upload": 150.0,
            "latency": 5,
            "rundate": 1734150000,
        },
    }
    network = _network_client_with_legacy(dual_legacy)
    network.speedtest.get_history.side_effect = UniFiResponseError(
        "service unavailable", status_code=503
    )
    await _setup_network_entry(hass, mock_config_entry, network)
    device_coord = mock_config_entry.runtime_data.coordinator.device_coordinator
    assert device_coord.v2_speedtest_supported is None

    w1_dl_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_speedtest_download_wan"
    )
    assert w1_dl_id is not None
    # Poll 1 MUST NOT latch active_wan_fallback on a transient v2 error.
    poll1_state = hass.states.get(w1_dl_id)
    assert poll1_state is not None
    assert poll1_state.state == STATE_UNKNOWN
    assert ("default", _GATEWAY_ID) not in device_coord._latched_speedtest_by_wan

    # Poll 2 recovers v2 with an older timestamp; must win cleanly without poisoning.
    network.speedtest.get_history.side_effect = None
    network.speedtest.get_history.return_value = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            download_mbps=450.0,
            upload_mbps=80.0,
            latency_ms=9.0,
            timestamp=datetime.fromtimestamp(1734140400, tz=UTC),
        ),
    ]
    await device_coord.async_refresh()
    await hass.async_block_till_done()

    assert device_coord.v2_speedtest_supported is True
    poll2_state = hass.states.get(w1_dl_id)
    assert poll2_state is not None
    assert poll2_state.state == "450.0"
    assert poll2_state.attributes["attributed_by"] == "v2_history"


def test_reconcile_failover_does_not_copy_unchanged_wan1_test_onto_wan2() -> None:
    """Active WAN failover with unchanged Classic status never copies WAN1 onto WAN2."""
    dual_wan_base = {
        "wan1": {"ifname": "eth8", "ip": "198.51.100.10", "up": True},
        "wan2": {"ifname": "eth9", "ip": "203.0.113.20", "up": True},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "last_wan_interfaces": {
            "WAN": {"ip": "198.51.100.10", "alive": True},
            "WAN2": {"ip": "203.0.113.20", "alive": True},
        },
        "speedtest-status": {
            "xput_download": 500.0,
            "xput_upload": 100.0,
            "latency": 6.0,
            "rundate": 1734140000,
        },
    }

    # Poll 1: Active WAN is WAN1, v2 unavailable -> latches WAN1 via fallback.
    gw1, by_wan1 = reconcile_gateway_speedtest(
        dual_wan_base,
        v2_records=None,
        v2_available=False,
        active_wan_id="WAN1",
    )
    assert gw1 is not None
    assert gw1["download_mbps"] == 500.0
    assert "WAN1" in by_wan1
    assert "WAN2" not in by_wan1

    # Poll 2: Same WAN (WAN1) repeats unchanged status -> stays on WAN1 cleanly.
    gw1_repeat, by_wan1_repeat = reconcile_gateway_speedtest(
        dual_wan_base,
        v2_records=None,
        v2_available=False,
        active_wan_id="WAN1",
        previous_by_wan=by_wan1,
        previous_gateway=gw1,
    )
    assert gw1_repeat is not None
    assert gw1_repeat["wan_id"] == "WAN1"
    assert "WAN2" not in by_wan1_repeat

    # Poll 3: Failover to WAN2 with UNCHANGED speedtest-status (same rundate,
    # no source_interface) -> WAN1 preserves its test; WAN2 remains absent!
    gw2, by_wan2 = reconcile_gateway_speedtest(
        dual_wan_base,
        v2_records=None,
        v2_available=False,
        active_wan_id="WAN2",
        previous_by_wan=by_wan1_repeat,
        previous_gateway=gw1_repeat,
    )
    assert "WAN1" in by_wan2
    assert by_wan2["WAN1"]["download_mbps"] == 500.0
    assert by_wan2["WAN1"]["last_run"] == 1734140000.0
    assert "WAN2" not in by_wan2
    assert gw2 is None

    # Poll 4: Genuine NEW test runs on WAN2 (newer timestamp) -> attributes to WAN2.
    wan2_new = {
        **dual_wan_base,
        "speedtest-status": {
            "xput_download": 220.0,
            "xput_upload": 45.0,
            "latency": 14.0,
            "rundate": 1734145000,
        },
    }
    gw3, by_wan3 = reconcile_gateway_speedtest(
        wan2_new,
        v2_records=None,
        v2_available=False,
        active_wan_id="WAN2",
        previous_by_wan=by_wan2,
        previous_gateway=gw2,
    )
    assert gw3 is not None
    assert gw3["wan_id"] == "WAN2"
    assert by_wan3["WAN1"]["download_mbps"] == 500.0
    assert by_wan3["WAN2"]["download_mbps"] == 220.0

    # Poll 5: Failback to WAN1 with unchanged WAN2 status -> WAN1 is NOT overwritten.
    gw4, by_wan4 = reconcile_gateway_speedtest(
        wan2_new,
        v2_records=None,
        v2_available=False,
        active_wan_id="WAN1",
        previous_by_wan=by_wan3,
        previous_gateway=gw3,
    )
    assert gw4 is not None
    assert gw4["wan_id"] == "WAN1"
    assert by_wan4["WAN1"]["download_mbps"] == 500.0
    assert by_wan4["WAN2"]["download_mbps"] == 220.0

    # Timestamp-less status record on active_wan_fallback still attributes cleanly.
    no_ts_payload = {
        **dual_wan_base,
        "speedtest-status": {"xput_download": 310.0, "xput_upload": 50.0},
    }
    _, by_wan_no_ts = reconcile_gateway_speedtest(
        no_ts_payload,
        v2_records=None,
        v2_available=False,
        active_wan_id="WAN2",
    )
    assert by_wan_no_ts["WAN2"]["download_mbps"] == 310.0


async def test_per_wan_speedtest_sensor_retains_newest_live_reading_after_outage(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Classic API outages never regress a newer live reading to restored state."""
    t_restored = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    t_live = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)
    dual_legacy = {
        "uplink": {"ip": "198.51.100.10", "name": "eth8", "up": True},
        "wan1": {"ifname": "eth8", "ip": "198.51.100.10", "up": True},
        "wan2": {"ifname": "eth9", "ip": "203.0.113.20", "up": True},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "last_wan_interfaces": {
            "WAN": {"ip": "198.51.100.10", "alive": True},
            "WAN2": {"ip": "203.0.113.20", "alive": True},
        },
    }
    network = _network_client_with_legacy(dual_legacy)
    network.speedtest.get_history.return_value = []
    await _setup_network_entry(hass, mock_config_entry, network)

    w1_dl_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_wan_speedtest_download_wan"
    )
    assert w1_dl_id is not None
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    # 1. Startup restore seeds WAN1 at 400 Mbps / T=100.
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(
                    w1_dl_id,
                    "400.0",
                    {
                        "attribution_version": SPEEDTEST_ATTRIBUTION_VERSION,
                        "attributed_by": "v2_history",
                        "restored": False,
                        "last_run": t_restored.isoformat(),
                    },
                ),
                SensorExtraStoredData(
                    400.0, UnitOfDataRate.MEGABITS_PER_SECOND
                ).as_dict(),
            ),
        ],
    )
    with (
        patch(
            "custom_components.unifi_insights.UniFiNetworkClient",
            MagicMock(return_value=network),
        ),
        patch(
            "custom_components.unifi_insights.UniFiProtectClient",
            MagicMock(return_value=_protect_client()),
        ),
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    restored_state = hass.states.get(w1_dl_id)
    assert restored_state is not None
    assert restored_state.state == "400.0"
    assert restored_state.attributes["last_run"] == t_restored.isoformat()
    assert restored_state.attributes["restored"] is True

    # 2. Live update advances WAN1 to 500 Mbps / T=200.
    device_coord = mock_config_entry.runtime_data.coordinator.device_coordinator
    network.speedtest.get_history.return_value = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            download_mbps=500.0,
            upload_mbps=90.0,
            latency_ms=4.0,
            timestamp=t_live,
        )
    ]
    await device_coord.async_refresh()
    await hass.async_block_till_done()

    live_state = hass.states.get(w1_dl_id)
    assert live_state is not None
    assert live_state.state == "500.0"
    assert live_state.attributes["last_run"] == t_live.isoformat()
    assert live_state.attributes["restored"] is False

    # 3. Repeated Classic API outages exhaust _reuse_previous_wans, clearing live
    #    speedtest_by_wan on the gateway device. Sensor MUST retain 500 Mbps / T=200!
    network.devices.get_legacy_site_devices.side_effect = UniFiConnectionError(
        "Classic API outage"
    )
    for _ in range(MAX_STATS_REUSE_POLLS + 1):
        await device_coord.async_refresh()
        await hass.async_block_till_done()

    gw_after_outage = device_coord.get_device("default", _GATEWAY_ID)
    assert gw_after_outage is not None
    assert "speedtest_by_wan" not in gw_after_outage

    outage_state = hass.states.get(w1_dl_id)
    assert outage_state is not None
    assert outage_state.state == "500.0"
    assert outage_state.attributes["last_run"] == t_live.isoformat()
    assert outage_state.attributes["restored"] is True


# --- Slice 5: Skip failed zero-metric / zero-throughput v2 history records (#632) ---


def test_normalize_v2_speedtest_records_skips_failed_zero_entries() -> None:
    """Skip failed zero/zero-throughput/metadata-only v2 entries; keep valid runs."""
    t_valid = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    t_failed = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)
    t_failed_2 = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)

    # 1. Newer 0/0/0 SpeedtestResult model after an earlier valid run on the same WAN
    #    (including across an interface change ppp0 -> eth4) must be skipped completely.
    model_norm = normalize_v2_speedtest_records(
        [
            SpeedtestResult(
                wan_networkgroup="WAN",
                interface_name="ppp0",
                download_mbps=900.0,
                upload_mbps=100.0,
                latency_ms=5.0,
                timestamp=t_valid,
                server={"provider": "ValidServer", "city": "Amsterdam"},
            ),
            SpeedtestResult(
                wan_networkgroup="WAN",
                interface_name="eth4",
                download_mbps=0.0,
                upload_mbps=0.0,
                latency_ms=0.0,
                timestamp=t_failed,
                server={"provider": "FailedServer", "city": "Nowhere"},
            ),
        ]
    )
    assert model_norm == {
        "WAN1": {
            "source": "v2_history",
            "download_mbps": 900.0,
            "upload_mbps": 100.0,
            "ping_ms": 5.0,
            "last_run": t_valid.timestamp(),
            "source_interface": "ppp0",
            "attributed_by": "v2_history",
            "server": {"provider": "ValidServer", "city": "Amsterdam"},
            "server_last_run": t_valid.timestamp(),
            "server_attributed_by": "v2_history",
        }
    }

    # 2. Raw dicts with int 0, float 0.0, and string "0" (and across ppp0 -> eth4)
    #    are all skipped; valid earlier record and server metadata remain intact.
    dict_norm = normalize_v2_speedtest_records(
        [
            {
                "wan_networkgroup": "WAN",
                "interface_name": "ppp0",
                "time": 3000,
                "download_mbps": 900,
                "upload_mbps": 100,
                "latency_ms": 5,
                "server": {"provider": "GoodISP"},
            },
            {
                "wan_networkgroup": "WAN",
                "interface_name": "eth4",
                "time": 4000,
                "download_mbps": 0,
                "upload_mbps": 0,
                "latency_ms": 0,
                "server": {"provider": "ZeroIntServer"},
            },
            {
                "wan_networkgroup": "WAN",
                "interface_name": "eth4",
                "time": 5000,
                "download_mbps": "0",
                "upload_mbps": "0",
                "latency_ms": "0",
                "server": {"provider": "ZeroStrServer"},
            },
        ]
    )
    assert dict_norm["WAN1"]["download_mbps"] == 900.0
    assert dict_norm["WAN1"]["upload_mbps"] == 100.0
    assert dict_norm["WAN1"]["ping_ms"] == 5.0
    assert dict_norm["WAN1"]["last_run"] == 3000.0
    assert dict_norm["WAN1"]["source_interface"] == "ppp0"
    assert dict_norm["WAN1"]["server"] == {"provider": "GoodISP"}

    # 3. download=0, upload=0 with latency_ms=None or latency_ms > 0, and
    #    metadata-only records (all metrics None with time/server) are skipped entirely.
    dropped_norm = normalize_v2_speedtest_records(
        [
            SpeedtestResult(
                wan_networkgroup="WAN",
                download_mbps=0.0,
                upload_mbps=0.0,
                latency_ms=None,
                timestamp=t_failed,
                server={"provider": "NoLatencyZero"},
            ),
            SpeedtestResult(
                wan_networkgroup="WAN2",
                download_mbps=0.0,
                upload_mbps=0.0,
                latency_ms=14.5,
                timestamp=t_failed_2,
                server={"provider": "ResidualLatencyZero"},
            ),
            {
                "wan_networkgroup": "WAN3",
                "time": 6000,
                "download_mbps": None,
                "upload_mbps": None,
                "latency_ms": None,
                "server": {"provider": "MetadataOnly"},
            },
            {
                "wan_networkgroup": "WAN4",
                "time": 6000,
                "download_mbps": "0.0",
                "upload_mbps": "0",
                "latency_ms": "9.5",
                "server": {"provider": "StringZeroThroughput"},
            },
        ]
    )
    assert dropped_norm == {}

    # 4. Preserved v2 cases: partial-zero runs (at least one positive throughput)
    #    and ping-only runs (download=None, upload=None, latency_ms > 0).
    preserved_norm = normalize_v2_speedtest_records(
        [
            SpeedtestResult(
                wan_networkgroup="WAN",
                download_mbps=900.0,
                upload_mbps=0.0,
                latency_ms=5.0,
                timestamp=t_valid,
            ),
            {
                "wan_networkgroup": "WAN2",
                "download_mbps": 0,
                "upload_mbps": 45.5,
                "latency_ms": 8,
                "time": 4500,
            },
            SpeedtestResult(
                wan_networkgroup="WAN3",
                download_mbps=None,
                upload_mbps=None,
                latency_ms=12.0,
                timestamp=t_valid,
            ),
        ]
    )
    assert set(preserved_norm) == {"WAN1", "WAN2", "WAN3"}
    assert preserved_norm["WAN1"]["download_mbps"] == 900.0
    assert preserved_norm["WAN1"]["upload_mbps"] == 0.0
    assert preserved_norm["WAN1"]["ping_ms"] == 5.0
    assert preserved_norm["WAN2"]["download_mbps"] == 0.0
    assert preserved_norm["WAN2"]["upload_mbps"] == 45.5
    assert preserved_norm["WAN2"]["ping_ms"] == 8.0
    assert "download_mbps" not in preserved_norm["WAN3"]
    assert "upload_mbps" not in preserved_norm["WAN3"]
    assert preserved_norm["WAN3"]["ping_ms"] == 12.0
    assert preserved_norm["WAN3"]["last_run"] == t_valid.timestamp()


def test_reconcile_gateway_speedtest_failed_v2_preserves_latched_and_watcher() -> None:
    """Failed v2 0/0/0 entries keep latched state intact and never advance watchers."""
    t_valid_w1 = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    t_valid_w2 = datetime(2026, 12, 14, 1, 30, tzinfo=UTC)
    t_failed = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)

    dual_legacy = {
        "wan1": {"ifname": "eth4", "up": True, "ip": "198.51.100.10"},
        "wan2": {"ifname": "eth9", "up": True, "ip": "203.0.113.20"},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "last_wan_interfaces": {
            "WAN": {"ip": "198.51.100.10", "alive": True},
            "WAN2": {"ip": "203.0.113.20", "alive": True},
        },
    }

    # Initial valid reconciliation latches WAN1 (active) and WAN2.
    prev_gw, prev_by_wan = reconcile_gateway_speedtest(
        dual_legacy,
        v2_records=[
            SpeedtestResult(
                wan_networkgroup="WAN",
                interface_name="ppp0",
                download_mbps=900.0,
                upload_mbps=100.0,
                latency_ms=5.0,
                timestamp=t_valid_w1,
                server={"provider": "ValidServer", "city": "Amsterdam"},
            ),
            SpeedtestResult(
                wan_networkgroup="WAN2",
                interface_name="eth9",
                download_mbps=200.0,
                upload_mbps=40.0,
                latency_ms=11.0,
                timestamp=t_valid_w2,
            ),
        ],
        v2_available=True,
        active_wan_id="WAN1",
    )
    assert prev_gw is not None
    before_device = {"speedtest": prev_gw, "speedtest_by_wan": prev_by_wan}
    before_timestamps = speedtest_timestamp_snapshot(before_device)
    assert before_timestamps == {
        "__gateway__": t_valid_w1.timestamp(),
        "WAN1": t_valid_w1.timestamp(),
        "WAN2": t_valid_w2.timestamp(),
    }

    # Next poll returns only newer failed zero-throughput v2 records (with newer
    # timestamps and server metadata). Latched state must remain completely intact.
    prev_gw_copy = copy.deepcopy(prev_gw)
    prev_by_wan_copy = copy.deepcopy(prev_by_wan)
    after_gw, after_by_wan = reconcile_gateway_speedtest(
        dual_legacy,
        v2_records=[
            SpeedtestResult(
                wan_networkgroup="WAN",
                interface_name="eth4",
                download_mbps=0.0,
                upload_mbps=0.0,
                latency_ms=0.0,
                timestamp=t_failed,
                server={"provider": "FailedServer", "city": "Nowhere"},
            ),
            SpeedtestResult(
                wan_networkgroup="WAN2",
                interface_name="eth9",
                download_mbps=0.0,
                upload_mbps=0.0,
                latency_ms=9.0,
                timestamp=t_failed,
                server={"provider": "FailedLatencyServer"},
            ),
        ],
        v2_available=True,
        active_wan_id="WAN1",
        previous_by_wan=prev_by_wan,
        previous_gateway=prev_gw,
    )

    # Snapshots passed in were never mutated.
    assert prev_gw == prev_gw_copy
    assert prev_by_wan == prev_by_wan_copy

    # Reconciled output preserves all prior metrics, timestamps, and server metadata.
    assert after_gw == prev_gw_copy
    assert after_by_wan == prev_by_wan_copy

    # Watcher timestamp comparison sees zero advancement.
    after_timestamps = speedtest_timestamp_snapshot(
        {"speedtest": after_gw, "speedtest_by_wan": after_by_wan}
    )
    assert after_timestamps == before_timestamps
    assert speedtest_timestamp_advanced(before_timestamps, after_timestamps) is False


async def test_device_coordinator_failed_v2_zero_entry_preserves_latched_snapshot(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_local_auth: MagicMock,
    entity_registry: er.EntityRegistry,
    *,
    enable_custom_integrations: None,
) -> None:
    """Coordinator refresh with newer 0/0/0 v2 entry preserves prior valid snapshot."""
    t_valid = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    t_failed = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)
    network = _network_client_with_legacy(
        {
            "uplink": {"ip": "198.51.100.10", "name": "eth4", "up": True},
            "wan1": {"ifname": "eth4", "ip": "198.51.100.10", "up": True},
            "last_wan_status": {"WAN": "online"},
            "last_wan_interfaces": {
                "WAN": {"ip": "198.51.100.10", "alive": True},
            },
            "speedtest-status": {
                "xput_download": 0.0,
                "xput_upload": 0.0,
                "latency": 0,
                "rundate": 0,
                "status_summary": 0,
            },
        }
    )
    network.speedtest.get_history.return_value = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            interface_name="ppp0",
            download_mbps=900.0,
            upload_mbps=100.0,
            latency_ms=5.0,
            timestamp=t_valid,
            server={"provider": "ValidServer", "city": "Amsterdam"},
        )
    ]
    await _setup_network_entry(hass, mock_config_entry, network)

    device_coord = mock_config_entry.runtime_data.coordinator.device_coordinator
    gw_before = device_coord.get_device("default", _GATEWAY_ID)
    assert gw_before is not None
    ts_before = speedtest_timestamp_snapshot(gw_before)
    assert ts_before == {
        "__gateway__": t_valid.timestamp(),
        "WAN1": t_valid.timestamp(),
    }

    dl_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_download"
    )
    ul_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_upload"
    )
    ping_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"default_{_GATEWAY_ID}_speedtest_ping"
    )
    assert dl_id is not None
    assert ul_id is not None
    assert ping_id is not None
    assert hass.states.get(dl_id).state == "900.0"  # type: ignore[union-attr]
    assert hass.states.get(ul_id).state == "100.0"  # type: ignore[union-attr]
    assert hass.states.get(ping_id).state == "5.0"  # type: ignore[union-attr]

    # Poll 2 returns a newer failed 0/0/0 v2 entry on the new interface eth4.
    network.speedtest.get_history.return_value = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            interface_name="eth4",
            download_mbps=0.0,
            upload_mbps=0.0,
            latency_ms=0.0,
            timestamp=t_failed,
            server={"provider": "FailedServer", "city": "Nowhere"},
        )
    ]
    await device_coord.async_refresh()
    await hass.async_block_till_done()

    gw_after = device_coord.get_device("default", _GATEWAY_ID)
    assert gw_after is not None
    assert gw_after["speedtest"]["download_mbps"] == 900.0
    assert gw_after["speedtest"]["upload_mbps"] == 100.0
    assert gw_after["speedtest"]["ping_ms"] == 5.0
    assert gw_after["speedtest"]["last_run"] == t_valid.timestamp()
    assert gw_after["speedtest"]["server"] == {
        "provider": "ValidServer",
        "city": "Amsterdam",
    }
    ts_after = speedtest_timestamp_snapshot(gw_after)
    assert ts_after == ts_before
    assert speedtest_timestamp_advanced(ts_before, ts_after) is False

    assert hass.states.get(dl_id).state == "900.0"  # type: ignore[union-attr]
    assert hass.states.get(ul_id).state == "100.0"  # type: ignore[union-attr]
    assert hass.states.get(ping_id).state == "5.0"  # type: ignore[union-attr]


# --- Slice 6: End-to-end string-metric SpeedtestResult reconciliation (#633) ---


def test_speedtest_result_model_validate_numeric_strings_end_to_end() -> None:
    """Validated numeric-string SpeedtestResult models reconcile across WAN changes."""
    t_valid_w1 = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    t_valid_w2 = datetime(2026, 12, 14, 1, 30, tzinfo=UTC)
    t_failed_zero = datetime(2026, 12, 14, 2, 0, tzinfo=UTC)
    t_failed_residual = datetime(2026, 12, 14, 2, 15, tzinfo=UTC)
    t_recovered_w1 = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)

    valid_w1 = SpeedtestResult.model_validate(
        {
            "wan_networkgroup": "wan",
            "interface_name": "ppp0",
            "xput_download": "900.5",
            "xput_upload": "125.25",
            "latency": "6.5",
            "time": int(t_valid_w1.timestamp() * 1000),
            "server": {"provider": "FiberHost", "city": "Amsterdam"},
        }
    )
    valid_w2 = SpeedtestResult.model_validate(
        {
            "wan_networkgroup": "WAN2",
            "interface_name": "eth9",
            "download_mbps": " 250.75 ",
            "upload_mbps": "40.5",
            "latency_ms": "11",
            "time": int(t_valid_w2.timestamp()),
        }
    )
    failed_zero_w1 = SpeedtestResult.model_validate(
        {
            "wan_networkgroup": "WAN",
            "interface_name": "eth4",
            "download_mbps": "0",
            "upload_mbps": "0",
            "latency_ms": "0",
            "time": int(t_failed_zero.timestamp() * 1000),
            "server": {"provider": "FailedHost", "city": "Nowhere"},
        }
    )
    failed_residual_w1 = SpeedtestResult.model_validate(
        {
            "wan_networkgroup": "WAN",
            "interface_name": "eth4",
            "download_mbps": "0.0",
            "upload_mbps": "0",
            "latency_ms": "12.5",
            "time": int(t_failed_residual.timestamp() * 1000),
            "server": {"provider": "ResidualHost", "city": "Nowhere"},
        }
    )
    recovered_w1 = SpeedtestResult.model_validate(
        {
            "wan_networkgroup": "WAN",
            "interface_name": "eth4",
            "xput_download": "945.25",
            "xput_upload": "140.0",
            "latency": "4.25",
            "time": int(t_recovered_w1.timestamp() * 1000),
            "server": {"provider": "FiberHost", "city": "Rotterdam"},
        }
    )

    # Confirm upstream 3.10.1 SpeedtestResult coerced every numeric string to float.
    assert valid_w1.wan_networkgroup == "WAN"
    assert valid_w1.download_mbps == 900.5
    assert valid_w1.upload_mbps == 125.25
    assert valid_w1.latency_ms == 6.5
    assert valid_w2.download_mbps == 250.75
    assert valid_w2.upload_mbps == 40.5
    assert valid_w2.latency_ms == 11.0
    assert failed_zero_w1.download_mbps == 0.0
    assert failed_zero_w1.upload_mbps == 0.0
    assert failed_zero_w1.latency_ms == 0.0
    assert failed_residual_w1.download_mbps == 0.0
    assert failed_residual_w1.upload_mbps == 0.0
    assert failed_residual_w1.latency_ms == 12.5

    # Seam 1: normalize_v2_speedtest_records() keeps valid string-coerced runs
    # and skips newer failed "0" entries across a WAN interface change (ppp0 -> eth4).
    normalized = normalize_v2_speedtest_records(
        [valid_w1, valid_w2, failed_zero_w1, failed_residual_w1]
    )
    assert normalized == {
        "WAN1": {
            "source": "v2_history",
            "download_mbps": 900.5,
            "upload_mbps": 125.25,
            "ping_ms": 6.5,
            "last_run": t_valid_w1.timestamp(),
            "source_interface": "ppp0",
            "attributed_by": "v2_history",
            "server": {"provider": "FiberHost", "city": "Amsterdam"},
            "server_last_run": t_valid_w1.timestamp(),
            "server_attributed_by": "v2_history",
        },
        "WAN2": {
            "source": "v2_history",
            "download_mbps": 250.75,
            "upload_mbps": 40.5,
            "ping_ms": 11.0,
            "last_run": t_valid_w2.timestamp(),
            "source_interface": "eth9",
            "attributed_by": "v2_history",
        },
    }

    # Seam 2: reconcile_gateway_speedtest() latches valid string-coerced runs,
    # ignores newer failed "0" runs on eth4, and advances on a valid eth4 run.
    dual_legacy = {
        "wan1": {"ifname": "eth4", "up": True, "ip": "198.51.100.10"},
        "wan2": {"ifname": "eth9", "up": True, "ip": "203.0.113.20"},
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "last_wan_interfaces": {
            "WAN": {"ip": "198.51.100.10", "alive": True},
            "WAN2": {"ip": "203.0.113.20", "alive": True},
        },
    }

    gw_poll1, by_wan_poll1 = reconcile_gateway_speedtest(
        dual_legacy,
        v2_records=[valid_w1, valid_w2],
        v2_available=True,
        active_wan_id="WAN1",
    )
    assert gw_poll1 is not None
    assert gw_poll1["wan_id"] == "WAN1"
    assert gw_poll1["download_mbps"] == 900.5
    assert gw_poll1["upload_mbps"] == 125.25
    assert gw_poll1["ping_ms"] == 6.5
    assert by_wan_poll1["WAN2"]["download_mbps"] == 250.75

    ts_poll1 = speedtest_timestamp_snapshot(
        {"speedtest": gw_poll1, "speedtest_by_wan": by_wan_poll1}
    )
    gw_poll1_copy = copy.deepcopy(gw_poll1)
    by_wan_poll1_copy = copy.deepcopy(by_wan_poll1)

    gw_poll2, by_wan_poll2 = reconcile_gateway_speedtest(
        dual_legacy,
        v2_records=[failed_zero_w1, failed_residual_w1],
        v2_available=True,
        active_wan_id="WAN1",
        previous_by_wan=by_wan_poll1,
        previous_gateway=gw_poll1,
    )
    assert gw_poll1 == gw_poll1_copy
    assert by_wan_poll1 == by_wan_poll1_copy
    assert gw_poll2 == gw_poll1_copy
    assert by_wan_poll2 == by_wan_poll1_copy
    ts_poll2 = speedtest_timestamp_snapshot(
        {"speedtest": gw_poll2, "speedtest_by_wan": by_wan_poll2}
    )
    assert speedtest_timestamp_advanced(ts_poll1, ts_poll2) is False

    gw_poll3, by_wan_poll3 = reconcile_gateway_speedtest(
        dual_legacy,
        v2_records=[recovered_w1],
        v2_available=True,
        active_wan_id="WAN1",
        previous_by_wan=by_wan_poll2,
        previous_gateway=gw_poll2,
    )
    assert gw_poll3 is not None
    assert gw_poll3["wan_id"] == "WAN1"
    assert gw_poll3["download_mbps"] == 945.25
    assert gw_poll3["upload_mbps"] == 140.0
    assert gw_poll3["ping_ms"] == 4.25
    assert gw_poll3["source_interface"] == "eth4"
    assert gw_poll3["server"] == {"provider": "FiberHost", "city": "Rotterdam"}
    assert by_wan_poll3["WAN1"]["download_mbps"] == 945.25
    assert by_wan_poll3["WAN2"]["download_mbps"] == 250.75
    ts_poll3 = speedtest_timestamp_snapshot(
        {"speedtest": gw_poll3, "speedtest_by_wan": by_wan_poll3}
    )
    assert speedtest_timestamp_advanced(ts_poll2, ts_poll3) is True
