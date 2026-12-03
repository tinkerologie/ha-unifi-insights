# ADR-017 — UniFi Drive read-only monitoring via `X-API-Key` in v1

- **Date:** 2026-12-03
- **Status:** Accepted
- **Issue:** [#546](https://github.com/tinkerologie/ha-unifi-insights/issues/546) (upstream: [unifi-official-api#106](https://github.com/tinkerologie/unifi-official-api/issues/106))

## Context

Users with UniFi UNAS and UNAS Pro consoles running **UniFi Drive** want to
monitor storage pool capacity and health, per-disk SMART status and
temperatures, and NAS system telemetry (CPU, memory, network throughput, and fan
profile) in Home Assistant. Existing storage telemetry in UniFi Insights only
covers Network console filesystems and limited Protect NVR fields.

On UniFi OS consoles running UniFi Drive, local REST endpoints sit behind the
console reverse proxy (`/api/system` and `/proxy/drive/api/...`), and access
splits across two authentication scopes:

- **Device API key (`X-API-Key`):** authorizes device-wide read-only telemetry
  (`/api/system` short payload, `/proxy/drive/api/v2/storage`,
  `/proxy/drive/api/v2/systems/device-info`,
  `/proxy/drive/api/v2/systems/network-io`, and
  `/proxy/drive/api/v2/systems/fan-control` read).
- **Local-account session (username/password cookie + CSRF token):** required
  for shared drives (`/proxy/drive/api/v2/drives`), storage I/O stats, backup
  task counts, local user counts, and write controls (fan profile writes,
  reboot, poweroff, firmware updates).

During console boot or firmware updates, the UniFi OS proxy can return `3xx`
redirects or `2xx` `text/html` web UI pages instead of JSON; treating those as
authentication rejections would trigger spurious reauthentication flows.

## Decision

1. **Canonical domain naming.** Use **UniFi Drive** (`drive`, `UniFiDriveClient`,
   `UnifiInsightsDriveCoordinator`, `UnifiDriveEntity`) across API clients,
   coordinators, entities, and docs, reserving **UNAS** for hardware console
   examples.
2. **Upstream client first (ADR-008).** Implement `UniFiDriveClient` upstream
   in `unifi-official-api` (`src/unifi_official_api/drive/`) over
   `BaseUniFiClient` with `ApiKeyAuth`, injected `aiohttp.ClientSession`
   (`inject-websession`), and `allow_redirects=False`. Classify `3xx` UI
   redirects and `2xx` HTML responses as retryable unavailable/connection
   errors; treat only `401`/`403` JSON refusals as authentication failures.
   Keep Pydantic v2 models permissive (`extra="allow"`) and guard optional
   fields defensively against fixture data (explicitly documenting live-hardware
   verification status until tested against a live UNAS console).
3. **Strictly read-only `X-API-Key` scope in v1.** Limit v1 to the
   API-key-authorized read-only endpoints (`/api/system`, `storage`,
   `device-info`, `network-io`, `fan-control` read). Do not store local-account
   passwords in v1; defer session-only reads (shares, storage I/O stats, backup
   task counts, user counts) and write actions to a future decision.
4. **Local `Console entry` auto-probing and identity fallback (ADR-004).** Probe
   UniFi Drive automatically on existing Local console entries (supporting both
   Drive-only UNAS consoles and multi-app consoles) without adding a fourth
   connection type. Extend `console_identity.py` so normalized Drive
   `/api/system` MAC acts as the **third** fallback for `unique_id`, only when
   neither a Network gateway/Cloud Key MAC nor a Protect NVR MAC is available.
5. **Standalone Drive coordinator (ADR-002).** Add
   `UnifiInsightsDriveCoordinator` on `entry.runtime_data` polling every 30
   seconds. Treat `storage` and `device-info` as core reads (failure marks all
   Drive entities unavailable) while isolating `network-io` and `fan-control` as
   optional reads (failure marks only their dependent entities unavailable).
6. **Hub, pool, and disk device hierarchy and entities.** Represent the console
   as a Drive hub device plus child Home Assistant devices per storage pool and
   per physical disk linked via `via_device_id`, with stale-device cleanup when
   disks or pools are removed. Place entities in `sensor.py` and
   `binary_sensor.py` (ADR-007/ADR-011) with `UnifiDriveEntity` in `entity.py`:
   - _Enabled by default:_ hub Online, Storage problem, Storage usage % / used /
     free / total, Disks at risk, CPU usage %, CPU temperature, Memory usage %,
     Network RX/TX rate, Fan profile; per-pool Pool problem, Usage %, Used /
     Free / Total capacity, Pool status; per-disk Disk problem, Temperature,
     SMART status.
   - _Disabled by default (diagnostic):_ hub Pool count, NIC link speed,
     Uptime, UniFi OS version, Drive app version; per-pool RAID level; per-disk
     Power-on hours, Capacity, Bad sectors / Wear level.
   - _Repairs & Diagnostics:_ raise non-persistent Repair issues on failing
     disks (`IssueSeverity.ERROR`) or degraded/failed pools
     (`IssueSeverity.WARNING`/`ERROR`) using safe bay/pool labels only,
     auto-deleting on recovery, removal, or entry unload/shutdown; expose a
     redacted `drive` summary in `diagnostics.py` (no serial numbers, MACs,
     IPs, or credentials).

## Alternatives considered

- **Add local-account username/password login in v1.** Unlocks shares, storage
  I/O stats, backup counts, and power/fan writes immediately, but requires
  storing user passwords, managing CSRF/`TOKEN` cookies, and duplicating
  credential flows when `X-API-Key` already covers core storage/SMART/system
  telemetry. Deferred to a separate future decision.
- **Create a dedicated UNAS connection mode in `config_flow.py`.** Fragments
  local console setup and deviates from how Network, Protect, and InnerSpace
  share one Local `Console entry`. Rejected.
- **Add Drive to `FacadeCoordinator`.** Couples 30-second UNAS storage polling
  to Network/Protect snapshot rebuilds. Rejected in favour of a standalone
  coordinator (matching Access).
- **Keep all Drive entities flat on the hub device.** Clutters multi-bay setups
  and breaks per-disk/per-pool grouping in Home Assistant. Rejected.

## Consequences

- Positive: UNAS consoles work out of the box on Local entries using only an
  API key, with zero SSH or NAS-side agent installation and clean per-disk /
  per-pool device pages.
- Positive: Existing Network and Protect `unique_id` values are unaffected
  because Drive MAC is only the third fallback.
- Negative: Shares, storage I/O stats, backup task counts, and control actions
  (fan writes, reboot, poweroff, updates) are unavailable in v1 until a future
  ADR adds optional local-account session support.
- Neutral: Because `/proxy/drive/api/v2/*` is an undocumented local proxy API,
  v1 relies on defensive `extra="allow"` models and sanitized fixtures until
  verified against live UNAS hardware.
