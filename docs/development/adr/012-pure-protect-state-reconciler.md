# ADR-012: A pure reconciler for Protect state

**Date:** 2026-10-20
**Status:** Accepted (decided in the [design review](https://github.com/tinkerologie/ha-unifi-insights/issues/340#issuecomment-6281663377) of [#340](https://github.com/tinkerologie/ha-unifi-insights/issues/340), part of [#343](https://github.com/tinkerologie/ha-unifi-insights/issues/343); implements the `protect_ws.py` / `protect_events.py` seam of [ADR-007](./007-flat-home-assistant-module-layout.md) and ends the size exception in point 4 of [ADR-009](./009-amend-flat-module-layout.md))

## Context

The Protect coordinator has two sources that race each other: the "devices" and "events" WebSocket streams, and a 30 s REST poll. Before #340, `coordinators/protect.py` was 3,482 lines, just under ADR-009's 3,500-line cap. Every rule about which source wins was a private method that changed `self.data` in place:

- sensor door, motion, tamper and leak state preserved against older REST answers;
- the NVR and siren generation guard;
- alarm hub tamper overlays;
- siren stop guards;
- the motion, smart-detect and ring latches and their five-minute sweep;
- the bounded empty, 404 and transient-error windows;
- missing-poll eviction.

The state behind those rules sat in 15 private trackers, read with two clocks. The rules could only be tested by building a coordinator, poking its trackers and calling the private methods: 63 tests and 4 helpers did exactly that. ADR-010 had already made command overlays copy-on-write. The frame and poll paths had not.

## Decision

1. **`coordinators/protect_events.py` is a pure, functional reconciler:**

   ```python
   reconcile(state, cache, input, now) -> Step(state, cache, effects)
   begin_request(state, family, now) -> RequestStamp
   ```

   - `state` is a frozen `ReconcilerState` that replaces the 15 trackers.
   - `now` is an `Instant` that carries both clocks: monotonic for request stamps, WebSocket recency, tamper records and the siren guard TTL; wall time for latch starts and expiry and the siren stop fallback.
   - The inputs are typed: `DeviceFrame`, `EventFrame`, `RestBatch(RequestStamp, outcome)`, `PollStarted`, `StreamReconnected`, `PollCompleted`, `SirenStopped` and `CommandOverlay`.
   - The effects are data: `PublishUpdate(mark_success)`, `RemoveDevice`, `DispatchDigitalInput`, `ForgetGlobalAlarmManagerAnswer`, `Escalate` and `Log`. The global alarm manager probe stays with the coordinator, but the reconciler decides when its answer is void: once no NVR manages its own arm mode, it emits `ForgetGlobalAlarmManagerAnswer` ahead of any `PublishUpdate` (#559).
   - The module imports nothing from Home Assistant or `unifi_official_api`, imports no `time` and never reads a clock. A test parses it and enforces this.

2. **`coordinators/protect_ws.py` parses frames and tracks stream health.** It turns a raw frame into a `DeviceFrame`, `EventFrame`, `RateLimited` or nothing, keeps each stream's health, and owns the warn-once flags.
3. **The coordinator does the I/O and carries out the effects.** `coordinators/protect.py` keeps the REST fetches, the family support bookkeeping, the global alarm manager probe, the WebSocket lifecycle, the timers, the debouncer and the commands.
   - `_apply(input)` is the only writer of the reconciler state. It commits the new state and cache, then runs the effects in order.
   - A fetcher stamps its request with `begin_request` before the `await` and applies the answer with no `await` in between.
   - Liveviews are the one REST answer that does not go through the reconciler: they have no frames, latches or eviction, so the coordinator writes them itself, copy-on-write.
   - No coordinator code holds `self.data` or the reconciler state across an `await` to write from it.
4. **The cache is copy-on-write everywhere** (as ADR-010 does for overlays). A step returns a new root when anything changed and shares every untouched collection and record. The notification calls stay exactly as they were: a device frame calls `async_set_updated_data`, which also re-arms the poll timer; an event frame, a siren stop and a command overlay call `async_update_listeners`; a REST answer, a poll boundary and a reconnect notify nobody.
5. **Behavior is preserved, quirks included.** Each quirk found in the review is pinned by a test whose ID contains `quirk` and has its own follow-up issue (see Consequences). Fixing one is a separate, reviewed change.

## Alternatives considered

### Option A: A stateful reconciler object owned by the coordinator

- Pros: fewer types; the coordinator calls methods, as before.
- Cons: the state is still changed in place behind the coordinator's back, so a test still has to build one and inspect private fields, and nothing stops a method from reading a clock or the cache across an `await`.

### Option B: Split `protect.py` by device family

- Pros: every module gets smaller.
- Cons: the races are between sources, not families. Sensors, sirens and alarm hubs each mix frames, REST and timers, so a family split would copy the clocks, generation counters and eviction into several modules.

### Option C: A pure, functional reconciler with effects as data (chosen)

- Pros: every rule is testable as a table of inputs and expected steps (151 tests), with checks that the inputs are never changed. Both clocks are explicit. `protect.py` falls under ADR-007's 2,000-line budget.
- Cons: more types, and every cache change pays for a shallow copy of the collections it touches.

## Consequences

### Positive

- `coordinators/protect.py` is about 1,770 lines, which ends ADR-009's size exception. `protect_events.py` is about 1,690 and `protect_ws.py` about 300.
- Tests reach the coordinator through its real seams: frames through the WebSocket callbacks, REST through the client mocks, polls through the public refresh. Eight characterization scenarios in `tests/coordinators/test_protect_scenarios.py` passed unchanged through the whole refactor.
- Listeners can never see a half-applied step. An input that makes `reconcile` raise commits nothing; once it returns, `_apply` commits the new state and cache before running the effects, so an effect that fails (a listener or the registry removal raising) does not roll the step back.

### Negative

- Each new or changed event copies its event type's map in the event store. The store keeps an event 25 hours (the timeline's 24 plus an hour of margin), so the copy is bounded by about a day of events of that type ([#379](https://github.com/tinkerologie/ha-unifi-insights/issues/379)).
- Reconciler logs keep the `coordinators.protect` logger name, so they read as the coordinator's lines.

### Neutral

- The quirks the review found are all fixed, each by its follow-up issue. Event frames, device frames and the poll's start sweep the event store at most every five minutes and drop events first seen more than 25 hours ago, and an unstored event that started more than 25 hours ago is not stored, so the store no longer grows without limit, a late frame cannot bring back a dropped event, and the store still holds every event the 24-hour timeline shows ([#379](https://github.com/tinkerologie/ha-unifi-insights/issues/379)). Changing point 4: every device frame also runs the latch sweep, and a frame that publishes nothing else notifies listeners when the sweep ends a latch ([#381](https://github.com/tinkerologie/ha-unifi-insights/issues/381)); a reconnect sweep that ends a latch notifies listeners without re-arming the poll timer ([#382](https://github.com/tinkerologie/ha-unifi-insights/issues/382)); a REST rebuild of a light drops its motion latch as it does a camera's ([#383](https://github.com/tinkerologie/ha-unifi-insights/issues/383)); and a frame with an unknown model key publishes nothing, so it no longer re-arms the poll timer ([#384](https://github.com/tinkerologie/ha-unifi-insights/issues/384)).
