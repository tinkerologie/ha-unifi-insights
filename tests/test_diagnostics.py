# Copyright 2026 UniFi Insights contributors
"""Tests for the UniFi Insights diagnostics."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.components.diagnostics import async_redact_data
from homeassistant.components.diagnostics.const import REDACTED
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY
from homeassistant.helpers.json import ExtendedJSONEncoder, JSONEncoder
from pytest_homeassistant.common import MockConfigEntry
from unifi_official_api import UniFiNotFoundError, UniFiResponseError, __version__
from unifi_official_api.access.models import AccessDevice, AccessDoor, AccessUser
from unifi_official_api.const import SENSITIVE_CREDENTIAL_KEYS
from unifi_official_api.innerspace import InnerSpaceAccessPoint, InnerSpaceFloorPlan
from unifi_official_api.network import SpeedtestResult, UniFiNetworkClient
from unifi_official_api.network.models.client import Client
from unifi_official_api.network.models.vpn_client import VpnClient
from unifi_official_api.protect import UniFiProtectClient
from unifi_official_api.protect.models import ExternalArmProfile

from custom_components.unifi_insights import CarrierFabricData
from custom_components.unifi_insights.const import (
    CONF_ACCESS_TOKEN,
    CONF_ACCESS_WEBHOOK_ENDPOINT_ID,
    CONF_ACCESS_WEBHOOK_ID,
    CONF_ACCESS_WEBHOOK_SECRET,
    CONF_CARRIER_ORG_ID,
    CONNECTION_TYPE_CARRIER_FABRIC,
    DOMAIN,
)
from custom_components.unifi_insights.coordinators.access import (
    _device_record,
    _door_record,
)
from custom_components.unifi_insights.coordinators.config import (
    UnifiInsightsConfigCoordinator,
)
from custom_components.unifi_insights.data_transforms import (
    NETWORK_FACTS_KEY,
    build_site_network_facts,
    normalize_innerspace_snapshot,
)
from custom_components.unifi_insights.diagnostics import (
    ACCESS_TO_REDACT,
    MAX_DIAGNOSTICS_COUNT,
    TO_REDACT,
    _access_diagnostics,
    _redact_coordinator_data,
    async_get_config_entry_diagnostics,
    build_internet_activity_status_diagnostics,
    build_wan_derived_diagnostics,
)
from tests.fixtures.command_owners import (
    autospec_client,
    seed_network_client,
    seed_protect_client,
)
from tests.fixtures.facade_data import frozen, with_protect_collection, with_sections
from tests.fixtures.library_responses import (
    SAMPLE_ALARM_HUB,
    SAMPLE_ALARM_HUB_TAMPER_EVENT,
    SAMPLE_EXTERNAL_ARM_PROFILE,
    SAMPLE_PDU_DEVICE,
    SAMPLE_PDU_LEGACY_DEVICE,
    SAMPLE_SIREN,
    SAMPLE_THREAD_LINK_STATION,
    SAMPLE_UDM_PRO_OVERVIEW,
    SAMPLE_UDM_PRO_OVERVIEW_API,
    SAMPLE_UDM_PRO_STATS,
)
from tests.fixtures.mobility_responses import (
    BRANCH_ROUTER_ID,
    DEVICE_SUMMARIES,
    OFFICE_ROUTER_DETAIL,
    OFFICE_ROUTER_ID,
    PENDING_WORKSPACE_ID,
    WORKSPACE_ID,
    WORKSPACES,
    serve_spec_examples,
)
from tests.fixtures.network_rule_responses import (
    VPN_CLIENT_CREDENTIALS,
    nat_rule_record,
    port_forward_record,
    static_route_record,
    traffic_rule_record,
    vpn_client_record,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def test_diagnostics(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Test diagnostics."""
    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)

    assert diagnostics["library_version"] == __version__
    assert "connection" in diagnostics
    assert "entry" in diagnostics
    assert "data" in diagnostics

    # Check connection info - host is always redacted in diagnostics
    assert diagnostics["connection"]["host"] == "**REDACTED**"
    assert diagnostics["connection"]["network_client_connected"] is True
    assert diagnostics["connection"]["protect_client_connected"] is True

    # Check that actual API key value is redacted (not appearing in output)
    assert "test_api_key" not in str(diagnostics)
    # The key name "api_key" will appear, but the value should be redacted
    assert diagnostics["entry"]["data"]["api_key"] == "**REDACTED**"


async def test_site_manager_diagnostics_exclude_raw_cloud_snapshot(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Account-wide Site Manager records never pass through generic redaction."""
    snapshot = {
        "hosts": {
            "secret-host": {
                "id": "secret-host",
                "reportedState": {"hostname": "private.example.test"},
            }
        },
        "sites": {},
        "devices": {},
        "isp_metrics": {
            "secret-host": {
                "private-site": {
                    "metric_time": "2026-11-17T04:00:00Z",
                    "wan": {"packetLoss": 0},
                    "isp": {"name": "private-provider", "asn": "private-asn"},
                }
            },
            "foreign-host": {
                "foreign-site": {
                    "metric_time": "2026-11-17T04:00:00Z",
                    "wan": {"packetLoss": 4},
                    "isp": {"name": "foreign-provider", "asn": "foreign-asn"},
                }
            },
        },
        "sd_wan_configs": {},
        "collections": {},
        "last_attempt": None,
        "cooldown_until": None,
    }
    runtime = init_integration.runtime_data
    runtime.site_manager_coordinator = SimpleNamespace(data=snapshot)
    runtime.coordinator.data = with_sections(
        runtime.coordinator.data, site_manager=snapshot
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)

    assert diagnostics["site_manager"]["inventory"]["hosts"] == 1
    assert "site_manager" not in diagnostics["data"]
    assert "secret-host" not in repr(diagnostics)
    assert "private.example.test" not in repr(diagnostics)
    for private in (
        "private-site",
        "private-provider",
        "private-asn",
        "foreign-host",
        "foreign-site",
        "foreign-provider",
        "foreign-asn",
    ):
        assert private not in repr(diagnostics)


async def test_diagnostics_includes_websocket_health(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Test diagnostics surface the Protect WebSocket health signal.

    There was previously no way to tell "WS connected and delivering" from
    "connected but silent" from "reconnect-looping" (task 5) - diagnostics
    is the first place an operator would look to distinguish those.
    """
    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)

    assert "websocket" in diagnostics
    assert diagnostics["websocket"]["connected"] is False
    assert diagnostics["websocket"]["last_message_at"] is None

    # Review finding 1: a single shared connected/last_message_at pair
    # cannot tell "both subscriptions healthy" apart from "devices healthy,
    # events silently hung" - per-subscription detail must reach this
    # diagnostics payload too, not just the coordinator's own property.
    assert diagnostics["websocket"]["devices"] == {
        "connected": False,
        "last_message_at": None,
    }
    assert diagnostics["websocket"]["events"] == {
        "connected": False,
        "last_message_at": None,
    }


def _strings(value: Any) -> list[str]:
    """Return every string key and value in a nested diagnostics payload."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (*_strings(k), *_strings(v))]
    if isinstance(value, (list, tuple, set)):
        return [s for item in value for s in _strings(item)]
    return []


@pytest.mark.parametrize(
    ("passphrase", "escaped"),
    [
        ("simple-password", "simple-password"),
        ('sp;e:c,i"a\\l-pass', 'sp\\;e\\:c\\,i\\"a\\\\l-pass'),
    ],
)
async def test_diagnostics_redacts_wifi_qr_code(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
    passphrase: str,
    escaped: str,
) -> None:
    """Test diagnostics does not disclose password-bearing Wi-Fi QR payloads."""
    wifi = {"wifi-1": {"name": "Test WiFi"}}
    UnifiInsightsConfigCoordinator._enrich_wifi(
        wifi,
        [
            {
                "name": "Test WiFi",
                "x_passphrase": passphrase,
                "security": "wpa2",
            }
        ],
        [],
    )
    qr_code = wifi["wifi-1"]["qr_code"]
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(coordinator.data, wifi={"site-1": wifi})

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)
    diagnostic_wifi = diagnostics["data"]["wifi"]["site-1"]["wifi-1"]

    assert qr_code.startswith("WIFI:T:WPA;S:Test WiFi;P:")
    assert wifi["wifi-1"]["passphrase"] == passphrase
    assert coordinator.data["wifi"]["site-1"]["wifi-1"]["qr_code"] == qr_code
    assert diagnostic_wifi["passphrase"] == REDACTED
    assert diagnostic_wifi["qr_code"] == REDACTED
    assert f"P:{escaped};" in qr_code
    for text in _strings(diagnostics):
        assert passphrase not in text
        assert escaped not in text


CLIENT_PAYLOAD = {
    "id": "client-1",
    "macAddress": "AA:BB:CC:11:22:33",
    "name": "Sarah's iPhone",
    "hostname": "sarahs-iphone",
    "ipAddress": "192.168.1.55",
    "type": "WIRELESS",
    "essid": "Sarah and Tom 5G",
    "bssid": "AA:BB:CC:44:55:66",
    "apMac": "AA:BB:CC:44:55:60",
    "swMac": "AA:BB:CC:77:88:99",
    "deviceName": "Sarah's iPhone 15",
    "osName": "iOS",
    "signal": -52,
    # Client accepts unknown extra fields, so anything the controller starts
    # sending lands in the diagnostics payload untouched by a key list.
    "note": "Sarah - bedroom",
    "gwMac": "AA:BB:CC:AB:CD:EF",
}

PERSONAL_STRINGS = (
    "Sarah's iPhone",
    "sarahs-iphone",
    "Sarah and Tom 5G",
    "Sarah's iPhone 15",
    "Sarah - bedroom",
    "192.168.1.55",
    "AA:BB:CC:11:22:33",
    "AA:BB:CC:44:55:66",
    "AA:BB:CC:44:55:60",
    "AA:BB:CC:77:88:99",
    "AA:BB:CC:AB:CD:EF",
)


def _client_record() -> dict[str, Any]:
    """Return a client record shaped exactly like the coordinator stores one."""
    return Client.model_validate(CLIENT_PAYLOAD).model_dump(by_alias=True)


def _seed_client_data(coordinator: Any) -> dict[str, Any]:
    """Put a synthetic client into every place the coordinator keeps one."""
    record = _client_record()
    coordinator.data = with_sections(
        coordinator.data, clients={"site-1": {"client-1": record}}
    )
    coordinator.data = with_sections(
        coordinator.data,
        stats={"site-1": {"device-1": {"id": "device-1", "clients": [record]}}},
    )
    return record


async def test_diagnostics_redacts_client_identity(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Test diagnostics does not disclose who is on the network.

    Redacting passwords is not enough: a client record names its owner
    ("Sarah's iPhone"), the SSID they connect to, and the MAC addresses of
    both the client and the access point or switch it sits behind.
    """
    coordinator = init_integration.runtime_data.coordinator
    record = _seed_client_data(coordinator)

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)
    client = diagnostics["data"]["clients"]["site-1"]["client-1"]

    assert client["name"] == REDACTED
    assert client["hostname"] == REDACTED
    assert client["deviceName"] == REDACTED
    assert client["note"] == REDACTED
    assert client["essid"] == REDACTED
    assert client["ipAddress"] == REDACTED
    for key in ("macAddress", "bssid", "apMac", "swMac", "gwMac"):
        assert client[key].startswith("**REDACTED-MAC-")

    # Non-identifying telemetry is what makes the report useful - keep it.
    assert client["osName"] == "iOS"
    assert client["signal"] == -52
    assert client["type"] == "WIRELESS"

    # The same record is copied into per-device statistics; it has to be
    # redacted there too, not just in the clients collection.
    stats_client = diagnostics["data"]["stats"]["site-1"]["device-1"]["clients"][0]
    assert stats_client["name"] == REDACTED
    assert stats_client["essid"] == REDACTED

    texts = _strings(diagnostics)
    for personal in PERSONAL_STRINGS:
        assert personal not in texts

    # The coordinator's own data is untouched; entities still need it.
    assert record["name"] == "Sarah's iPhone"
    assert coordinator.data["clients"]["site-1"]["client-1"]["apMac"] == (
        "AA:BB:CC:44:55:60"
    )


async def test_diagnostics_keeps_hardware_names_readable(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Test device and site names survive redaction.

    A report where every name is **REDACTED** cannot be read: the names of
    switches, access points and sites are what tell an operator which record
    is which, and none of them name a person.
    """
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data, sites={"site-1": {"id": "site-1", "name": "Home"}}
    )
    coordinator.data = with_sections(
        coordinator.data,
        devices={
            "site-1": {
                "device-1": {
                    "id": "device-1",
                    "name": "Garage Switch",
                    "model": "USW-24",
                    "macAddress": "AA:BB:CC:77:88:99",
                }
            }
        },
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)

    assert diagnostics["data"]["sites"]["site-1"]["name"] == "Home"
    device = diagnostics["data"]["devices"]["site-1"]["device-1"]
    assert device["name"] == "Garage Switch"
    assert device["model"] == "USW-24"
    assert device["macAddress"].startswith("**REDACTED-MAC-")


async def test_diagnostics_redacts_wan_link_addresses(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Test merged WAN link addresses are redacted but link state is kept."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        devices={
            "site-1": {
                "device-1": {
                    "id": "device-1",
                    "model": "UCG-Ultra",
                    "features": {"gateway": True},
                    "wans": [
                        {
                            "key": "wan",
                            "name": "WAN",
                            "status": "online",
                            "ip": "198.51.100.7",
                            "connected": True,
                        }
                    ],
                }
            }
        },
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)

    device = diagnostics["data"]["devices"]["site-1"]["device-1"]
    wan = device["wans"][0]
    assert wan["ip"] == REDACTED
    assert device["features"] == {"gateway": True}
    assert wan["status"] == "online"
    assert wan["connected"] is True


async def test_diagnostics_mac_placeholders_are_stable_and_distinct(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Test MAC placeholders keep a report correlatable without exposing MACs.

    A blanket **REDACTED** would lose which access point a client is on, and
    would collapse the devices the API lists without an id - those are keyed
    by MAC - into a single colliding entry.
    """
    coordinator = init_integration.runtime_data.coordinator
    _seed_client_data(coordinator)
    coordinator.data = with_sections(
        coordinator.data,
        devices={
            "site-1": {
                # Devices reported without an id are keyed by MAC (#128).
                "aa:bb:cc:44:55:60": {"name": "Hallway AP", "mac": "AA:BB:CC:44:55:60"},
                # Unpunctuated under a known MAC key is still the same MAC.
                "aa:bb:cc:77:88:99": {"name": "Garage Switch", "mac": "aabbcc778899"},
            }
        },
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)
    devices = diagnostics["data"]["devices"]["site-1"]
    client = diagnostics["data"]["clients"]["site-1"]["client-1"]

    # Two MAC-keyed devices stay two entries.
    assert len(devices) == 2
    access_point, switch = devices.values()
    assert access_point["name"] == "Hallway AP"
    assert switch["name"] == "Garage Switch"

    # The client's uplinks still point at the right hardware.
    assert client["apMac"] == access_point["mac"]
    assert client["swMac"] == switch["mac"]
    assert client["apMac"] != client["swMac"]
    assert client["macAddress"] not in (client["apMac"], client["swMac"])

    # Differences in case, separator or punctuation are the same MAC, so the
    # entry keys and the records inside them still agree.
    assert list(devices) == [access_point["mac"], switch["mac"]]


async def test_diagnostics_redacts_wifi_ssid(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Test the SSID is redacted wherever the WiFi record carries it."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        wifi={
            "site-1": {
                "wifi-1": {
                    "id": "wifi-1",
                    "name": "Sarah and Tom 5G",
                    "ssid": "Sarah and Tom 5G",
                    "enabled": True,
                    "security": "wpa2",
                    "num_connected_clients": 4,
                }
            }
        },
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)
    wifi = diagnostics["data"]["wifi"]["site-1"]["wifi-1"]

    assert wifi["name"] == REDACTED
    assert wifi["ssid"] == REDACTED
    assert wifi["enabled"] is True
    assert wifi["num_connected_clients"] == 4
    assert "Sarah and Tom 5G" not in _strings(diagnostics)


async def test_diagnostics_redacts_voucher_codes_and_notes(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Test voucher codes and notes are redacted in vouchers and latest_vouchers."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        vouchers={
            "site-1": {
                "v-1": {
                    "id": "v-1",
                    "code": "secret-code-123",
                    "name": "Guest John",
                    "note": "Secret Guest Note",
                    "timeLimitMinutes": 480,
                    "expired": False,
                }
            }
        },
    )
    coordinator.data = with_sections(
        coordinator.data,
        latest_vouchers={
            "site-1": {
                "id": "v-1",
                "code": "secret-code-123",
                "name": "Guest John",
                "note": "Secret Guest Note",
                "timeLimitMinutes": 480,
                "expired": False,
            }
        },
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)
    voucher = diagnostics["data"]["vouchers"]["site-1"]["v-1"]
    latest = diagnostics["data"]["latest_vouchers"]["site-1"]

    assert voucher["code"] == REDACTED
    assert voucher["name"] == REDACTED
    assert voucher["note"] == REDACTED
    assert voucher["timeLimitMinutes"] == 480
    assert voucher["expired"] is False

    assert latest["code"] == REDACTED
    assert latest["name"] == REDACTED
    assert latest["note"] == REDACTED
    assert latest["timeLimitMinutes"] == 480
    assert latest["expired"] is False

    all_diag_strings = _strings(diagnostics)
    assert "secret-code-123" not in all_diag_strings
    assert "Guest John" not in all_diag_strings
    assert "Secret Guest Note" not in all_diag_strings


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {"clients": "not-a-mapping", "wifi": None},
        {"stats": {"site-1": None}},
        {"stats": {"site-1": {"device-1": {"uptime": 42}}}},
        {"vouchers": "x", "latest_vouchers": None},
        {"latest_vouchers": {"s": None}},
    ],
)
def test_redact_coordinator_data_tolerates_unexpected_shapes(data: Any) -> None:
    """Test redaction never raises on a snapshot that is not fully populated.

    A diagnostics download must still produce a report when the coordinator
    has not loaded yet, or when a section is missing or shaped unexpectedly.
    """
    assert _redact_coordinator_data(data) == data


def test_redact_coordinator_data_hides_thread_ids_and_tamper_user() -> None:
    """Thread network ids identify the network; userName names a person."""
    hub = {**copy.deepcopy(SAMPLE_ALARM_HUB), "_lastTamperUser": "Installer"}
    data = {
        "protect": {
            "link_stations": {"ls": copy.deepcopy(SAMPLE_THREAD_LINK_STATION)},
            "alarm_hubs": {"hub": hub},
            "events": {
                "alarmHubDeviceTamper": {
                    "e1": copy.deepcopy(SAMPLE_ALARM_HUB_TAMPER_EVENT)
                }
            },
        }
    }

    redacted = _redact_coordinator_data(data)

    network = redacted["protect"]["link_stations"]["ls"]["threadState"]["network"]
    for key in ("networkName", "panId", "extendedPanId"):
        assert network[key] == REDACTED
    assert network["role"] == "leader"
    assert network["channel"] == 15
    assert redacted["protect"]["alarm_hubs"]["hub"]["_lastTamperUser"] == REDACTED
    event = redacted["protect"]["events"]["alarmHubDeviceTamper"]["e1"]
    assert event["metadata"]["userName"] == REDACTED
    text = str(redacted)
    for secret in ("Installer", "Home Thread", "0011223344556677", "1a2b"):
        assert secret not in text


def test_redact_coordinator_data_redacts_external_arm_profile_pin() -> None:
    """External arm profiles keep title and state, but pin and pin_code are redacted."""
    data = {
        "protect": {
            "external_arm_profiles": {
                "profile_1": {
                    "id": "profile_1",
                    "title": "Perimeter",
                    "state": "disarmed",
                    "pin_code": "SECRET_PIN_1234",
                    "pin": "SECRET_PIN_5678",
                    "has_pin": True,
                    "alarm_ids": ["alarm_1"],
                    "nested": {
                        "pin_code": "NESTED_PIN_9999",
                        "pin": "NESTED_PIN_0000",
                        "pinCode": "CAMEL_PIN_1234",
                        "createdBy": "CAMEL_CREATOR",
                        "updatedBy": "CAMEL_UPDATER",
                    },
                }
            }
        }
    }

    redacted = _redact_coordinator_data(data)

    profile = redacted["protect"]["external_arm_profiles"]["profile_1"]
    assert profile["title"] == "Perimeter"
    assert profile["state"] == "disarmed"
    assert profile["pin_code"] == REDACTED
    assert profile["pin"] == REDACTED
    assert profile["nested"]["pin_code"] == REDACTED
    for field in ("pin", "pinCode", "createdBy", "updatedBy"):
        assert profile["nested"][field] == REDACTED
    assert "SECRET_PIN_1234" not in json.dumps(redacted)
    assert "SECRET_PIN_5678" not in json.dumps(redacted)
    assert "NESTED_PIN_9999" not in json.dumps(redacted)


async def test_diagnostics_public_export_redacts_external_arm_profile_identity(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Redact SDK user identifiers and PINs from cached records on export."""
    coordinator = init_integration.runtime_data.coordinator
    record = ExternalArmProfile.model_validate(
        {
            **SAMPLE_EXTERNAL_ARM_PROFILE,
            "created_by": "PROFILE_CREATOR_SENTINEL",
            "updated_by": "PROFILE_UPDATER_SENTINEL",
        }
    ).model_dump(by_alias=True)
    coordinator.data = with_protect_collection(
        coordinator.data,
        "external_arm_profiles",
        {
            "profile_1": {
                **record,
                "pin": "PROFILE_PIN_SENTINEL",
                "nested": {"pin_code": "NESTED_PIN_SENTINEL"},
            }
        },
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)

    prof = diagnostics["data"]["protect"]["external_arm_profiles"]["profile_1"]
    assert prof["title"] == record["title"]
    assert prof["state"] == record["state"]
    assert prof["created_by"] == REDACTED
    assert prof["updated_by"] == REDACTED
    assert prof["pin"] == REDACTED
    assert prof["nested"]["pin_code"] == REDACTED
    assert record["created_by"] == "PROFILE_CREATOR_SENTINEL"
    assert record["updated_by"] == "PROFILE_UPDATER_SENTINEL"
    raw_text = json.dumps(diagnostics, default=str)
    assert "PROFILE_CREATOR_SENTINEL" not in raw_text
    assert "PROFILE_UPDATER_SENTINEL" not in raw_text
    assert "PROFILE_PIN_SENTINEL" not in raw_text
    assert "NESTED_PIN_SENTINEL" not in raw_text


def test_redact_coordinator_data_keeps_siren_state_and_hides_ids() -> None:
    """A siren record keeps the state worth debugging and loses its identifier."""
    data = {"protect": {"sirens": {"siren_1": copy.deepcopy(SAMPLE_SIREN)}}}

    redacted = _redact_coordinator_data(data)

    siren = redacted["protect"]["sirens"]["siren_1"]
    assert siren["id"] == REDACTED
    assert siren["sirenStatus"] == {
        "isActive": False,
        "activatedAt": None,
        "duration": None,
    }
    assert siren["volume"] == 50
    assert siren["name"] == "Garage Siren"
    assert siren["state"] == "CONNECTED"


async def test_diagnostics_pseudonymizes_siren_mac(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """A siren's MAC reaches the report only as a placeholder."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_protect_collection(
        coordinator.data, "sirens", {"siren_1": copy.deepcopy(SAMPLE_SIREN)}
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)

    siren = diagnostics["data"]["protect"]["sirens"]["siren_1"]
    assert siren["mac"].startswith("**REDACTED-MAC-")
    assert siren["id"] == REDACTED
    assert "AABBCC000005" not in _strings(diagnostics)


async def test_diagnostics_redacts_unpunctuated_macs_anywhere(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Test an unpunctuated MAC is redacted under an unknown key or as a key.

    The controller is not consistent about punctuation, and the key list only
    knows the MAC fields that exist today. A bare twelve-hex value is an
    address wherever it turns up, and it is the same address as its punctuated
    form, so both have to reach the same placeholder.
    """
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        clients={
            "site-1": {
                "client-1": {
                    "macAddress": "AA:BB:CC:44:55:60",
                    # A field no model declares, holding the unpunctuated form.
                    "wiredUplinkMacAddress": "aabbcc445560",
                }
            }
        },
    )
    coordinator.data = with_sections(
        coordinator.data,
        devices={
            # Devices reported without an id are keyed by MAC, and nothing
            # guarantees the controller punctuates it.
            "site-1": {"aabbcc445560": {"name": "Hallway AP", "model": "U7-Pro"}}
        },
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)
    client = diagnostics["data"]["clients"]["site-1"]["client-1"]
    (device_key,) = diagnostics["data"]["devices"]["site-1"]

    assert client["wiredUplinkMacAddress"].startswith("**REDACTED-MAC-")
    assert device_key.startswith("**REDACTED-MAC-")
    # One address, one placeholder, whichever way it was written.
    assert client["wiredUplinkMacAddress"] == client["macAddress"] == device_key
    assert "aabbcc445560" not in _strings(diagnostics)


async def test_diagnostics_keeps_malformed_mac_values_distinct(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Test two unparsable values under MAC keys do not share a placeholder.

    The models accept any string for a MAC field. Canonicalizing by discarding
    everything that is not a hex character would make `not-a-mac` and `aac`
    the same value, which quietly rewrites the client-to-device relationships
    the placeholders exist to preserve.
    """
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        clients={
            "site-1": {
                "client-1": {"macAddress": "not-a-mac", "apMac": "aac"},
                "client-2": {"macAddress": "aac"},
            }
        },
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)
    clients = diagnostics["data"]["clients"]["site-1"]
    first = clients["client-1"]
    second = clients["client-2"]

    assert first["macAddress"] != first["apMac"]
    # The same unparsable value is still the same value.
    assert first["apMac"] == second["macAddress"]
    for value in (first["macAddress"], first["apMac"]):
        assert value.startswith("**REDACTED-MAC-")
    assert "not-a-mac" not in _strings(diagnostics)


async def test_diagnostics_placeholders_topology_uplink_mac(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """The copied legacy parent MAC is placeholdered like every other MAC."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        devices={
            "site-1": {
                "uuid-child": {
                    "name": "Ultra",
                    "macAddress": "58:d6:1f:00:00:02",
                    "topology": {
                        "legacy_type": "usw",
                        "uplink_mac": "28:70:4e:00:00:01",
                        "uplink_remote_port": 6,
                    },
                },
                "uuid-parent": {"name": "Core", "macAddress": "28:70:4e:00:00:01"},
            }
        },
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)
    devices = diagnostics["data"]["devices"]["site-1"]
    uplink_mac = devices["uuid-child"]["topology"]["uplink_mac"]

    assert uplink_mac.startswith("**REDACTED-MAC-")
    # Same MAC, same placeholder: the parent link stays traceable.
    assert uplink_mac == devices["uuid-parent"]["macAddress"]
    assert devices["uuid-child"]["topology"]["uplink_remote_port"] == 6
    assert "28:70:4e:00:00:01" not in _strings(diagnostics)


async def test_diagnostics_placeholders_client_links(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Client link MACs (keys and values) are placeholdered; VLAN stays."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        client_links={
            "site-1": {
                "8c:ed:e1:00:00:01": {
                    "sw_mac": "28:70:4e:00:00:01",
                    "sw_port": 14,
                    "vlan": 3,
                    "network_name": "Cameras",
                }
            }
        },
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)
    (link_key,) = diagnostics["data"]["client_links"]["site-1"]
    link = diagnostics["data"]["client_links"]["site-1"][link_key]

    assert link_key.startswith("**REDACTED-MAC-")
    assert link["sw_mac"].startswith("**REDACTED-MAC-")
    assert link["vlan"] == 3
    assert link["network_name"] == "Cameras"
    for raw in ("8c:ed:e1:00:00:01", "28:70:4e:00:00:01"):
        assert raw not in _strings(diagnostics)


def test_redact_coordinator_data_keeps_nvr_arm_mode_status() -> None:
    """An NVR record keeps the arm mode worth debugging and loses its identifier."""
    data = {
        "protect": {
            "nvrs": {
                "nvr_1": {
                    "id": "nvr_1",
                    "name": "UniFi Protect",
                    "armMode": {
                        "status": "breach",
                        "armProfileId": "arm_profile_away",
                        "armedAt": 1755916908659,
                        "willBeArmedAt": None,
                        "breachDetectedAt": 1755916999000,
                        "breachEventCount": 2,
                    },
                }
            }
        }
    }

    redacted = _redact_coordinator_data(data)

    nvr = redacted["protect"]["nvrs"]["nvr_1"]
    assert nvr["id"] == REDACTED
    assert nvr["armMode"] == data["protect"]["nvrs"]["nvr_1"]["armMode"]


@pytest.mark.parametrize("enabled", [True, False, None])
async def test_diagnostics_show_whether_the_global_alarm_manager_is_enabled(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
    *,
    enabled: bool | None,
) -> None:
    """The flag that hides the alarm panel is in the report, so it can be checked."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        protect={**coordinator.data["protect"], "global_alarm_manager": enabled},
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)

    assert diagnostics["data"]["protect"]["global_alarm_manager"] is enabled


async def test_diagnostics_redacts_port_forward_addresses(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations: None,
) -> None:
    """Test diagnostics redacts port forward IP addresses but preserves rule info."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        port_forwards={
            "site-1": {
                "pf-plex": port_forward_record(destination_ips=["203.0.113.8"]),
            }
        },
    )

    result = await async_get_config_entry_diagnostics(hass, init_integration)
    dumped = json.dumps(result, default=str)
    assert "192.168.1.50" not in dumped
    assert "198.51.100.0/24" not in dumped
    assert "203.0.113.7" not in dumped
    assert "203.0.113.8" not in dumped
    assert "Plex" in dumped
    assert "32400" in dumped
    assert "tcp_udp" in dumped


async def test_diagnostics_redacts_traffic_rule_targets(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations: None,
) -> None:
    """Test diagnostics redacts traffic rule target domains, IPs and MACs."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        traffic_rules={
            "site-1": {
                "tr-bedtime": traffic_rule_record(
                    ip_addresses=[
                        {
                            "ip_or_subnet": "203.0.113.9/32",
                            "ip_version": "v4",
                            "port_ranges": [],
                            "ports": [],
                        }
                    ]
                ),
            }
        },
    )

    result = await async_get_config_entry_diagnostics(hass, init_integration)
    dumped = json.dumps(result, default=str)
    assert "blocked.example" not in dumped
    assert "192.168.1.100" not in dumped
    assert "203.0.113.9" not in dumped
    assert "aa:bb:cc:dd:ee:01" not in dumped
    assert "Bedtime" in dumped
    assert "BLOCK" in dumped


async def test_diagnostics_redacts_nat_rule_addresses(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations: None,
) -> None:
    """Test diagnostics redacts NAT rule translated and filter addresses."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        nat_rules={
            "site-1": {
                "nat-dns": nat_rule_record(),
            }
        },
    )

    result = await async_get_config_entry_diagnostics(hass, init_integration)
    dumped = json.dumps(result, default=str)
    assert "192.0.2.53" not in dumped
    assert "192.0.2.54" not in dumped
    assert "All DNS to resolver" in dumped
    assert "DNAT" in dumped
    assert "tcp_udp" in dumped


async def test_diagnostics_redacts_static_route_targets(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations: None,
) -> None:
    """Test diagnostics redacts static route networks, next hops and gateway MACs."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        static_routes={
            "site-1": {
                "route-lab": static_route_record(
                    **{"static-route_nexthop": "192.0.2.1"}
                ),
            }
        },
    )

    result = await async_get_config_entry_diagnostics(hass, init_integration)
    dumped = json.dumps(result, default=str)
    assert "192.168.2.0/24" not in dumped
    assert "192.0.2.1" not in dumped
    assert "aa:bb:cc:dd:ee:ff" not in dumped
    assert "Lab" in dumped
    assert "interface-route" in dumped


async def test_diagnostics_redacts_vpn_client_credentials(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations: None,
) -> None:
    """
    Test diagnostics hides VPN credentials even when the data still holds them.

    The Config coordinator drops them before it stores a record; the export
    must not depend on that.
    """
    coordinator = init_integration.runtime_data.coordinator
    record = VpnClient.model_validate(
        vpn_client_record(new_console_field="fake-unknown-value")
    ).model_dump(by_alias=True)
    assert VPN_CLIENT_CREDENTIALS.items() <= record.items()
    coordinator.data = with_sections(
        coordinator.data, vpn_clients={"site-1": {"vpn-1": record}}
    )

    result = await async_get_config_entry_diagnostics(hass, init_integration)

    dumped = json.dumps(result, default=str)
    for secret in (
        *VPN_CLIENT_CREDENTIALS.values(),
        "fake-unknown-value",
        "192.0.2.9",
        "vpn.example.com",
    ):
        assert secret not in dumped
    assert result["data"]["vpn_clients"]["site-1"]["vpn-1"] == {
        **dict.fromkeys(record, REDACTED),
        "name": "Travel VPN",
        "purpose": "vpn-client",
        "vpn_type": "openvpn-client",
        "enabled": True,
        "openvpn_id": 1,
        "wireguard_id": None,
    }


def test_redact_coordinator_data_hides_malformed_vpn_clients() -> None:
    """Test a VPN client section of an unexpected shape is replaced whole."""
    redacted = _redact_coordinator_data(
        {"vpn_clients": {"site-1": "fake-secret", "site-2": {"vpn-1": ["fake"]}}}
    )
    assert redacted == {
        "vpn_clients": {"site-1": REDACTED, "site-2": {"vpn-1": REDACTED}}
    }
    assert _redact_coordinator_data(
        {"vpn_clients": [{"x_openvpn_password": "fake-secret"}]}
    ) == {"vpn_clients": REDACTED}


async def test_diagnostics_redacts_firewall_policy_filters(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations: None,
) -> None:
    """Test diagnostics redacts the nested address, domain and MAC filters."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        firewall_rules={
            "site-1": {
                "f1": {
                    "id": "f1",
                    "name": "Block cameras",
                    "enabled": True,
                    "source": {
                        "ipAddressFilter": {"items": [{"value": "10.3.3.3"}]},
                        "macAddressFilter": {"macAddresses": ["aa:bb:cc:dd:ee:01"]},
                    },
                    "destination": {
                        "domainFilter": {"domains": ["blocked.example"]},
                        "portFilter": {"items": [{"value": 443}]},
                    },
                }
            }
        },
    )

    result = await async_get_config_entry_diagnostics(hass, init_integration)
    dumped = json.dumps(result, default=str)
    assert "10.3.3.3" not in dumped
    assert "aa:bb:cc:dd:ee:01" not in dumped
    assert "blocked.example" not in dumped
    assert "Block cameras" in dumped
    assert "443" in dumped


async def test_diagnostics_redacts_policy_based_route_targets(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations: None,
) -> None:
    """Test diagnostics redacts policy-based route domains, ranges and next hop."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        policy_based_routes={
            "site-1": {
                "p1": {
                    "_id": "p1",
                    "description": "VPN",
                    "enabled": True,
                    "domains": [{"domain": "routed.example"}],
                    "ipRanges": [{"ip_start": "10.5.5.1"}],
                    "nextHop": "10.4.4.4",
                }
            }
        },
    )

    result = await async_get_config_entry_diagnostics(hass, init_integration)
    dumped = json.dumps(result, default=str)
    assert "routed.example" not in dumped
    assert "10.5.5.1" not in dumped
    assert "10.4.4.4" not in dumped
    assert "VPN" in dumped


async def test_diagnostics_anonymizes_dotted_client_mac(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations: None,
) -> None:
    """Test diagnostics anonymizes dotted client_mac in MAC_KEYS."""
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        traffic_rules={
            "site-1": {
                "tr-1": {
                    "_id": "tr-1",
                    "target_devices": [
                        {"client_mac": "aabb.ccdd.eeff", "type": "CLIENT"}
                    ],
                }
            }
        },
    )

    result = await async_get_config_entry_diagnostics(hass, init_integration)
    dumped = json.dumps(result, default=str)
    assert "aabb.ccdd.eeff" not in dumped
    rule = result["data"]["traffic_rules"]["site-1"]["tr-1"]
    assert rule["target_devices"][0]["client_mac"].startswith("**REDACTED-MAC-")


async def test_diagnostics_keeps_storage_mounts_readable(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """Test storage_mounts on console devices remain readable in diagnostics."""
    udm_storage = [
        {
            "mount_point": "/data",
            "name": "eMMC",
            "type": "eMMC",
            "size": 4143677440,
            "used": 1700257792,
        },
        {
            "mount_point": "/persistent",
            "name": "Backup",
            "type": "eMMC",
            "size": 2046640128,
            "used": 318767104,
        },
        {
            "mount_point": "/" + "tmp",
            "name": "Temporary",
            "type": "other",
            "size": 1073741824,
            "used": 1748992,
        },
    ]
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(
        coordinator.data,
        devices={
            "site-1": {
                "device-1": {
                    "id": "device-1",
                    "name": "Dream Machine Pro SE",
                    "model": "UDMPROSE",
                    "macAddress": "AA:BB:CC:77:88:99",
                    "storage_mounts": copy.deepcopy(udm_storage),
                }
            }
        },
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)

    device = diagnostics["data"]["devices"]["site-1"]["device-1"]
    assert device["storage_mounts"] == udm_storage


def test_diagnostics_shared_credentials_policy_invariants() -> None:
    """Verify shared credentials subset, aliases, x_* keys, and webhooks."""
    # Shared credentials must be a subset of TO_REDACT
    assert SENSITIVE_CREDENTIAL_KEYS.issubset(TO_REDACT)

    # Token aliases
    for key in ("accessToken", "access_token", "refreshToken", "refresh_token"):
        assert key in TO_REDACT

    # qr_code
    assert "qr_code" in TO_REDACT

    # Classic API x_* keys
    for key in (
        "x_passphrase",
        "x_authkey",
        "x_fingerprint",
        "x_iapp_key",
        "x_ssh_hostkey_fingerprint",
        "x_vwirekey",
    ):
        assert key in TO_REDACT

    # HA config and Access webhook constants
    assert CONF_API_KEY in TO_REDACT
    assert CONF_ACCESS_WEBHOOK_ID in TO_REDACT
    assert CONF_ACCESS_WEBHOOK_ENDPOINT_ID in TO_REDACT
    assert CONF_ACCESS_WEBHOOK_SECRET in TO_REDACT

    # Transport-only keys must NOT be globally in TO_REDACT (code/pin contextual)
    assert "code" not in TO_REDACT
    assert "pin" not in TO_REDACT
    assert "pin_code" not in TO_REDACT
    assert "pin_codes" not in TO_REDACT


async def test_diagnostics_exclude_network_facts(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations,
) -> None:
    """
    The frozen read-model records never reach the diagnostics payload.

    The MAC pass cannot walk into dataclasses, and the download encoder falls
    back to repr() for them, which would print raw MACs. The section repeats
    devices and stats, so it is dropped before redaction.
    """
    device_mac = "AA:BB:CC:12:34:56"
    lldp_mac = "aa:bb:cc:65:43:21"
    devices = {
        # A device the API listed without an id is keyed by its MAC.
        device_mac.lower(): {
            **SAMPLE_UDM_PRO_OVERVIEW,
            "id": device_mac.lower(),
            "macAddress": device_mac,
            "ports": [
                {
                    "idx": 1,
                    "name": f"Port to {lldp_mac}",
                    "lldp_table": [{"chassis_id": lldp_mac}],
                }
            ],
        }
    }
    stats = {device_mac.lower(): dict(SAMPLE_UDM_PRO_STATS)}
    facts = frozen({"site-1": build_site_network_facts(devices, stats)})
    coordinator = init_integration.runtime_data.coordinator
    coordinator.data = with_sections(coordinator.data, devices={"site-1": devices})
    coordinator.data = with_sections(coordinator.data, stats={"site-1": stats})
    coordinator.data = with_sections(coordinator.data, **{NETWORK_FACTS_KEY: facts})
    before = copy.deepcopy({"devices": devices, "stats": stats})

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)

    assert NETWORK_FACTS_KEY not in diagnostics["data"]
    # HA's strict encoder has no repr() fallback, so an opaque record fails it.
    strict = json.dumps(diagnostics, cls=JSONEncoder)
    downloaded = json.dumps(diagnostics, cls=ExtendedJSONEncoder)
    for raw in (device_mac, device_mac.lower(), lldp_mac, lldp_mac.upper()):
        assert raw not in strict
        assert raw not in downloaded
    assert coordinator.data[NETWORK_FACTS_KEY] is facts
    assert {"devices": devices, "stats": stats} == before
    # The raw sections are still there, with anonymised MACs.
    (device,) = diagnostics["data"]["devices"]["site-1"].values()
    assert device["macAddress"] != device_mac
    assert device["name"] == "UDM-Pro"
    assert diagnostics["data"]["stats"]["site-1"]


# --- Access diagnostics ------------------------------------------------------

# Verify Access diagnostics never export tokens, PINs, secrets or identifiers.

TOKEN = "access-token-7c1e9a"  # noqa: S105
SECRET = "whsec-diagnostic-5d2b"  # noqa: S105
WEBHOOK_ID = "hook-diagnostic-93af"
ENDPOINT_ID = "endpoint-diagnostic-4e10"
PIN_HASH = "pinhash-diagnostic-88ab"
PIN = "27183141"
USER_ID = "user-diagnostic-0c9d"
EMAIL = "person.private@example.invalid"
MAC_ID = "e4388386be1d"


def _raw_door() -> dict[str, Any]:
    """Return a door payload with the verified field names."""
    return {
        "id": "door-diagnostic-1",
        "name": "Main Door",
        "full_name": "HQ Main Door",
        "floor_id": "floor-diagnostic-1",
        "type": "door",
        "is_bind_hub": True,
        "door_lock_relay_status": "lock",
        "door_position_status": "close",
    }


def _raw_device() -> dict[str, Any]:
    """Return a device payload with the verified field names."""
    return {
        "id": MAC_ID,
        "name": "Reader Lobby",
        "full_name": "Lobby Reader",
        "type": "UA-G2-PRO",
        "location_id": "door-diagnostic-1",
    }


def _raw_user() -> dict[str, Any]:
    """Return a user payload with PIN and identity fields filled."""
    return {
        "id": USER_ID,
        "first_name": "Pat",
        "last_name": "Private",
        "full_name": "Pat Private",
        "alias": "ppriv",
        "user_email": EMAIL,
        "status": "ACTIVE",
        "pin_code": {"token": PIN_HASH},
        "access_policy_ids": ["policy-diagnostic-1"],
    }


def _coordinator() -> MagicMock:
    """Return a coordinator stand-in carrying records built from real models."""
    coordinator = MagicMock()
    door = _door_record(AccessDoor.model_validate(_raw_door()))
    device = _device_record(AccessDevice.model_validate(_raw_device()))
    coordinator.data = {
        "doors": {door["id"]: door} if door else {},
        "devices": {device["id"]: device} if device else {},
        "emergency": {"lockdown": False, "evacuation": True},
    }
    coordinator.auth_failed = False
    coordinator.webhook_active = True
    coordinator.feature_available = MagicMock(return_value=True)
    return coordinator


def test_access_summary_reports_capability_and_auth_state() -> None:
    """Auth state, webhook state and feature capability are exported."""
    summary = _access_diagnostics(_coordinator())
    assert summary["auth_failed"] is False
    assert summary["webhook_active"] is True
    assert summary["features"] == {
        "doors": True,
        "devices": True,
        "emergency": True,
    }
    assert summary["snapshot"]["emergency"] == {"lockdown": False, "evacuation": True}


def test_access_summary_removes_identifiers_and_keeps_names() -> None:
    """IDs go; door and device names stay so the report stays readable."""
    summary = _access_diagnostics(_coordinator())
    text = json.dumps(summary)
    assert "door-diagnostic-1" not in text
    assert MAC_ID not in text
    assert "Main Door" in text
    assert "Reader Lobby" in text


def test_access_summary_handles_missing_data() -> None:
    """Before the first refresh there is no snapshot to export."""
    coordinator = _coordinator()
    coordinator.data = None
    summary = _access_diagnostics(coordinator)
    assert summary["snapshot"] == {"doors": [], "devices": [], "emergency": None}


def test_real_user_serialization_is_fully_redacted() -> None:
    """A user dumped from the real model leaks no PIN, identity or account ID."""
    user = AccessUser.model_validate(_raw_user()).model_dump(by_alias=True)
    redacted = async_redact_data({"users": [user]}, ACCESS_TO_REDACT)
    text = json.dumps(redacted, default=str)
    for value in (
        PIN_HASH,
        USER_ID,
        EMAIL,
        "Pat Private",
        "ppriv",
        "policy-diagnostic-1",
    ):
        assert value not in text
    assert PIN_HASH not in str(redacted)


def test_entry_export_hides_token_and_webhook_state() -> None:
    """Stored token, receiver ID, endpoint ID and signing secret are redacted."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Main",
        data={
            CONF_ACCESS_TOKEN: TOKEN,
            CONF_ACCESS_WEBHOOK_ID: WEBHOOK_ID,
            CONF_ACCESS_WEBHOOK_ENDPOINT_ID: ENDPOINT_ID,
            CONF_ACCESS_WEBHOOK_SECRET: SECRET,
        },
        options={"access_webhook": True},
    )
    text = json.dumps(async_redact_data(entry.as_dict(), TO_REDACT))
    for value in (TOKEN, WEBHOOK_ID, ENDPOINT_ID, SECRET):
        assert value not in text
    assert "access_webhook" in text


def _runtime(access_coordinator: MagicMock | None) -> SimpleNamespace:
    """Return an entry runtime whose only optional coordinator is Access."""
    facade = SimpleNamespace(data={}, network_client=None, protect_client=None)
    return SimpleNamespace(
        coordinator=facade,
        protect_coordinator=None,
        innerspace_coordinator=None,
        site_manager_coordinator=None,
        mobility_coordinator=None,
        access_coordinator=access_coordinator,
    )


@pytest.mark.parametrize("configured", [True, False])
async def test_public_export_includes_access_only_when_configured(
    hass: HomeAssistant, *, configured: bool
) -> None:
    """The whole download carries Access state, redacted, only when Access runs."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Main",
        data={
            CONF_ACCESS_TOKEN: TOKEN,
            CONF_ACCESS_WEBHOOK_ID: WEBHOOK_ID,
            CONF_ACCESS_WEBHOOK_ENDPOINT_ID: ENDPOINT_ID,
            CONF_ACCESS_WEBHOOK_SECRET: SECRET,
        },
        options={"access_webhook": True},
    )
    entry.add_to_hass(hass)
    entry.runtime_data = _runtime(_coordinator() if configured else None)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert ("access" in diagnostics) is configured
    assert diagnostics["entry"]["title"] == "Main"
    assert diagnostics["entry"]["data"][CONF_ACCESS_TOKEN] == REDACTED
    if not configured:
        return
    access = diagnostics["access"]
    assert access["auth_failed"] is False
    assert access["webhook_active"] is True
    assert access["features"] == {"doors": True, "devices": True, "emergency": True}
    text = json.dumps(diagnostics, default=str)
    for value in (TOKEN, WEBHOOK_ID, ENDPOINT_ID, SECRET, "door-diagnostic-1", MAC_ID):
        assert value not in text
    assert "Main Door" in text
    assert "Reader Lobby" in text
    assert "access_webhook" in text


# --- Carrier Fabric diagnostics ----------------------------------------------

# Tests for Carrier Fabric diagnostics.


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_carrier_fabric_diagnostics_redaction(hass: HomeAssistant) -> None:
    """Test Carrier Fabric diagnostics exports allowlisted fields and redacts PII."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="carrier_test_entry",
        unique_id="carrier_org_999",
        data={
            "connection_type": CONNECTION_TYPE_CARRIER_FABRIC,
            CONF_API_KEY: "secret_isp_key",
            CONF_CARRIER_ORG_ID: "org_999",
        },
    )
    entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.last_update_success = True
    mock_coord.last_exception = None

    # Coordinator data with sensitive subscriber and plan information,
    # plus injected forbidden fields
    subscribers_data = {
        "sub-uuid-1": {
            "id": "sub-uuid-1",
            "orgId": "org_999",
            "planId": "plan-1",
            "name": "Alice RealName",
            "subscriberNumber": "SUB-12345",
            "state": "installed",
            "suspended": False,
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-02T00:00:00Z",
            "activatedAt": "2026-01-01T12:00:00Z",
            "suspendedAt": None,
            # Injected forbidden fields
            "email": "alice@example.com",
            "notes": "VIP customer",
            "serviceAddress": "123 Main St",
            "metadata": {"router_sn": "XYZ789"},
            "suspendReason": "None",
            "hostId": "host-abc-123",
        }
    }

    service_plans_data = {
        "plan-1": {
            "id": "plan-1",
            "orgId": "org_999",
            "name": "Fiber 500",
            "status": "active",
            "downloadMbps": 500,
            "uploadMbps": 500,
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-02T00:00:00Z",
            "archivedAt": None,
            "extraInternalField": "omit_this",
            # Injected forbidden fields
            "notes": "Confidential plan notes",
            "metadata": {"discount_tier": 2},
        }
    }

    summary_data = {
        "total_subscribers": 1,
        "suspended_subscribers": 0,
        "provisioned_subscribers": 0,
        "installed_subscribers": 1,
        "unassigned_subscribers": 0,
        "pending_assignment_subscribers": 0,
        "active_service_plans": 1,
    }

    mock_coord.data = {
        "org_id": "org_999",
        "summary": summary_data,
        "service_plans": service_plans_data,
        "subscribers": subscribers_data,
    }

    entry.runtime_data = CarrierFabricData(
        client=MagicMock(),
        coordinator=mock_coord,
    )

    diag = await async_get_config_entry_diagnostics(hass, entry)

    # 1. API key redacted in entry
    assert diag["entry"]["data"][CONF_API_KEY] == "**REDACTED**"

    # 2. Coordinator status
    assert diag["coordinator"]["last_update_success"] is True
    assert diag["coordinator"]["last_exception_type"] is None

    # 3. Top-level summary
    assert diag["summary"] == summary_data

    # 4. Coordinator data structure
    data = diag["data"]
    assert data["org_id"] == "org_999"
    assert data["summary"] == summary_data

    # 5. Service plans: allowlist kept, everything else absent
    plan = data["service_plans"]["plan-1"]
    assert plan["id"] == "plan-1"
    assert plan["name"] == "Fiber 500"
    assert plan["downloadMbps"] == 500
    assert "extraInternalField" not in plan
    assert "notes" not in plan
    assert "metadata" not in plan

    # 6. Subscribers: id/state/planId kept, name and number redacted, the
    # non-allowlisted fields are absent rather than redacted
    sub = data["subscribers"]["sub-uuid-1"]
    assert sub["id"] == "sub-uuid-1"
    assert sub["orgId"] == "org_999"
    assert sub["planId"] == "plan-1"
    assert sub["state"] == "installed"
    assert sub["suspended"] is False
    assert sub["createdAt"] == "2026-01-01T00:00:00Z"
    assert sub["name"] == "**REDACTED**"
    assert sub["subscriberNumber"] == "**REDACTED**"
    for dropped in (
        "email",
        "notes",
        "serviceAddress",
        "metadata",
        "suspendReason",
        "hostId",
    ):
        assert dropped not in sub


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_carrier_fabric_diagnostics_exception_reported(
    hass: HomeAssistant,
) -> None:
    """Test Carrier Fabric diagnostics captures last exception type."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="carrier_test_entry_2",
        unique_id="carrier_org_888",
        data={
            "connection_type": CONNECTION_TYPE_CARRIER_FABRIC,
            CONF_API_KEY: "secret_isp_key",
        },
    )
    entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.last_update_success = False
    mock_coord.last_exception = TimeoutError("Connection timed out")
    mock_coord.data = {}

    entry.runtime_data = CarrierFabricData(
        client=MagicMock(),
        coordinator=mock_coord,
    )

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["coordinator"]["last_update_success"] is False
    assert diag["coordinator"]["last_exception_type"] == "TimeoutError"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_carrier_fabric_diagnostics_drops_non_allowlisted_nested_data(
    hass: HomeAssistant,
) -> None:
    """A non-allowlisted nested object never reaches the export, whatever its keys."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="carrier_test_entry_nested",
        unique_id="carrier_org_nested",
        data={
            "connection_type": CONNECTION_TYPE_CARRIER_FABRIC,
            CONF_API_KEY: "secret_isp_key",
            CONF_CARRIER_ORG_ID: "org_nested",
        },
    )
    entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.last_update_success = True
    mock_coord.last_exception = None
    mock_coord.data = {
        "org_id": "org_nested",
        "summary": {},
        "service_plans": {
            "plan-nested": {
                "id": "plan-nested",
                "name": "Fiber 100",
                "contacts": [{"phone": "+1 555 0100"}],
            }
        },
        "subscribers": {
            "sub-uuid-nested": {
                "id": "sub-uuid-nested",
                "orgId": "org_nested",
                "planId": "plan-nested",
                "name": "Bob Test",
                "subscriberNumber": "SUB-9",
                "state": "provisioned",
                "unrecognized_top_level_key": "should_be_dropped",
                # Keys no forbidden-field list would ever name
                "contacts": [{"phone": "+1 555 0101"}],
                "custom_details": {"safe_info": "public_val", "pager": "12345"},
            }
        },
    }
    entry.runtime_data = CarrierFabricData(
        client=MagicMock(),
        coordinator=mock_coord,
    )

    diag = await async_get_config_entry_diagnostics(hass, entry)
    sub = diag["data"]["subscribers"]["sub-uuid-nested"]

    # Allowlisted PII is redacted, other allowlisted fields are kept
    assert sub["name"] == "**REDACTED**"
    assert sub["subscriberNumber"] == "**REDACTED**"
    assert sub["id"] == "sub-uuid-nested"
    assert sub["state"] == "provisioned"

    # Anything outside the allowlist is absent, nested or not
    assert set(sub) == {"id", "orgId", "planId", "name", "subscriberNumber", "state"}
    assert "+1 555 0101" not in repr(diag)
    assert "+1 555 0100" not in repr(diag)
    assert "12345" not in repr(diag)
    assert diag["data"]["service_plans"]["plan-nested"] == {
        "id": "plan-nested",
        "name": "Fiber 100",
    }


# --- Mobility diagnostics ----------------------------------------------------

# Tests for the privacy-safe UniFi Mobility diagnostics summary.

# Everything identifying in the spec examples: names, ids, addresses, the
# carrier, the SSID, VPN and rule names, and the GPS fix.
_PRIVATE_VALUES = [
    WORKSPACE_ID,
    PENDING_WORKSPACE_ID,
    OFFICE_ROUTER_ID,
    BRANCH_ROUTER_ID,
    "Headquarters",
    "Invited Workspace",
    "Office Router",
    "Branch Router",
    "00:1A:2B:3C:4D:5E",
    "AA:BB:CC:DD:EE:FF",
    "203.0.113.42",
    "192.168.1.1",
    "AT&T",
    "UniFi-LTE",
    "Branch-Private",
    "HQ-VPN",
    "Block-IoT-Outbound",
    "37.7749",
    "-122.4194",
    "1709712000000",
]


def _entry(entry_id: str, console_id: str, connection_type: str) -> MockConfigEntry:
    """Return a config entry on the shared test key."""
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            "connection_type": connection_type,
            "console_id": console_id,
            "api_key": "cloud-key",
            "host": "https://192.0.2.1",
        },
        unique_id=console_id,
        entry_id=entry_id,
    )


async def _load(hass: HomeAssistant, *entries: MockConfigEntry) -> None:
    """Add the entries and set up the domain, which loads all of them."""
    for entry in entries:
        entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entries[0].entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.usefixtures(
    "mock_network_client",
    "mock_protect_client",
    "mock_site_manager_client",
    "enable_custom_integrations",
)
async def test_mobility_diagnostics_are_counts_only(
    hass: HomeAssistant, mock_mobility_client: MagicMock
) -> None:
    """The summary explains Mobility health without exposing the account."""
    serve_spec_examples(mock_mobility_client)
    entry = _entry("01REMOTE", "console", "remote")
    await _load(hass, entry)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["mobility"] == {
        "owner": True,
        "access": "granted",
        "last_update_success": True,
        "last_error_type": None,
        "update_interval_seconds": 300,
        "updated_at": diagnostics["mobility"]["updated_at"],
        "workspaces": {"total": 2, "by_status": {"ACTIVE": 1, "PENDING": 1}},
        "devices": {
            "total": 2,
            "by_state": {"CONNECTED": 1, "DISCONNECTED": 1},
            "by_model": {"UMR": 1, "UMR Ultra": 1},
            "with_location": 1,
            "detail_unavailable": 0,
        },
    }
    dump = json.dumps(diagnostics, default=str)
    leaked = [value for value in _PRIVATE_VALUES if value in dump]
    assert leaked == []


@pytest.mark.usefixtures(
    "mock_network_client",
    "mock_protect_client",
    "mock_site_manager_client",
    "enable_custom_integrations",
)
async def test_unexpected_api_values_are_bucketed(
    hass: HomeAssistant, mock_mobility_client: MagicMock
) -> None:
    """Values outside the published enums cannot carry free text out."""
    examples = serve_spec_examples(mock_mobility_client)
    workspaces = copy.deepcopy(WORKSPACES)
    workspaces[1]["status"] = "Private Workspace Label"
    examples.list_workspaces.return_value = workspaces
    summaries = copy.deepcopy(DEVICE_SUMMARIES)
    summaries[1].update(state="Custom state", model="Prototype Serial 1234")

    async def list_devices(workspace_id: str) -> list[dict[str, Any]]:
        return summaries if workspace_id == WORKSPACE_ID else []

    async def get_device(workspace_id: str, device_id: str) -> dict[str, Any]:
        if device_id == OFFICE_ROUTER_ID:
            return copy.deepcopy(OFFICE_ROUTER_DETAIL)
        msg = "upstream_error"
        raise UniFiResponseError(msg, status_code=500)

    mock_mobility_client.list_devices.side_effect = list_devices
    mock_mobility_client.get_device.side_effect = get_device
    entry = _entry("01REMOTE", "console", "remote")
    await _load(hass, entry)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    mobility = diagnostics["mobility"]
    assert mobility["workspaces"]["by_status"] == {"ACTIVE": 1, "other": 1}
    assert mobility["devices"]["by_state"] == {"CONNECTED": 1, "other": 1}
    assert mobility["devices"]["by_model"] == {"UMR": 1, "other": 1}
    assert mobility["devices"]["detail_unavailable"] == 1
    dump = json.dumps(diagnostics, default=str)
    for private in ("Private Workspace Label", "Custom state", "Prototype Serial"):
        assert private not in dump


@pytest.mark.usefixtures(
    "mock_network_client",
    "mock_protect_client",
    "mock_site_manager_client",
    "enable_custom_integrations",
)
async def test_only_the_owner_reports_a_mobility_summary(
    hass: HomeAssistant, mock_mobility_client: MagicMock
) -> None:
    """A second entry on the key says it is not the owner; local entries say nothing."""
    serve_spec_examples(mock_mobility_client)
    owner = _entry("01A", "console-a", "remote")
    second = _entry("01B", "console-b", "remote")
    local = _entry("01C", "console-c", "local")
    await _load(hass, owner, second, local)

    owner_diagnostics = await async_get_config_entry_diagnostics(hass, owner)
    second_diagnostics = await async_get_config_entry_diagnostics(hass, second)
    local_diagnostics = await async_get_config_entry_diagnostics(hass, local)

    assert owner_diagnostics["mobility"]["owner"] is True
    assert second_diagnostics["mobility"] == {"owner": False}
    assert "mobility" not in local_diagnostics


@pytest.mark.parametrize("owner_present", [False, True])
async def test_innerspace_sanitised_probe_refresh_and_image_evidence(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    *,
    owner_present: bool,
) -> None:
    """Evidence remains useful without an owner and cannot export raw metadata."""
    runtime = init_integration.runtime_data
    runtime.innerspace_probe = {
        "status": "auth_failed",
        "endpoint": "project",
        "http_status": 403,
        "error_type": "UniFiAuthenticationError",
        "error_category": "forbidden",
        "key_accepted_elsewhere": True,
    }
    failure = {
        "endpoint": "inventory",
        "http_status": 502,
        "error_type": "UniFiResponseError",
        "error_category": "http_error",
    }
    snapshot = normalize_innerspace_snapshot(
        floor_plans=[
            InnerSpaceFloorPlan.model_validate(
                {
                    "id": "sensitive-plan",
                    "image_url": "https://private.example/secret.png",
                    "image_filename": "secret.png",
                }
            ),
            InnerSpaceFloorPlan(id="blank-plan"),
        ],
        access_points=[
            InnerSpaceAccessPoint.model_validate(
                {
                    "id": "sensitive-ap",
                    "mac": "de:ad:be:ef:12:34",
                }
            )
        ],
    )
    runtime.innerspace_coordinator = (
        SimpleNamespace(data=snapshot, refresh_failure=failure)
        if owner_present
        else None
    )
    runtime.coordinator.data = with_sections(
        runtime.coordinator.data,
        innerspace=snapshot,
    )
    exported = await async_get_config_entry_diagnostics(hass, init_integration)
    section = exported["innerspace"]
    assert section["probe"] == runtime.innerspace_probe
    assert section["innerspace_owner_present"] is owner_present
    assert section["refresh_failure"] == (failure if owner_present else None)
    assert section["counts"]["floor_plans_with_image_url"] == 1
    assert [
        (plan["has_image_url"], plan["has_image_filename"])
        for plan in section["floor_plans"]
    ] == [(True, True), (False, False)]
    text = json.dumps(exported, cls=ExtendedJSONEncoder)
    for value in (
        "sensitive-plan",
        "blank-plan",
        "private.example",
        "secret.png",
        "de:ad:be:ef:12:34",
        init_integration.data[CONF_API_KEY],
        init_integration.data.get("host", "synthetic-host"),
        "Headers missing",
        "Access denied",
        "response_body",
    ):
        assert value not in text
    assert "**REDACTED-MAC-" in text


async def test_innerspace_diagnostics_falls_back_to_explicit_owner(
    hass: HomeAssistant,
) -> None:
    """A missing facade section still exposes the owner's refresh evidence."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.runtime_data = _runtime(None)
    entry.runtime_data.innerspace_coordinator = SimpleNamespace(
        data=normalize_innerspace_snapshot(), refresh_failure=None
    )
    section = (await async_get_config_entry_diagnostics(hass, entry))["innerspace"]
    assert section["innerspace_owner_present"] is True
    assert section["refresh_failure"] is None
    assert section["probe"] == {}


async def test_internet_activity_status_diagnostics_privacy_and_structure(
    hass: HomeAssistant,
) -> None:
    """Assert internet_activity_status in diagnostics preserves privacy,
    bounded counts, and allowlist."""
    raw_status = {
        "site_secret_alpha_999": {
            "source": "modern",
            "reason": "ok",
            "counts": {"day": {"received": 24, "usable": 24, "skipped": 0}},
            "raw_site_id": "site_secret_alpha_999",
            "timestamps": [1700000000000],
            "rx_bytes": 123456789,
        },
        "site_secret_beta_888": {
            "source": "legacy",
            "reason": "no_usable_buckets",
            "counts": {"5minutes": {"received": 12, "usable": 0, "skipped": 12}},
            "tx_bytes": 987654321,
        },
    }
    entry = MockConfigEntry(domain=DOMAIN)
    entry.runtime_data = _runtime(None)
    entry.runtime_data.coordinator = SimpleNamespace(
        data={"internet_activity_status": raw_status},
        network_client=None,
        protect_client=None,
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    status_diag = diagnostics["internet_activity_status"]

    assert isinstance(status_diag, list)
    assert len(status_diag) == 2

    # Ensure raw site IDs and bytes/timestamps are NOT exposed
    diag_str = str(status_diag)
    assert "site_secret_alpha_999" not in diag_str
    assert "site_secret_beta_888" not in diag_str
    assert "123456789" not in diag_str
    assert "987654321" not in diag_str
    assert "raw_site_id" not in diag_str

    # Check generic site_index and safe allowlisted fields
    site0 = status_diag[0]
    assert site0["site_index"] == 0
    assert site0["source"] in ("modern", "legacy")
    assert site0["reason"] in ("ok", "no_usable_buckets")
    assert set(site0.keys()) == {"site_index", "source", "reason", "counts"}


async def test_internet_activity_status_diagnostics_missing_facade_defaults_gracefully(
    hass: HomeAssistant,
) -> None:
    """Assert internet_activity_status defaults gracefully when missing from facade."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.runtime_data = _runtime(None)
    entry.runtime_data.coordinator = SimpleNamespace(
        data={},
        network_client=None,
        protect_client=None,
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["internet_activity_status"] == []


def test_internet_activity_status_diagnostics_malformed_and_bounded() -> None:
    """Malformed entries are skipped, unknown labels collapse, counts are bounded."""
    raw_status: Any = {
        "site_a": {
            "source": "site_a-secret-source",
            "reason": "site_a-secret-reason",
            "counts": {
                "DAY": {
                    "received": True,
                    "usable": "site_a-secret-count",
                    "skipped": -5,
                },
                "5minutes": {
                    "received": MAX_DIAGNOSTICS_COUNT + 1,
                    "usable": float("inf"),
                    "skipped": float("nan"),
                },
                "unknown_label": {"received": 1},
                "not_a_mapping": "site_a-secret-metrics",
            },
        },
        "site_b": "site_b-secret-entry",
        "site_c": {
            "source": "legacy",
            "reason": "ok",
            "counts": "site_c-secret-counts",
        },
    }

    summaries = build_internet_activity_status_diagnostics(raw_status)

    assert len(summaries) == 2
    summary = summaries[0]
    assert summary["site_index"] == 0
    assert summary["source"] == "other"
    assert summary["reason"] == "other"
    assert summary["counts"]["DAY"] == {"received": 0, "usable": 0, "skipped": 0}
    assert summary["counts"]["5minutes"] == {
        "received": MAX_DIAGNOSTICS_COUNT,
        "usable": 0,
        "skipped": 0,
    }
    assert summary["counts"]["other"] == {"received": 1, "usable": 0, "skipped": 0}
    assert "not_a_mapping" not in summary["counts"]
    assert summaries[1]["site_index"] == 2
    assert summaries[1]["source"] == "legacy"
    assert summaries[1]["counts"] == {}
    rendered = str(summaries)
    assert "site_a-secret" not in rendered
    assert "site_b-secret" not in rendered
    assert "site_c-secret" not in rendered


def test_internet_activity_status_diagnostics_non_mapping() -> None:
    """A non-mapping status section exports nothing."""
    assert build_internet_activity_status_diagnostics(None) == []
    assert build_internet_activity_status_diagnostics("not-a-mapping") == []


def test_diagnostics_redacts_classic_device_id_on_network_led() -> None:
    """Export the LED mode without the device's classic write identifier."""
    raw = {
        "devices": {
            "site": {"ap": {"led_device_id": "classic-ap-id", "led_override": "off"}}
        }
    }
    record = _redact_coordinator_data(raw)["devices"]["site"]["ap"]
    assert record == {"led_device_id": REDACTED, "led_override": "off"}
    assert raw["devices"]["site"]["ap"]["led_device_id"] == "classic-ap-id"


async def test_diagnostics_includes_privacy_safe_config_section_failures(
    hass: HomeAssistant,
) -> None:
    """Diagnostics includes section failures with site_index and no raw site IDs."""
    summary_payload = [
        {
            "section": "firewall_rules",
            "site_index": 0,
            "error_category": "UniFiResponseError(500)",
            "status_code": 500,
            "consecutive_failures": 3,
            "backoff_active": True,
            "stale_data_retained": True,
        }
    ]
    entry = MockConfigEntry(domain=DOMAIN)
    entry.runtime_data = _runtime(None)
    entry.runtime_data.config_coordinator = SimpleNamespace(
        section_failure_summary=lambda: summary_payload
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["config_section_failures"] == summary_payload


async def test_diagnostics_config_section_failures_defaults_empty(
    hass: HomeAssistant,
) -> None:
    """Diagnostics defaults config_section_failures to [] without config coordinator."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.runtime_data = _runtime(None)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["config_section_failures"] == []


# --- WAN derived diagnostics (#591) ------------------------------------------


async def test_diagnostics_wan_derived_end_to_end_summary_and_redaction(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    enable_custom_integrations: Any,
) -> None:
    """End-to-end diagnostics exports redacted wan_derived per gateway only."""
    gateway_mac = SAMPLE_UDM_PRO_OVERVIEW_API["macAddress"]
    legacy_gateway = {
        "mac": gateway_mac,
        "type": "udm",
        "uplink": {
            "ip": "198.51.100.10",
            "ip6": "2001:db8:1::10",
            "name": "eth8",
            "up": True,
        },
        "wan1": {
            "ip": "198.51.100.10",
            "ip6": "2001:db8:1::10",
            "ifname": "eth8",
            "up": True,
            "mac": "AA:BB:CC:DD:EE:01",
            "comment": "Primary Fiber Secret Comment",
        },
        "wan2": {
            "ip": "203.0.113.20",
            "ifname": "eth9",
            "up": False,
            "mac": "AA:BB:CC:DD:EE:02",
        },
        "last_wan_status": {"WAN": "online", "WAN2": "online"},
        "last_wan_interfaces": {
            "WAN": {"ip": "198.51.100.10", "alive": True},
            "WAN2": {"ip": "203.0.113.20", "alive": True},
        },
        "geo_info": {
            "WAN": {
                "isp_name": "FiberCo Secret ISP",
                "isp_organization": "FiberCo Residential LLC",
                "asn": 64512,
                "city": "Secretville",
                "country_name": "Wonderland",
                "latitude": 30.2672,
                "longitude": -97.7431,
            },
            "WAN2": {
                "isp_name": "BackupISP",
                "asn": "64513",
            },
        },
        "speedtest-status": {
            "xput_download": 942.5,
            "xput_upload": 488.2,
            "latency": 8.4,
            "rundate": 1700000000,
            "source_interface": "if!eth8",
            "server": {
                "provider": "Speedtest Secret Provider",
                "provider_url": "https://speedtest.secret.example:8080/upload.php",
                "city": "ServerCity",
                "country": "ServerCountry",
                "cc": "SC",
                "lat": 30.5,
                "lon": -97.5,
            },
        },
    }

    network = autospec_client(UniFiNetworkClient)
    seed_network_client(network)
    network.devices.get_all.return_value = [
        copy.deepcopy(SAMPLE_UDM_PRO_OVERVIEW_API),
        copy.deepcopy(SAMPLE_PDU_DEVICE),
    ]
    network.devices.get_statistics.return_value = copy.deepcopy(SAMPLE_UDM_PRO_STATS)
    network.devices.get_legacy_site_devices.return_value = [
        legacy_gateway,
        copy.deepcopy(SAMPLE_PDU_LEGACY_DEVICE),
    ]
    protect = autospec_client(UniFiProtectClient)
    seed_protect_client(protect)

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

    diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)

    assert diagnostics["wan_derived"] == [
        {
            "site_index": 0,
            "gateway_index": 0,
            "active_wan": {
                "key": "WAN1",
                "match_source": "uplink_ip",
            },
            "wan_count": 2,
            "multi_wan": True,
            "wan_internet_reachable": True,
            "has_wan_ipv4": True,
            "has_wan_ipv6": True,
            "wans": [
                {
                    "key": "wan",
                    "canonical_id": "WAN1",
                    "up": True,
                    "alive": True,
                    "connected": True,
                    "has_ipv4": True,
                    "has_ipv6": True,
                    "has_geo": True,
                },
                {
                    "key": "wan2",
                    "canonical_id": "WAN2",
                    "up": False,
                    "alive": True,
                    "connected": False,
                    "has_ipv4": True,
                    "has_ipv6": False,
                    "has_geo": True,
                },
            ],
            "local_geo": {
                "available": True,
                "wan_keys": ["WAN1", "WAN2"],
                "active_wan_available": True,
                "fields_present": {
                    "isp_name": True,
                    "isp_organization": True,
                    "asn": True,
                    "city": True,
                    "country_name": True,
                },
            },
            "speedtest": {
                "available": True,
                "source": "speedtest_status",
                "v2_speedtest_supported": True,
                "targeted_speedtest_supported": None,
                "in_progress": False,
                "per_wan_keys": ["WAN1"],
                "has_download": True,
                "has_upload": True,
                "has_ping": True,
                "has_last_run": True,
                "has_source_interface": True,
                "has_server": True,
                "server_fields_present": {
                    "provider": True,
                    "provider_url": True,
                    "city": True,
                    "country": True,
                },
            },
        }
    ]

    # Nothing sensitive may appear anywhere in wan_derived OR in the full report.
    wan_derived_dump = json.dumps(diagnostics["wan_derived"], default=str)
    full_dump = json.dumps(diagnostics, default=str)
    for sensitive in (
        "198.51.100.10",
        "203.0.113.20",
        "2001:db8:1::10",
        gateway_mac,
        "AA:BB:CC:DD:EE:01",
        "AA:BB:CC:DD:EE:02",
        "FiberCo Secret ISP",
        "FiberCo Residential LLC",
        "64512",
        "64513",
        "Secretville",
        "Wonderland",
        "BackupISP",
        "Speedtest Secret Provider",
        "https://speedtest.secret.example:8080/upload.php",
        "speedtest.secret.example",
        "ServerCity",
        "ServerCountry",
        mock_config_entry.data[CONF_API_KEY],
    ):
        assert sensitive not in wan_derived_dump
        assert sensitive not in full_dump
    assert SAMPLE_UDM_PRO_OVERVIEW_API["id"] not in wan_derived_dump
    assert "Primary Fiber Secret Comment" not in wan_derived_dump
    assert "Primary Fiber Secret Comment" not in full_dump
    assert "default" not in wan_derived_dump

    device_diag = diagnostics["data"]["devices"]["default"][
        SAMPLE_UDM_PRO_OVERVIEW_API["id"]
    ]
    assert device_diag["id"] == REDACTED
    assert device_diag["active_wan"]["display_name"] == REDACTED
    assert device_diag["active_wan"]["match_source"] == "uplink_ip"
    assert device_diag["wan_ip"] == REDACTED
    assert device_diag["wan_ipv6"] == REDACTED
    assert device_diag["wan_geo"] == REDACTED
    assert device_diag["speedtest"]["download_mbps"] == 942.5
    assert device_diag["speedtest"]["server"] == {
        "provider": REDACTED,
        "provider_url": REDACTED,
        "city": REDACTED,
        "country": REDACTED,
    }


async def test_diagnostics_redacts_raw_legacy_wan_geo_and_speedtest_fields(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    enable_custom_integrations: Any,
) -> None:
    """Raw legacy-fallback WAN/geo/speedtest sensitive fields are fully redacted."""
    coordinator = init_integration.runtime_data.coordinator
    raw_gateway = {
        "id": "gw-legacy-1",
        "name": "Main Gateway",
        "model": "UCG-Ultra",
        "features": {"gateway": True},
        "wan_ip": "198.51.100.44",
        "wan_ipv6": "2001:db8:cafe::44",
        "wan1": {
            "ip": "198.51.100.44",
            "ip6": "2001:db8:cafe::44",
            "ipv6_addresses": ["2001:db8:cafe::45"],
            "dns": ["198.51.100.53", "203.0.113.53"],
            "mac": "AA:BB:CC:11:22:99",
            "up": True,
        },
        "geo_info": {
            "WAN": {
                "isp_name": "RawGeoISP",
                "isp_organization": "RawGeoOrg",
                "asn": 64520,
                "city": "RawGeoCity",
                "country_name": "RawGeoCountry",
                "latitude": 40.7128,
                "longitude": -74.006,
                "zip": "10001",
            }
        },
        "active_geo_info": {"WAN": {"isp_name": "ActiveGeoISP"}},
        "last_geo_info": {"WAN": {"isp_name": "LastGeoISP"}},
        "wan_geo": {
            "WAN1": {
                "isp_name": "NormalizedISP",
                "isp_organization": "NormalizedOrg",
                "asn": "64520",
                "city": "NormalizedCity",
                "country_name": "NormalizedCountry",
            }
        },
        "speedtest-status": {
            "xput_download": 500.0,
            "xput_upload": 250.0,
            "latency": 11.2,
            "rundate": 1700000100,
            "server": {
                "provider": "RawServerProvider",
                "provider_url": "https://raw-speedtest.example.test/upload",
                "city": "RawServerCity",
                "country": "RawServerCountry",
                "cc": "RS",
                "lat": 40.7,
                "lon": -74.0,
            },
        },
        "server_provider_url": "https://flat-speedtest.example.test/upload",
        "speedtest": {
            "source": "uplink",
            "download_mbps": 500.0,
            "upload_mbps": 250.0,
            "ping_ms": 11.2,
            "last_run": 1700000100.0,
        },
    }
    coordinator.data = with_sections(
        coordinator.data,
        devices={
            "site-secret-1": {"gw-legacy-1": raw_gateway},
            "site-z-bad": "not-a-dict",
        },
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)
    diag_device = diagnostics["data"]["devices"]["site-secret-1"]["gw-legacy-1"]

    assert diag_device["features"] == {"gateway": True}
    assert diag_device["wan_ip"] == REDACTED
    assert diag_device["wan_ipv6"] == REDACTED
    assert diag_device["geo_info"] == REDACTED
    assert diag_device["active_geo_info"] == REDACTED
    assert diag_device["last_geo_info"] == REDACTED
    assert diag_device["wan_geo"] == REDACTED
    assert diag_device["server_provider_url"] == REDACTED
    assert diag_device["wan1"]["ip"] == REDACTED
    assert diag_device["wan1"]["ip6"] == REDACTED
    assert diag_device["wan1"]["ipv6_addresses"] == REDACTED
    assert diag_device["wan1"]["dns"] == REDACTED
    assert diag_device["wan1"]["mac"].startswith("**REDACTED-MAC-")
    assert diag_device["speedtest-status"]["xput_download"] == 500.0
    assert diag_device["speedtest-status"]["server"] == {
        "provider": REDACTED,
        "provider_url": REDACTED,
        "city": REDACTED,
        "country": REDACTED,
        "cc": REDACTED,
        "lat": REDACTED,
        "lon": REDACTED,
    }

    # Coordinator snapshot must remain untouched.
    assert raw_gateway["wan_ip"] == "198.51.100.44"
    assert raw_gateway["wan_geo"]["WAN1"]["isp_name"] == "NormalizedISP"

    full_dump = json.dumps(diagnostics, default=str)
    for secret in (
        "198.51.100.44",
        "2001:db8:cafe::44",
        "2001:db8:cafe::45",
        "198.51.100.53",
        "203.0.113.53",
        "AA:BB:CC:11:22:99",
        "RawGeoISP",
        "RawGeoOrg",
        "64520",
        "RawGeoCity",
        "RawGeoCountry",
        "10001",
        "ActiveGeoISP",
        "LastGeoISP",
        "NormalizedISP",
        "NormalizedOrg",
        "NormalizedCity",
        "NormalizedCountry",
        "RawServerProvider",
        "raw-speedtest.example.test",
        "RawServerCity",
        "RawServerCountry",
        "flat-speedtest.example.test",
    ):
        assert secret not in full_dump

    assert diagnostics["wan_derived"] == [
        {
            "site_index": 0,
            "gateway_index": 0,
            "active_wan": {"key": None, "match_source": None},
            "wan_count": 0,
            "multi_wan": False,
            "wan_internet_reachable": None,
            "has_wan_ipv4": True,
            "has_wan_ipv6": True,
            "wans": [],
            "local_geo": {
                "available": True,
                "wan_keys": ["WAN1"],
                "active_wan_available": True,
                "fields_present": {
                    "isp_name": True,
                    "isp_organization": True,
                    "asn": True,
                    "city": True,
                    "country_name": True,
                },
            },
            "speedtest": {
                "available": True,
                "source": "uplink",
                "v2_speedtest_supported": None,
                "targeted_speedtest_supported": None,
                "in_progress": False,
                "per_wan_keys": [],
                "has_download": True,
                "has_upload": True,
                "has_ping": True,
                "has_last_run": True,
                "has_source_interface": False,
                "has_server": False,
                "server_fields_present": {
                    "provider": False,
                    "provider_url": False,
                    "city": False,
                    "country": False,
                },
            },
        }
    ]


def test_build_wan_derived_diagnostics_handles_malformed_and_hostile_inputs() -> None:
    """Malformed shapes and hostile strings are bounded/bucketed and never leak."""
    assert build_wan_derived_diagnostics(None) == []
    assert build_wan_derived_diagnostics("not-a-mapping") == []

    raw_devices: dict[str, Any] = {
        "site-b-secret": "not-a-mapping",
        "site-a-secret": {
            "ap-1": {"model": "U7-Pro", "features": {"accessPoint": True}},
            "bad-dev": "not-a-mapping",
            "gw-1": {
                "model": "UDM-Pro",
                "features": {"gateway": True},
                "active_wan": {
                    "id": "198.51.100.99",
                    "match_source": "https://evil.example/match",
                },
                "wans": [
                    "not-a-mapping",
                    {
                        "key": "aa:bb:cc:dd:ee:ff",
                        "name": "198.51.100.99",
                        "up": "not-a-bool",
                        "alive": 1,
                        "connected": False,
                    },
                    {
                        "name": "WAN1",
                        "up": True,
                        "alive": True,
                        "connected": True,
                    },
                    {
                        "key": 42,
                        "name": 42,
                        "up": False,
                        "alive": False,
                        "connected": False,
                    },
                ],
                "wan_geo": {
                    123: {"isp_name": "NumericKeyISP"},
                    "evil.host.example": {"isp_name": "EvilHostISP"},
                    "WAN1": {"isp_name": ""},
                    "WAN2": {"isp_name": "OnlyWan2ISP"},
                },
                "speedtest": {
                    "source": "https://evil.example/source",
                    "source_interface": "if!eth8",
                },
            },
            "gw-2-empty-active": {
                "active_wan": {"id": "   ", "match_source": None},
                "wans": [
                    {"key": f"wan{i}", "up": True, "alive": True} for i in range(1, 20)
                ],
                "speedtest": {},
            },
            "gw-3-geo-only": {
                "wan_geo": {"WAN": {"city": "Metropolis"}},
            },
            "gw-4-speedtest-only": {
                "speedtest": {"source": "v2_history", "download_mbps": 100.0},
            },
            "gw-5-wans-only": {
                "wans": [{"key": "wan", "up": False, "alive": False}],
            },
            "gw-6-active-only": {
                "active_wan": {"match_source": "only_wan_up"},
            },
        },
    }

    summaries = build_wan_derived_diagnostics(raw_devices)
    assert len(summaries) == 6

    gw1 = summaries[0]
    assert gw1["site_index"] == 0
    assert gw1["gateway_index"] == 0
    assert gw1["active_wan"] == {"key": "other", "match_source": "other"}
    assert gw1["wans"] == [
        {
            "key": "other",
            "canonical_id": "other",
            "up": None,
            "alive": None,
            "connected": False,
            "has_ipv4": False,
            "has_ipv6": False,
            "has_geo": False,
        },
        {
            "key": "wan1",
            "canonical_id": "WAN1",
            "up": True,
            "alive": True,
            "connected": True,
            "has_ipv4": False,
            "has_ipv6": False,
            "has_geo": False,
        },
        {
            "key": "other",
            "canonical_id": "other",
            "up": False,
            "alive": False,
            "connected": False,
            "has_ipv4": False,
            "has_ipv6": False,
            "has_geo": False,
        },
    ]
    assert gw1["local_geo"] == {
        "available": True,
        "wan_keys": ["WAN2"],
        "active_wan_available": False,
        "fields_present": {
            "isp_name": True,
            "isp_organization": False,
            "asn": False,
            "city": False,
            "country_name": False,
        },
    }
    assert gw1["speedtest"]["available"] is True
    assert gw1["speedtest"]["source"] == "other"
    assert gw1["speedtest"]["has_source_interface"] is True

    gw2 = summaries[1]
    assert gw2["active_wan"] == {"key": None, "match_source": None}
    assert gw2["wan_count"] == 16  # bounded by _MAX_WAN_DERIVED_WANS
    assert gw2["speedtest"]["available"] is False
    assert gw2["speedtest"]["source"] is None

    gw3 = summaries[2]
    assert gw3["local_geo"]["wan_keys"] == ["WAN1"]
    assert gw3["local_geo"]["active_wan_available"] is True

    gw4 = summaries[3]
    assert gw4["speedtest"]["source"] == "v2_history"
    assert gw4["speedtest"]["has_download"] is True

    gw5 = summaries[4]
    assert gw5["wans"][0]["canonical_id"] == "WAN1"
    assert gw5["wans"][0]["up"] is False
    assert gw5["wans"][0]["alive"] is False
    assert gw5["wans"][0]["connected"] is False

    gw6 = summaries[5]
    assert gw6["active_wan"] == {"key": None, "match_source": "only_wan_up"}

    rendered = json.dumps(summaries)
    for forbidden in (
        "site-a-secret",
        "site-b-secret",
        "198.51.100.99",
        "evil.example",
        "aa:bb:cc:dd:ee:ff",
        "NumericKeyISP",
        "EvilHostISP",
        "OnlyWan2ISP",
        "Metropolis",
        "if!eth8",
    ):
        assert forbidden not in rendered


def test_build_wan_derived_diagnostics_bounds_gateway_count() -> None:
    """Gateway summaries are bounded to prevent unbounded diagnostics growth."""
    raw_devices = {
        "site-1": {f"gw-{i:02d}": {"features": {"gateway": True}} for i in range(40)}
    }
    summaries = build_wan_derived_diagnostics(raw_devices)
    assert len(summaries) == 32
    assert [s["gateway_index"] for s in summaries] == list(range(32))


async def test_diagnostics_wan_derived_v2_speedtest_capability_and_redaction(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    enable_custom_integrations: Any,
) -> None:
    """Report v2_speedtest_supported and per_wan_keys in wan_derived with redaction."""
    gateway_mac = SAMPLE_UDM_PRO_OVERVIEW_API["macAddress"]
    legacy_gateway = {
        "mac": gateway_mac,
        "type": "udm",
        "uplink": {"ip": "198.51.100.10", "name": "eth8", "up": True},
        "wan1": {"ip": "198.51.100.10", "ifname": "eth8", "up": True},
        "wan2": {"ip": "203.0.113.20", "ifname": "eth9", "up": True},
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

    network = autospec_client(UniFiNetworkClient)
    seed_network_client(network)
    network.devices.get_all.return_value = [copy.deepcopy(SAMPLE_UDM_PRO_OVERVIEW_API)]
    network.devices.get_statistics.return_value = copy.deepcopy(SAMPLE_UDM_PRO_STATS)
    network.devices.get_legacy_site_devices.return_value = [legacy_gateway]
    network.speedtest.get_history.return_value = [
        SpeedtestResult(
            wan_networkgroup="WAN",
            interface_name="eth8",
            download_mbps=508.0,
            upload_mbps=46.0,
            latency_ms=2.0,
            timestamp=datetime(2026, 12, 14, 1, 0, tzinfo=UTC),
            server={
                "provider": "PerWanSecretProvider",
                "provider_url": "https://perwan.secret.example/test",
                "city": "PerWanSecretCity",
                "country": "PerWanSecretCountry",
            },
        ),
        SpeedtestResult(
            wan_networkgroup="WAN2",
            interface_name="eth9",
            download_mbps=120.0,
            upload_mbps=30.0,
            latency_ms=14.0,
            timestamp=datetime(2026, 12, 14, 1, 5, tzinfo=UTC),
        ),
    ]
    protect = autospec_client(UniFiProtectClient)
    seed_protect_client(protect)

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

    diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    st_diag = diagnostics["wan_derived"][0]["speedtest"]
    assert st_diag["v2_speedtest_supported"] is True
    assert st_diag["source"] == "v2_history"
    assert st_diag["per_wan_keys"] == ["WAN1", "WAN2"]

    full_dump = json.dumps(diagnostics, default=str)
    for secret in (
        "PerWanSecretProvider",
        "perwan.secret.example",
        "PerWanSecretCity",
        "PerWanSecretCountry",
    ):
        assert secret not in full_dump

    # Reload with HTTP 404 -> v2_speedtest_supported latches to False in diagnostics.
    network.speedtest.get_history.side_effect = UniFiNotFoundError("not found")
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
        await hass.config_entries.async_reload(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    diagnostics_unsupported = await async_get_config_entry_diagnostics(
        hass, mock_config_entry
    )
    assert (
        diagnostics_unsupported["wan_derived"][0]["speedtest"]["v2_speedtest_supported"]
        is False
    )

    # Hostile speedtest_by_wan keys are ignored and bounded safely.
    hostile_summaries = build_wan_derived_diagnostics(
        {
            "site-1": {
                "gw-by-wan-only": {
                    "speedtest_by_wan": {
                        123: {"download_mbps": 100.0},
                        "evil.example": {"download_mbps": 100.0},
                        "WAN1": "not-a-mapping",
                        "WAN2": {"source": "v2_history"},
                        "WAN3": {"source": "v2_history", "download_mbps": 250.0},
                    }
                }
            }
        },
        v2_speedtest_supported=False,
    )
    assert len(hostile_summaries) == 1
    assert hostile_summaries[0]["speedtest"]["v2_speedtest_supported"] is False
    assert hostile_summaries[0]["speedtest"]["per_wan_keys"] == ["WAN3"]
    assert hostile_summaries[0]["speedtest"]["available"] is True
    assert "evil.example" not in json.dumps(hostile_summaries)

    bounded_by_wan = build_wan_derived_diagnostics(
        {
            "site-1": {
                "gw-many-wans": {
                    "speedtest_by_wan": {
                        f"WAN{i}": {"download_mbps": float(i)} for i in range(1, 25)
                    }
                }
            }
        }
    )
    assert len(bounded_by_wan[0]["speedtest"]["per_wan_keys"]) == 16
