# Copyright 2026 UniFi Insights contributors
"""Tests for passive gateway speedtest and test-server sensors (#590)."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    STATE_UNKNOWN,
    EntityCategory,
    UnitOfDataRate,
    UnitOfTime,
)
from homeassistant.helpers import entity_registry as er
from unifi_official_api.exceptions import UniFiConnectionError
from unifi_official_api.network import UniFiNetworkClient
from unifi_official_api.protect import UniFiProtectClient

from custom_components.unifi_insights.const import DOMAIN
from custom_components.unifi_insights.coordinators.device import MAX_STATS_REUSE_POLLS
from custom_components.unifi_insights.data_transforms import (
    normalize_legacy_speedtest,
    speedtest_download_value,
    speedtest_last_run_value,
    speedtest_ping_value,
    speedtest_server_city_value,
    speedtest_server_country_value,
    speedtest_server_provider_url_value,
    speedtest_server_provider_value,
    speedtest_upload_value,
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
