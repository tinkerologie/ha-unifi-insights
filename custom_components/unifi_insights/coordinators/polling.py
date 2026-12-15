# Copyright 2026 UniFi Insights contributors
"""Connection-aware poll intervals and adaptive backoff for coordinators (#558)."""

from __future__ import annotations

import math
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING

from unifi_official_api import (
    UniFiAuthenticationError,
    UniFiRateLimitError,
    UniFiResponseError,
    UniFiTimeoutError,
)

from custom_components.unifi_insights.const import (
    CONF_CONNECTION_TYPE,
    CONNECTION_TYPE_REMOTE,
    POLL_BACKOFF_FAILURE_THRESHOLD,
    POLL_BACKOFF_MAX_INTERVAL,
    POLL_BACKOFF_RECOVERY_THRESHOLD,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.config_entries import ConfigEntry


def base_poll_interval(
    entry: ConfigEntry,
    *,
    local_interval: timedelta,
    remote_interval: timedelta,
) -> timedelta:
    """Return the connection-type-aware base poll interval for a config entry."""
    if entry.data.get(CONF_CONNECTION_TYPE) == CONNECTION_TYPE_REMOTE:
        return remote_interval
    return local_interval


def is_backoff_eligible_error(err: Exception) -> bool:
    """Return True for HTTP 408, transport timeout, or HTTP 429 errors."""
    if isinstance(err, UniFiAuthenticationError):
        return False
    if isinstance(err, (UniFiTimeoutError, UniFiRateLimitError)):
        return True
    if isinstance(err, UniFiResponseError):
        return err.status_code in (
            HTTPStatus.REQUEST_TIMEOUT,
            HTTPStatus.TOO_MANY_REQUESTS,
        )
    return False


def extract_retry_after_seconds(err: Exception) -> float | None:
    """Return a positive finite Retry-After delay in seconds from an error, if any."""
    retry_after = getattr(err, "retry_after", None)
    if (
        isinstance(retry_after, (int, float))
        and not isinstance(retry_after, bool)
        and math.isfinite(retry_after)
        and retry_after > 0
    ):
        return float(retry_after)
    return None


@dataclass
class PollOutcome:
    """Track absorbed fetch errors in one coordinator poll or reconcile cycle."""

    backoff_error: Exception | None = None
    had_error: bool = False

    def note_error(self, err: Exception, *, optional: bool = False) -> None:
        """
        Record an absorbed fetch error.

        Core collection errors always mark ``had_error`` so failed reads never
        count as clean backoff recovery. Optional/version-gated families pass
        ``optional=True`` so only backoff-eligible errors (408/429/timeout)
        affect backoff state without blocking recovery on unsupported endpoints.
        """
        if is_backoff_eligible_error(err):
            self.had_error = True
            if self.backoff_error is None:
                self.backoff_error = err
        elif not optional:
            self.had_error = True

    def merge(self, other: PollOutcome) -> None:
        """Merge another cycle or shared task's absorbed error state into this one."""
        if other.had_error:
            self.had_error = True
        if self.backoff_error is None and other.backoff_error is not None:
            self.backoff_error = other.backoff_error


ACTIVE_POLL_OUTCOME: ContextVar[PollOutcome | None] = ContextVar(
    "unifi_insights_active_poll_outcome",
    default=None,
)


class PollCycleTracker:
    """
    Coordinate absorbed error and backoff tracking across overlapping poll paths.

    Full coordinator polls and independent reconcile-timer ticks can overlap
    and share an in-flight sensor-refresh task. This tracker ensures:
    - Errors absorbed in a shared task merge into every awaiting caller's cycle.
    - Reconcile ticks overlapping an active full poll fold into that full poll
      so neither failures nor clean recovery ticks are double-counted.
    - Backoff-eligible errors discovered by an overlapping reconcile tick after
      a full poll ended without recording backoff are never lost.
    """

    def __init__(self) -> None:
        """Initialize cycle tracking state."""
        self._full_poll_outcome: PollOutcome | None = None
        self._full_poll_seq: int = 0
        self._last_full_poll_recorded_backoff: bool = False

    def begin_full_poll(self) -> tuple[PollOutcome, Token[PollOutcome | None]]:
        """Start tracking a full poll cycle and bind its ContextVar."""
        outcome = PollOutcome()
        token = ACTIVE_POLL_OUTCOME.set(outcome)
        self._full_poll_seq += 1
        self._full_poll_outcome = outcome
        self._last_full_poll_recorded_backoff = False
        return outcome, token

    def mark_full_poll_backoff(self, *, recorded: bool) -> None:
        """Record whether the active full poll already recorded a backoff error."""
        self._last_full_poll_recorded_backoff = recorded

    def end_full_poll(self, token: Token[PollOutcome | None]) -> None:
        """Clear the active full poll cycle and restore the ContextVar."""
        self._full_poll_outcome = None
        ACTIVE_POLL_OUTCOME.reset(token)

    def begin_reconcile(
        self,
    ) -> tuple[PollOutcome, Token[PollOutcome | None], bool, int]:
        """Start tracking an independent reconcile-timer cycle."""
        had_full_poll = self._full_poll_outcome is not None
        start_seq = self._full_poll_seq
        outcome = PollOutcome()
        token = ACTIVE_POLL_OUTCOME.set(outcome)
        return outcome, token, had_full_poll, start_seq

    def finish_reconcile(
        self,
        outcome: PollOutcome,
        *,
        had_full_poll: bool,
        start_seq: int,
        auth_failed: bool,
        record_failure: Callable[[Exception], None],
        record_success: Callable[[], None],
    ) -> None:
        """Finalize a reconcile tick without dropping errors or double-counting."""
        if auth_failed:
            return
        if self._full_poll_outcome is not None:
            self._full_poll_outcome.merge(outcome)
            return
        if not had_full_poll and self._full_poll_seq == start_seq:
            self.finish_outcome(
                outcome,
                record_failure=record_failure,
                record_success=record_success,
            )
            return
        if (
            outcome.backoff_error is not None
            and not self._last_full_poll_recorded_backoff
        ):
            record_failure(outcome.backoff_error)

    @staticmethod
    def finish_outcome(
        outcome: PollOutcome,
        *,
        record_failure: Callable[[Exception], None],
        record_success: Callable[[], None],
    ) -> None:
        """Apply backoff or clean-recovery tracking for one completed cycle."""
        if outcome.backoff_error is not None:
            record_failure(outcome.backoff_error)
        elif not outcome.had_error:
            record_success()

    @staticmethod
    def note_error(err: Exception, *, optional: bool = False) -> None:
        """Record an absorbed error on the active poll or reconcile cycle."""
        outcome = ACTIVE_POLL_OUTCOME.get()
        if outcome is not None:
            outcome.note_error(err, optional=optional)

    @staticmethod
    def merge_task_outcome(
        task_outcome: PollOutcome | None, error: Exception | None
    ) -> None:
        """Merge a shared task's absorbed/raised error into the caller's cycle."""
        caller = ACTIVE_POLL_OUTCOME.get()
        if caller is None:
            return
        if task_outcome is not None:
            caller.merge(task_outcome)
        if error is not None:
            caller.note_error(error)


class AdaptivePollBackoff:
    """Track consecutive timeout/rate-limit failures and lengthen poll intervals."""

    def __init__(
        self,
        base_interval: timedelta,
        *,
        failure_threshold: int = POLL_BACKOFF_FAILURE_THRESHOLD,
        recovery_threshold: int = POLL_BACKOFF_RECOVERY_THRESHOLD,
        max_interval: timedelta = POLL_BACKOFF_MAX_INTERVAL,
    ) -> None:
        """Initialize the adaptive backoff state machine."""
        self.base_interval = base_interval
        self.failure_threshold = failure_threshold
        self.recovery_threshold = recovery_threshold
        self.max_interval = max(max_interval, base_interval)
        self.current_interval = base_interval
        self.consecutive_failures = 0
        self.consecutive_successes = 0

    @property
    def is_backed_off(self) -> bool:
        """Return True when the active interval is lengthened above the base."""
        return self.current_interval > self.base_interval

    def record_failure(self, err: Exception) -> timedelta | None:
        """
        Record a poll failure and return the new interval when changed.

        Only HTTP 408, transport timeout, and HTTP 429 failures trigger backoff.
        Any failure interrupts a pending recovery streak.
        """
        self.consecutive_successes = 0
        if not is_backoff_eligible_error(err):
            return None

        self.consecutive_failures += 1
        if self.consecutive_failures < self.failure_threshold:
            return None

        next_interval = min(self.current_interval * 2, self.max_interval)
        retry_after = extract_retry_after_seconds(err)
        if retry_after is not None:
            next_interval = min(
                max(next_interval, timedelta(seconds=retry_after)),
                self.max_interval,
            )

        if next_interval == self.current_interval:
            return None
        self.current_interval = next_interval
        return next_interval

    def record_success(self) -> timedelta | None:
        """Record a successful poll and return the base interval upon recovery."""
        self.consecutive_failures = 0
        if not self.is_backed_off:
            self.consecutive_successes = 0
            return None

        self.consecutive_successes += 1
        if self.consecutive_successes >= self.recovery_threshold:
            self.current_interval = self.base_interval
            self.consecutive_successes = 0
            return self.base_interval
        return None
