# Copyright 2026 UniFi Insights contributors
"""Tests for the pure availability policy rules (issue #610)."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.unifi_insights.availability_policy import (
    device_availability_policy,
    eligible_optional_devices,
    optional_devices_from_options,
    prune_optional_devices,
    serialize_optional_devices,
)
from custom_components.unifi_insights.const import CONF_OPTIONAL_DEVICES
from custom_components.unifi_insights.data_transforms import (
    NetworkDeviceFacts,
    site_network_facts,
)
from tests.fixtures.assertions import require_not_none

SITE = "site-1"


def _data() -> dict[str, Any]:
    return {
        "devices": {
            SITE: {
                "gw-1": {"name": "Gateway", "type": "gateway", "state": "ONLINE"},
                "gw-2": {"name": "Shadow", "type": "gateway", "state": "ONLINE"},
                "sw-1": {"name": "Core", "type": "switch", "state": "ONLINE"},
                "ap-1": {"name": "AP", "type": "access_point", "state": "OFFLINE"},
            }
        }
    }


def _facts(device_id: str) -> NetworkDeviceFacts:
    return require_not_none(site_network_facts(_data(), SITE)).devices[device_id]


def test_missing_option_defaults_every_device_essential() -> None:
    """An entry that never saved the option treats every device as essential."""
    optional = optional_devices_from_options({})

    assert optional == {}
    for device_id in _data()["devices"][SITE]:
        assert (
            device_availability_policy(
                _facts(device_id), device_id, optional.get(SITE, frozenset())
            )
            == "essential"
        )


def test_listed_device_is_optional() -> None:
    """Only the listed device is optional."""
    optional = optional_devices_from_options({CONF_OPTIONAL_DEVICES: {SITE: ["ap-1"]}})

    assert optional == {SITE: frozenset({"ap-1"})}
    assert (
        device_availability_policy(_facts("ap-1"), "ap-1", optional[SITE]) == "optional"
    )
    assert (
        device_availability_policy(_facts("sw-1"), "sw-1", optional[SITE])
        == "essential"
    )


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (None, {}),
        ("ap-1", {}),
        (["ap-1"], {}),
        ({SITE: "ap-1"}, {}),
        ({SITE: None}, {}),
        ({SITE: []}, {}),
        ({SITE: ["", None, 7]}, {}),
        ({SITE: ["ap-1", "", 7], "site-2": {}}, {SITE: frozenset({"ap-1"})}),
    ],
)
def test_malformed_stored_policy_is_ignored(stored: object, expected: object) -> None:
    """A bad value never raises; its valid ids still count."""
    assert optional_devices_from_options({CONF_OPTIONAL_DEVICES: stored}) == expected


def test_site_gateway_is_essential_even_when_stored_optional() -> None:
    """The site gateway cannot be optional."""
    facts = _facts("gw-1")

    assert facts.is_site_gateway
    assert device_availability_policy(facts, "gw-1", {"gw-1"}) == "essential"


def test_secondary_gateway_kind_is_essential() -> None:
    """A gateway that does not represent the site is essential too."""
    facts = _facts("gw-2")

    assert not facts.is_site_gateway
    assert device_availability_policy(facts, "gw-2", {"gw-2"}) == "essential"


def test_eligible_devices_exclude_gateways() -> None:
    """Every non-gateway device of the site can be optional."""
    eligible = eligible_optional_devices(_data(), SITE)

    assert list(eligible) == ["sw-1", "ap-1"]
    assert eligible["ap-1"]["name"] == "AP"
    assert eligible_optional_devices(_data(), "other-site") == {}


def test_prune_drops_removed_and_gateway_ids_for_fresh_sites() -> None:
    """A fresh site keeps only the selected ids that are still eligible."""
    eligible = eligible_optional_devices(_data(), SITE).keys()

    assert prune_optional_devices(
        {SITE: {"gone", "gw-1", "sw-1"}},
        {SITE: {"gone", "gw-1", "ap-1"}},
        {SITE: eligible},
    ) == {SITE: ["ap-1"]}


def test_prune_keeps_retained_ids_that_are_not_offered() -> None:
    """A device the inventory still keeps survives a poll that left it out."""
    assert prune_optional_devices(
        {SITE: {"held", "gone", "ap-1", "sw-1"}},
        {SITE: {"sw-1"}},
        {SITE: {"ap-1", "sw-1"}},
        {SITE: {"held", "ap-1", "sw-1"}},
    ) == {SITE: ["held", "sw-1"]}


def test_prune_keeps_sites_without_fresh_data() -> None:
    """A site whose device data is not current keeps what was stored."""
    assert prune_optional_devices(
        {SITE: {"ap-1"}, "site-2": {"b", "a"}}, {}, {SITE: {"ap-1"}}
    ) == {"site-2": ["a", "b"]}


def test_serialize_sorts_dedupes_and_drops_empty_sites() -> None:
    """The stored value is stable, and absent when nothing is optional."""
    assert serialize_optional_devices({"b": ["2", "1", "2"], "a": ["3"], "c": []}) == {
        "a": ["3"],
        "b": ["1", "2"],
    }
    assert serialize_optional_devices({"a": []}) is None
    assert serialize_optional_devices({}) is None
