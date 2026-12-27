# Copyright 2026 UniFi Insights contributors
"""Tests for Protect doorbell ring timestamp helpers and reconciliation (#640)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from custom_components.unifi_insights.coordinators.protect_events import (
    EventFrame,
    Fetched,
    Instant,
    RestBatch,
    begin_request,
    initial_state,
    reconcile,
)
from custom_components.unifi_insights.protect_ring import (
    doorbell_ring_active_until,
    is_doorbell_ring_active,
    normalize_epoch_seconds,
    preserve_active_bounded_rings,
)


def _base_protect_data() -> dict[str, Any]:
    return {
        "cameras": {
            "doorbell-1": {
                "id": "doorbell-1",
                "name": "Front Doorbell",
                "state": "CONNECTED",
                "type": "UVC G4 Doorbell Pro PoE",
            }
        },
        "lights": {},
        "sensors": {},
        "nvrs": {},
        "viewers": {},
        "chimes": {},
        "doorlocks": {},
        "viewports": {},
        "speakers": {},
        "fobs": {},
        "link_stations": {},
        "alarm_hubs": {},
        "sirens": {},
        "events": {},
    }


def _reconcile_ring(
    data: dict[str, Any],
    state: Any,
    *,
    event_id: str,
    start: Any,
    end: Any,
    now_wall: datetime,
    now_mono: float = 100.0,
) -> tuple[dict[str, Any], Any]:
    step = reconcile(
        state,
        data,
        EventFrame(
            event_type="ring",
            event_id=event_id,
            fields={
                "id": event_id,
                "modelKey": "event",
                "type": "ring",
                "start": start,
                "end": end,
                "device": "doorbell-1",
            },
        ),
        Instant(monotonic=now_mono, wall=now_wall),
    )
    return dict(step.cache), step.state


def _reconcile_camera_rest_poll(
    data: dict[str, Any],
    state: Any,
    *,
    now_wall: datetime,
    now_mono: float,
    cameras: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], Any]:
    instant = Instant(monotonic=now_mono, wall=now_wall)
    stamp = begin_request(state, "cameras", instant, seq=1)
    fetched = (
        cameras
        if cameras is not None
        else {
            "doorbell-1": {
                "id": "doorbell-1",
                "name": "Front Doorbell",
                "state": "CONNECTED",
                "type": "UVC G4 Doorbell Pro PoE",
            }
        }
    )
    step = reconcile(state, data, RestBatch(stamp, Fetched(fetched)), instant)
    return dict(step.cache), step.state


class TestProtectRingHelpers:
    """Unit tests for pure timestamp and active-window helpers."""

    def test_normalize_epoch_seconds_edge_cases(self) -> None:
        """Normalize ms, s, aware/naive datetimes, ISO strings, and reject invalid."""
        bool_val: Any = True
        assert normalize_epoch_seconds(None) is None
        assert normalize_epoch_seconds(bool_val) is None
        assert normalize_epoch_seconds(float("nan")) is None
        assert normalize_epoch_seconds(float("inf")) is None
        assert normalize_epoch_seconds(1_700_000_000_000) == 1_700_000_000.0
        assert normalize_epoch_seconds(1_700_000_000) == 1_700_000_000.0
        naive_dt = datetime(2026, 12, 27, 15, 0, 0)  # noqa: DTZ001
        aware_dt = datetime(2026, 12, 27, 15, 0, 0, tzinfo=UTC)
        assert normalize_epoch_seconds(naive_dt) == aware_dt.timestamp()
        assert normalize_epoch_seconds(aware_dt) == aware_dt.timestamp()
        assert normalize_epoch_seconds("2026-12-27T15:00:00") == aware_dt.timestamp()
        assert normalize_epoch_seconds("not-a-timestamp") is None
        assert normalize_epoch_seconds(["bad"]) is None

    def test_doorbell_ring_active_until_and_is_active_edge_cases(self) -> None:
        """Cover missing, explicit-None, bool, non-finite, and open-ended fields."""
        assert doorbell_ring_active_until({}) is None
        assert doorbell_ring_active_until({"lastRingStart": 1}) is None
        assert (
            doorbell_ring_active_until(
                {"lastRingStart": 1, "lastRingEnd": 2, "lastRingActiveUntil": None}
            )
            is None
        )
        assert (
            doorbell_ring_active_until(
                {"lastRingStart": 1, "lastRingEnd": 2, "lastRingActiveUntil": True}
            )
            is None
        )
        assert (
            doorbell_ring_active_until(
                {
                    "lastRingStart": 1,
                    "lastRingEnd": 2,
                    "lastRingActiveUntil": float("nan"),
                }
            )
            is None
        )
        assert (
            is_doorbell_ring_active({"lastRingStart": 1, "lastRingEnd": None}) is True
        )
        assert (
            is_doorbell_ring_active(
                {"lastRingStart": 1, "lastRingEnd": 2, "lastRingActiveUntil": None}
            )
            is False
        )
        assert is_doorbell_ring_active({}) is False

    def test_preserve_active_bounded_rings_edges(self) -> None:
        """Preserve only future bounded rings when REST omits lastRingStart."""
        now = datetime(2026, 12, 27, 15, 36, 25, tzinfo=UTC)
        future_until = (now + timedelta(seconds=8)).timestamp()
        past_until = (now - timedelta(seconds=1)).timestamp()

        # Fetched already carries lastRingStart -> left untouched
        fetched_with_ring = {
            "cam-1": {"id": "cam-1", "lastRingStart": "existing"},
            "cam-new": {"id": "cam-new"},
            "cam-expired": {"id": "cam-expired"},
            "cam-open": {"id": "cam-open"},
            "cam-no-ring": {"id": "cam-no-ring"},
        }
        cached = {
            "cam-1": {
                "id": "cam-1",
                "lastRingStart": "old",
                "lastRingEnd": "old-end",
                "lastRingActiveUntil": future_until,
            },
            "cam-expired": {
                "id": "cam-expired",
                "lastRingStart": "s",
                "lastRingEnd": "e",
                "lastRingActiveUntil": past_until,
            },
            "cam-open": {
                "id": "cam-open",
                "lastRingStart": "s",
                "lastRingEnd": None,
                "lastRingActiveUntil": None,
            },
            "cam-no-ring": {"id": "cam-no-ring"},
        }
        # Nothing eligible to preserve -> returns exact fetched mapping
        assert (
            preserve_active_bounded_rings(cached, fetched_with_ring, now)
            is fetched_with_ring
        )

        # Two active bounded rings -> both copied over (with optional event ID)
        cached_active = {
            "cam-active-1": {
                "id": "cam-active-1",
                "lastRingStart": "t0",
                "lastRingEnd": "t10",
                "lastRingActiveUntil": future_until,
                "lastRingEventId": "ev-1",
            },
            "cam-active-2": {
                "id": "cam-active-2",
                "lastRingStart": "t1",
                "lastRingEnd": "t11",
                "lastRingActiveUntil": future_until + 1.0,
            },
        }
        fetched_active = {
            "cam-active-1": {"id": "cam-active-1", "state": "CONNECTED"},
            "cam-active-2": {"id": "cam-active-2", "state": "CONNECTED"},
        }
        result = preserve_active_bounded_rings(cached_active, fetched_active, now)
        assert result["cam-active-1"]["lastRingStart"] == "t0"
        assert result["cam-active-1"]["lastRingEnd"] == "t10"
        assert result["cam-active-1"]["lastRingActiveUntil"] == future_until
        assert result["cam-active-1"]["lastRingEventId"] == "ev-1"
        assert result["cam-active-2"]["lastRingStart"] == "t1"
        assert result["cam-active-2"]["lastRingActiveUntil"] == future_until + 1.0
        assert "lastRingEventId" not in result["cam-active-2"]


class TestProtectEventsBoundedRingReconciliation:
    """Protect event reconciler computes clock-skew-safe active deadlines for rings."""

    def test_bounded_ring_sets_active_until_when_clocks_synced(self) -> None:
        """Synced clocks set lastRingActiveUntil to the ring's end epoch."""
        now = datetime(2026, 12, 27, 15, 36, 23, 877000, tzinfo=UTC)
        end = now + timedelta(seconds=10)
        data, _state = _reconcile_ring(
            _base_protect_data(),
            initial_state(),
            event_id="ring-1",
            start=now.isoformat(),
            end=end.isoformat(),
            now_wall=now,
        )
        cam = data["cameras"]["doorbell-1"]
        assert cam["lastRingStart"] == now.isoformat()
        assert cam["lastRingEnd"] == end.isoformat()
        assert cam["lastRingActiveUntil"] == pytest.approx(end.timestamp())

    def test_bounded_ring_compensates_when_console_clock_is_behind(self) -> None:
        """Console 10s behind HA still yields a 10s active window from HA arrival."""
        now = datetime(2026, 12, 27, 15, 36, 33, tzinfo=UTC)
        console_start = now - timedelta(seconds=10)
        console_end = console_start + timedelta(seconds=10)
        data, _state = _reconcile_ring(
            _base_protect_data(),
            initial_state(),
            event_id="ring-behind",
            start=console_start.isoformat(),
            end=console_end.isoformat(),
            now_wall=now,
        )
        cam = data["cameras"]["doorbell-1"]
        assert cam["lastRingActiveUntil"] == pytest.approx(
            (now + timedelta(seconds=10)).timestamp()
        )

    def test_bounded_ring_clamps_when_console_clock_is_ahead(self) -> None:
        """Console 10s ahead of HA clamps the active window to the 10s ring duration."""
        now = datetime(2026, 12, 27, 15, 36, 23, tzinfo=UTC)
        console_start = now + timedelta(seconds=10)
        console_end = console_start + timedelta(seconds=10)
        data, _state = _reconcile_ring(
            _base_protect_data(),
            initial_state(),
            event_id="ring-ahead",
            start=console_start.isoformat(),
            end=console_end.isoformat(),
            now_wall=now,
        )
        cam = data["cameras"]["doorbell-1"]
        assert cam["lastRingActiveUntil"] == pytest.approx(
            (now + timedelta(seconds=10)).timestamp()
        )

    def test_open_ended_ring_followed_by_closing_end_clears_active_until(self) -> None:
        """Closing end frame for an open-ended ring turns off immediately."""
        now = datetime(2026, 12, 27, 15, 36, 23, tzinfo=UTC)
        end = now + timedelta(seconds=10)
        data, state = _reconcile_ring(
            _base_protect_data(),
            initial_state(),
            event_id="ring-open",
            start=now.isoformat(),
            end=None,
            now_wall=now,
        )
        assert data["cameras"]["doorbell-1"].get("lastRingActiveUntil") is None

        data, _state = _reconcile_ring(
            data,
            state,
            event_id="ring-open",
            start=now.isoformat(),
            end=end.isoformat(),
            now_wall=end,
            now_mono=110.0,
        )
        assert data["cameras"]["doorbell-1"].get("lastRingActiveUntil") is None

    def test_closing_end_after_camera_rest_poll_does_not_rearm(self) -> None:
        """A REST poll between start and closing end must not cause end to re-arm."""
        now = datetime(2026, 12, 27, 15, 36, 23, tzinfo=UTC)
        end = now + timedelta(seconds=10)
        data, state = _reconcile_ring(
            _base_protect_data(),
            initial_state(),
            event_id="ring-rest-gap",
            start=now.isoformat(),
            end=None,
            now_wall=now,
            now_mono=100.0,
        )
        # Camera REST poll replaces camera record without lastRing* fields
        data, state = _reconcile_camera_rest_poll(
            data,
            state,
            now_wall=now + timedelta(seconds=5),
            now_mono=105.0,
        )
        assert "lastRingStart" not in data["cameras"]["doorbell-1"]

        # Closing end frame arrives for the same event_id -> must NOT arm!
        data, _state = _reconcile_ring(
            data,
            state,
            event_id="ring-rest-gap",
            start=now.isoformat(),
            end=end.isoformat(),
            now_wall=end,
            now_mono=110.0,
        )
        assert data["cameras"]["doorbell-1"].get("lastRingActiveUntil") is None

    def test_duplicate_bounded_ring_preserves_original_deadline(self) -> None:
        """A duplicate frame for the same bounded ring does not extend active_until."""
        now = datetime(2026, 12, 27, 15, 36, 23, tzinfo=UTC)
        end = now + timedelta(seconds=10)
        data, state = _reconcile_ring(
            _base_protect_data(),
            initial_state(),
            event_id="ring-dup",
            start=now.isoformat(),
            end=end.isoformat(),
            now_wall=now,
        )
        first_deadline = data["cameras"]["doorbell-1"]["lastRingActiveUntil"]

        data2, _state2 = _reconcile_ring(
            data,
            state,
            event_id="ring-dup",
            start=now.isoformat(),
            end=(end + timedelta(seconds=5)).isoformat(),
            now_wall=now + timedelta(seconds=4),
            now_mono=104.0,
        )
        assert data2["cameras"]["doorbell-1"]["lastRingActiveUntil"] == first_deadline

    def test_active_bounded_ring_survives_mid_ring_camera_rest_poll(self) -> None:
        """A 30s camera REST poll during an active ring preserves active_until."""
        now = datetime(2026, 12, 27, 15, 36, 23, tzinfo=UTC)
        end = now + timedelta(seconds=10)
        data, state = _reconcile_ring(
            _base_protect_data(),
            initial_state(),
            event_id="ring-mid-poll",
            start=now.isoformat(),
            end=end.isoformat(),
            now_wall=now,
            now_mono=100.0,
        )
        data, state = _reconcile_camera_rest_poll(
            data,
            state,
            now_wall=now + timedelta(seconds=4),
            now_mono=104.0,
        )
        cam = data["cameras"]["doorbell-1"]
        assert cam["lastRingStart"] == now.isoformat()
        assert cam["lastRingEnd"] == end.isoformat()
        assert cam["lastRingActiveUntil"] == pytest.approx(end.timestamp())

        # Once the ring expires, the next REST poll drops lastRing* and a late
        # duplicate frame for the same event_id does NOT re-arm it.
        data, state = _reconcile_camera_rest_poll(
            data,
            state,
            now_wall=end + timedelta(seconds=1),
            now_mono=111.0,
        )
        assert "lastRingActiveUntil" not in data["cameras"]["doorbell-1"]

        data, _state = _reconcile_ring(
            data,
            state,
            event_id="ring-mid-poll",
            start=now.isoformat(),
            end=end.isoformat(),
            now_wall=end + timedelta(seconds=2),
            now_mono=112.0,
        )
        assert data["cameras"]["doorbell-1"].get("lastRingActiveUntil") is None

    def test_stale_historical_bounded_ring_stays_inactive(self) -> None:
        """A ring older than the 15s clock-skew window with past end stays inactive."""
        now = datetime(2026, 12, 27, 15, 39, 0, tzinfo=UTC)
        old_start = now - timedelta(seconds=20)
        old_end = old_start + timedelta(seconds=10)
        data, _state = _reconcile_ring(
            _base_protect_data(),
            initial_state(),
            event_id="ring-old",
            start=old_start.isoformat(),
            end=old_end.isoformat(),
            now_wall=now,
        )
        assert data["cameras"]["doorbell-1"].get("lastRingActiveUntil") is None

    def test_overlapping_press_late_closing_frame_does_not_overwrite_newer_press(
        self,
    ) -> None:
        """Late closing frame from press A must not overwrite newer press B."""
        t_a = datetime(2026, 12, 27, 15, 36, 20, tzinfo=UTC)
        t_b = t_a + timedelta(seconds=4)
        t_b_end = t_b + timedelta(seconds=10)
        t_a_end = t_a + timedelta(seconds=10)

        data, state = _reconcile_ring(
            _base_protect_data(),
            initial_state(),
            event_id="ring-a",
            start=t_a.isoformat(),
            end=None,
            now_wall=t_a,
            now_mono=100.0,
        )
        data, state = _reconcile_ring(
            data,
            state,
            event_id="ring-b",
            start=t_b.isoformat(),
            end=t_b_end.isoformat(),
            now_wall=t_b,
            now_mono=104.0,
        )
        # Press A's closing frame arrives after Press B started
        data, _state = _reconcile_ring(
            data,
            state,
            event_id="ring-a",
            start=t_a.isoformat(),
            end=t_a_end.isoformat(),
            now_wall=t_a_end,
            now_mono=110.0,
        )
        cam = data["cameras"]["doorbell-1"]
        assert cam["lastRingStart"] == t_b.isoformat()
        assert cam["lastRingEnd"] == t_b_end.isoformat()
        assert cam["lastRingEventId"] == "ring-b"
        assert cam["lastRingActiveUntil"] == pytest.approx(t_b_end.timestamp())

    def test_backward_clock_correction_new_press_is_not_silenced(self) -> None:
        """A genuine new press after console clock steps backward still applies."""
        t_first = datetime(2026, 12, 27, 16, 0, 0, tzinfo=UTC)
        t_first_end = t_first + timedelta(seconds=10)
        # Console clock stepped back 1 hour; HA wall clock matches new console time
        t_after_step = datetime(2026, 12, 27, 15, 0, 5, tzinfo=UTC)
        t_after_end = t_after_step + timedelta(seconds=10)

        data, state = _reconcile_ring(
            _base_protect_data(),
            initial_state(),
            event_id="ring-before-ntp",
            start=t_first.isoformat(),
            end=t_first_end.isoformat(),
            now_wall=t_first,
            now_mono=100.0,
        )
        data, _state = _reconcile_ring(
            data,
            state,
            event_id="ring-after-ntp",
            start=t_after_step.isoformat(),
            end=t_after_end.isoformat(),
            now_wall=t_after_step,
            now_mono=120.0,
        )
        cam = data["cameras"]["doorbell-1"]
        assert cam["lastRingEventId"] == "ring-after-ntp"
        assert cam["lastRingStart"] == t_after_step.isoformat()
        assert cam["lastRingActiveUntil"] == pytest.approx(t_after_end.timestamp())

    def test_zero_duration_ring_stays_inactive(self) -> None:
        """Zero/negative duration or unparseable timestamps do not arm active_until."""
        now = datetime(2026, 12, 27, 15, 36, 23, tzinfo=UTC)
        data, _state = _reconcile_ring(
            _base_protect_data(),
            initial_state(),
            event_id="ring-zero",
            start=now.isoformat(),
            end=now.isoformat(),
            now_wall=now,
        )
        assert data["cameras"]["doorbell-1"].get("lastRingActiveUntil") is None
