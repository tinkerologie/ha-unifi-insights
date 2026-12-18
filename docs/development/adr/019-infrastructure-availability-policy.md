# ADR-019 — An availability policy for Network devices

- **Date:** 2026-12-18
- **Status:** Accepted
- **Issue:** [#610](https://github.com/tinkerologie/ha-unifi-insights/issues/610)

## Context

Some Network devices are offline on purpose. Examples are an access point that
is switched off at night and a switch in a holiday home. The Site Health card
counted every offline device as a problem, so its level was **degraded** for
an expected absence. The UniFi Topology card drew the device in the error
color. A card that always warns hides real faults.

The integration cannot detect the intent. UniFi reports only that the device
is offline. The user must name the devices.

Three constraints apply:

- A policy must not change entities, states, or registry rows. Automations
  depend on them.
- Setup reconciles registry rows against the options. A reload for a setting
  that only changes the cards could change rows for no reason
  ([ADR-016](016-integration-owned-device-groups-panel.md)).
- The cards read versioned payloads
  ([ADR-005](005-bundled-dashboard-cards-with-versioned-contracts.md)).

## Decision

1. **Two policies.** A Network device is **essential** or **optional**. The
   default is essential. An offline optional device is an expected absence. It
   does not lower the health level and does not need attention.
2. **Every gateway is essential.** A site without its gateway has no network.
   The options form does not list gateways. The policy function also ignores a
   gateway ID in the stored options.
3. **Only the offline state is neutral.** An optional device in the `unknown`
   state still needs attention, because no one planned that state.
4. **The entry options store the exceptions.** `optional_devices` maps a site
   ID to a sorted list of device IDs. Essential devices are not stored, so
   existing entries need no migration. A save removes IDs of devices that no
   longer exist. It keeps the IDs of a site without fresh device data.
5. **The rules have one home.** `availability_policy.py` is a flat sibling
   module with no I/O. The options flow, setup, and the snapshot builders use
   its functions.
6. **A policy change is applied in place.** This widens section 5 of ADR-016.
   Two options can now change without a reload: grouping and the policy. The
   integration replaces the runtime policy and signals the open Site Health and
   topology streams. Each stream sends a snapshot only if its revision changed.
   Any other option change reloads the entry as before.
7. **Both card contracts get a new version.**
   - Site Health version 2 adds `optional_offline_count` and
     `optional_offline_devices`. The list has at most five devices. The counts
     for each device kind still show physical states.
   - Site Health version 2 sends `id: null` for a device that is known only by
     its MAC address or an IP address. This applies to both device lists. The
     device and gateway names drop any MAC or IP address they contain, as the
     Optional devices picker labels and the device grouping panel already do
     (`safe_name`), so no address reaches a dashboard user.
   - Topology schema 4 adds `availability_policy` to device nodes. Clients and
     WANs have no policy.

## Alternatives considered

- **Home Assistant device labels.** Users know labels, and no new option is
  necessary. But a label is free text that other features also use. Renaming or
  removing it would change the health level without a warning. Rejected.
- **YAML options for each card.** No backend change is necessary. But the
  health level is calculated in the backend, and each card and dashboard could
  disagree. Rejected.
- **Reload on change.** This is the simplest code. But it makes every entity
  unavailable for a moment and reconciles registry rows for a display setting.
  Rejected. It stays the fallback for all other changes.
- **A stored policy for every device.** The policy would be explicit. But each
  new device would need an entry, and removed devices would leave more stale
  data. Rejected.

## Consequences

- Positive: the health level shows only unexpected problems.
- Positive: open cards update at once, and entities and registry rows do not
  change.
- Negative: the policy does not affect entities. An automation on a device's
  status still runs for an optional device.
- Negative: a browser with an old topology card in its cache shows the existing
  "versions don't match" message until it is refreshed.
- Neutral: an older integration version ignores the stored option.
