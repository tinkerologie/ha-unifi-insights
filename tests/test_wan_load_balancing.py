# Copyright 2026 UniFi Insights contributors
"""Tests for the pure multi-WAN load-balancing normalization (#607)."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.unifi_insights.wan_load_balancing import (
    MULTI_WAN_MODE_FAILOVER,
    MULTI_WAN_MODE_LOAD_BALANCING,
    MULTI_WAN_MODE_SINGLE_WAN,
    WAN_ROLE_BACKUP,
    WAN_ROLE_LOAD_BALANCED,
    WAN_ROLE_PRIMARY,
    normalize_wan_load_balancing,
)


def _wan(
    wan_id: str,
    group: str | None,
    lb_type: str | None,
    *,
    weight: Any = None,
    priority: Any = None,
    enabled: bool = True,
    purpose: str | None = None,
) -> dict[str, Any]:
    """Build one allowlisted Classic WAN config record."""
    return {
        "id": wan_id,
        "name": f"Name {wan_id}",
        "enabled": enabled,
        "purpose": purpose,
        "wan_networkgroup": group,
        "wan_load_balance_type": lb_type,
        "wan_load_balance_weight": weight,
        "wan_failover_priority": priority,
    }


def test_weighted_dual_wan_reports_load_balancing_and_weights() -> None:
    """A weighted 75/25 dual-WAN gateway reports both weights summing to 100."""
    state = normalize_wan_load_balancing(
        [
            _wan("a", "WAN", "weighted", weight=75),
            _wan("b", "WAN2", "weighted", weight=25),
        ]
    )
    assert state.mode == MULTI_WAN_MODE_LOAD_BALANCING
    assert state.wans["WAN1"].weight == 75
    assert state.wans["WAN2"].weight == 25
    assert state.wans["WAN1"].role == WAN_ROLE_LOAD_BALANCED
    assert state.wans["WAN2"].role == WAN_ROLE_LOAD_BALANCED
    # A load-balanced WAN shows no failover priority, even if one is stored.
    assert state.wans["WAN1"].priority is None


def test_purpose_maps_wan_when_networkgroup_missing() -> None:
    """``purpose`` (wan / wan2) identifies the WAN without a network group."""
    state = normalize_wan_load_balancing(
        [
            _wan("a", None, "weighted", weight=50, purpose="wan"),
            _wan("b", None, "weighted", weight=50, purpose="wan2"),
        ]
    )
    assert set(state.wans) == {"WAN1", "WAN2"}
    assert state.wans["WAN2"].weight == 50


@pytest.mark.parametrize(
    ("weights", "reason"),
    [
        ((60, 60), "sum over 100"),
        ((None, 25), "missing weight"),
        ((True, 25), "boolean weight"),
        ((-5, 105), "out-of-range weight"),
        (("75", 25), "string weight"),
    ],
)
def test_invalid_weights_stay_unknown(weights: tuple[Any, Any], reason: str) -> None:
    """Missing, contradictory or invalid weights are never shown as traffic shares."""
    state = normalize_wan_load_balancing(
        [
            _wan("a", "WAN", "weighted", weight=weights[0]),
            _wan("b", "WAN2", "weighted", weight=weights[1]),
        ]
    )
    assert state.mode == MULTI_WAN_MODE_LOAD_BALANCING, reason
    assert state.wans["WAN1"].weight is None, reason
    assert state.wans["WAN2"].weight is None, reason


def test_failover_only_uses_priority_for_roles() -> None:
    """Failover-only WANs report priorities; the lowest one is primary."""
    state = normalize_wan_load_balancing(
        [
            _wan("a", "WAN", "failover-only", weight=50, priority=2),
            _wan("b", "WAN2", "failover-only", weight=50, priority=1),
        ]
    )
    assert state.mode == MULTI_WAN_MODE_FAILOVER
    assert state.wans["WAN2"].role == WAN_ROLE_PRIMARY
    assert state.wans["WAN1"].role == WAN_ROLE_BACKUP
    assert state.wans["WAN1"].priority == 2
    assert state.wans["WAN2"].priority == 1
    # A stored weight is not an active traffic share in failover mode.
    assert state.wans["WAN1"].weight is None
    assert state.wans["WAN2"].weight is None


def test_failover_with_tied_priorities_has_unknown_roles() -> None:
    """Tied or missing priorities leave each role unknown, not guessed."""
    state = normalize_wan_load_balancing(
        [
            _wan("a", "WAN", "failover-only", priority=1),
            _wan("b", "WAN2", "failover-only", priority=1),
        ]
    )
    assert state.mode == MULTI_WAN_MODE_FAILOVER
    assert state.wans["WAN1"].role is None
    assert state.wans["WAN2"].role is None
    assert state.wans["WAN1"].priority == 1


def test_one_weighted_plus_failover_is_failover_with_weighted_primary() -> None:
    """A single weighted WAN carries traffic; failover-only WANs are backups."""
    state = normalize_wan_load_balancing(
        [
            _wan("a", "WAN", "weighted", weight=100),
            _wan("b", "WAN2", "failover-only", priority=2),
        ]
    )
    assert state.mode == MULTI_WAN_MODE_FAILOVER
    assert state.wans["WAN1"].role == WAN_ROLE_PRIMARY
    assert state.wans["WAN2"].role == WAN_ROLE_BACKUP
    assert state.wans["WAN1"].weight is None
    assert state.wans["WAN2"].priority == 2


def test_hybrid_three_wan_balances_weighted_and_backs_up_failover() -> None:
    """Two weighted WANs balance; a third failover-only WAN is a backup."""
    state = normalize_wan_load_balancing(
        [
            _wan("a", "WAN", "weighted", weight=60),
            _wan("b", "WAN2", "weighted", weight=40),
            _wan("c", "WAN3", "failover-only", priority=3),
        ]
    )
    assert state.mode == MULTI_WAN_MODE_LOAD_BALANCING
    assert state.wans["WAN1"].weight == 60
    assert state.wans["WAN2"].weight == 40
    assert state.wans["WAN3"].weight is None
    assert state.wans["WAN3"].role == WAN_ROLE_BACKUP
    assert state.wans["WAN3"].priority == 3


def test_single_enabled_wan_reports_single_wan_without_weights() -> None:
    """One enabled WAN is single-WAN: no weights, no roles."""
    state = normalize_wan_load_balancing(
        [
            _wan("a", "WAN", "weighted", weight=100),
            _wan("b", "WAN2", "weighted", weight=0, enabled=False),
        ]
    )
    assert state.mode == MULTI_WAN_MODE_SINGLE_WAN
    assert set(state.wans) == {"WAN1"}
    assert state.wans["WAN1"].weight is None
    assert state.wans["WAN1"].role is None


@pytest.mark.parametrize(
    "configs",
    [
        None,
        [],
        "not-a-list",
        [_wan("a", "WAN", None), _wan("b", "WAN2", "weighted", weight=50)],
        [_wan("a", "WAN", "mystery"), _wan("b", "WAN2", "weighted", weight=50)],
        # Two records claim WAN1: contradictory, so nothing is trusted.
        [
            _wan("a", "WAN", "weighted", weight=50),
            _wan("b", "WAN1", "weighted", weight=50),
        ],
        # A record that names no recognizable WAN is not guessed at.
        [_wan("a", "LAN", "weighted", weight=50), _wan("b", "WAN2", "weighted")],
    ],
)
def test_missing_or_contradictory_data_is_unknown(configs: Any) -> None:
    """Missing, unrecognized or contradictory data yields an unknown mode."""
    state = normalize_wan_load_balancing(configs)
    assert state.mode is None
    for wan in state.wans.values():
        assert wan.weight is None
        assert wan.role is None
        assert wan.priority is None


def test_non_mapping_records_are_ignored() -> None:
    """A non-dict record is skipped rather than raising."""
    state = normalize_wan_load_balancing(
        [
            "junk",
            _wan("a", "WAN", "weighted", weight=70),
            _wan("b", "WAN2", "weighted", weight=30),
        ]
    )
    assert state.mode == MULTI_WAN_MODE_LOAD_BALANCING
    assert state.wans["WAN1"].weight == 70


def test_boolean_priority_is_ignored() -> None:
    """A boolean failover priority is not read as an integer."""
    state = normalize_wan_load_balancing(
        [
            _wan("a", "WAN", "failover-only", priority=True),
            _wan("b", "WAN2", "failover-only", priority=2),
        ]
    )
    assert state.wans["WAN1"].priority is None
    assert state.wans["WAN1"].role is None


def test_wan_lookup_uses_canonical_wan_key() -> None:
    """``for_wan`` resolves raw device WAN keys (wan, wan2) to configs."""
    state = normalize_wan_load_balancing(
        [
            _wan("a", "WAN", "weighted", weight=75),
            _wan("b", "WAN2", "weighted", weight=25),
        ]
    )
    wan1 = state.for_wan("wan")
    assert wan1 is not None
    assert wan1.weight == 75
    assert state.for_wan("wan9") is None
    assert state.for_wan("eth0") is None


def test_single_enabled_wan_without_type_is_single_wan() -> None:
    """A sole enabled WAN needs no load-balancing type to be single-WAN."""
    state = normalize_wan_load_balancing(
        [
            _wan("a", "WAN", None),
            _wan("b", "WAN2", "weighted", weight=0, enabled=False),
        ]
    )
    assert state.mode == MULTI_WAN_MODE_SINGLE_WAN
