# Cloud resilience experiment (v0.5.0)

## Scope

Personal, non-commercial Home Assistant use under the upstream license.
Baseline: Xiaomi Home v0.5.0, commit
`75b3acb6325a3a8d295688b13904737d6738a6a5`.
This is an experimental branch, not a release or a deployed integration.
It changes neither the selected cloud region, OAuth client identity,
device eligibility rules, TLS verification, nor the device registry.
Cloud endpoint routing and physical network latency are not changed.

## Trace and findings

| Priority | Baseline evidence | Failure mode | Experiment |
|---|---|---|---|
| P0 | [OAuth refresh](https://github.com/XiaoMi/ha_xiaomi_home/blob/v0.5.0/custom_components/xiaomi_home/miot/miot_client.py#L541-L599), [OAuth response](https://github.com/XiaoMi/ha_xiaomi_home/blob/v0.5.0/custom_components/xiaomi_home/miot/miot_cloud.py#L165-L204) | Error ends refresh scheduling; network-up callback is not repeated if generic Internet remains online. A revoked refresh token cannot be repaired by retry. Token response may be logged. | Typed 96009/401, one shielded refresh task per entry, automatic capped exponential retry (10–300 s, jitter), explicit reconnect and device-list refresh on recovery. A rejected refresh token requires new authorization; no repeated calls with the same revoked token. Remove auth credential logging. |
| P0 | [Storage write](https://github.com/XiaoMi/ha_xiaomi_home/blob/v0.5.0/custom_components/xiaomi_home/miot/miot_storage.py#L194-L230) | Truncates existing config before writing; rotation before successful persistence can leave old/invalid token. | Save before using new credentials, retain pending rotation in memory if storage fails, atomic same-directory config replacement, fsync file, restrictive mode. Do not overwrite a newer manually authorized token on subsequent retry. No claim of durability across all sudden power losses/filesystem failures. |
| P1 | [Network transition](https://github.com/XiaoMi/ha_xiaomi_home/blob/v0.5.0/custom_components/xiaomi_home/miot/miot_client.py#L1034-L1051), [MQTT state](https://github.com/XiaoMi/ha_xiaomi_home/blob/v0.5.0/custom_components/xiaomi_home/miot/miot_client.py#L1096-L1130) | Generic Internet status is not regional HTTP or MQTT health. Broker disconnect marks cloud devices offline even if HTTP still works. | Keep HTTP availability on MQTT loss until two failed coarse device-list checks; poll device list only while MQTT down (60–70 s); leave live LAN/gateway state intact. Coalesce full-list fetches. A valid empty list is distinct from malformed/absent response. |
| P1 | [Cloud batching](https://github.com/XiaoMi/ha_xiaomi_home/blob/v0.5.0/custom_components/xiaomi_home/miot/miot_cloud.py#L762-L845) | Shared Future may be cancelled by one waiter; subsequent set_result fails, risking stuck queue. Partial/duplicate/unsolicited results can leave inconsistent pending batches. Slow transport can cause repeated timeouts. | Shield shared future, settle each key once, ignore unsolicited/duplicate entries. On transport timeout, connection error or selected 429/5xx, property-read cooldown 5–60 s, single half-open probe. No new proactive request, no blocking/retrying writes. Respect existing 150-property aggregation and session pooling. |
| P1 | [Read fallback](https://github.com/XiaoMi/ha_xiaomi_home/blob/v0.5.0/custom_components/xiaomi_home/miot/miot_client.py#L734-L774), [bulk fallback](https://github.com/XiaoMi/ha_xiaomi_home/blob/v0.5.0/custom_components/xiaomi_home/miot/miot_client.py#L1656-L1825) | False, 0 and empty string treated as missing by direct read. Partial cloud results silently drop missing keys. Local fallback pops ineligible requests and may put coroutine objects back under wrong keys. | Preserve falsey values, try only missing properties through eligible existing routes (one read per device in this partial-result cycle); retain original keys/params on full fallback failure. No local fallback in cloud-only mode. Do not add unsupported devices or bypass existing LAN limits. |

## What remains deliberately unchanged

- Cloud commands/actions are not automatically replayed after timeout/401,
  and an uncertain local write is never repeated through the cloud.
- No blanket LAN-first bulk polling: some devices are sensitive to rapid reads.
  Missing properties with no eligible local route or a failed one-shot fallback
  may remain unknown until a later request/push.
- Upstream MQTT reconnect backoff (10–600 s) and transport deadlines are retained.
  HTTP device-list checks are not a substitute for real MQTT push delivery.
- No new background ping probe or VPN/proxy. Generic network monitoring still
  uses upstream logic; distinguish real regional endpoint reliability with
  measured traffic before redesigning network detection.
- Do not attempt to fix an actually revoked token by changing DNS, region,
  disabling TLS verification or retrying credentials endlessly.

## Offline verification

Run:
```sh
pip install pytest pytest-asyncio pytest-dependency zeroconf paho-mqtt psutil cryptography python-slugify pyyaml aiohttp
pytest -q -m github test/
pytest -q -m github test/check_rule_format.py
```

The new regressions exercise the production client using fake storage, MQTT,
and HTTP transports, with no real accounts or device writes. They include
fault injection, concurrency, cancellation, missing values, invalid lists,
local fallback, stale 401, MQTT/HTTP independence and atomic save failure.
A synthetic timeout followed by 20 read attempts sends only one upstream
request until the cooldown; the half-open probe sends one more. This is a call
count test, not a network latency benchmark. Six selected regression cases
were also exercised against the baseline and failed, as expected.
Live interactive/account/network tests are excluded by the upstream CI marker.

## Deployment validation plan (not yet run)

1. Reauthorize the existing integration if credentials were revoked; preserve
   existing entity IDs and region. Record a baseline on unmodified v0.5.0.
2. Verify read-only availability and property values for cloud-only and
   LAN-capable devices, then measure API/MQTT p50/p95, errors, time-to-recovery,
   unavailable duration and host CPU/RSS over 24–48 h.
3. In an isolated environment inject HTTP delay, 503/429, dropped responses,
   401, MQTT-only outage and network transition. Confirm recovery, no
   repeated revoked-token attempts and no changes to local routes. Keep
   commands out of network fault tests unless a safe endpoint is selected.
4. Only after baseline comparison, install the branch with the same integration
   domain and backup/rollback the component directory. Do not delete storage
   or re-add the integration. Roll back if availability, CPU or event delivery
   regresses. Test the gateway/cert path on real hardware separately.
5. If cross-border latency remains material, compare existing direct path
   against an authorized alternate egress with identical CN endpoint and TLS
   identity. Do not infer that a different country/region endpoint serves
   the same account/device data.

## Second pass: OAuth lifecycle and HA 2026.11 integration smoke

A minimal native HA Core installation reproduced a 404 at
`/api/webhook/<id>`: registration of a handler did not initialize the HTTP
webhook component. The manifest now explicitly depends on `webhook`.

An actual duplicate-account setup reached `already_configured` **after**
writing a new grant to the existing account/region's file, followed by two
unclosed aiohttp sessions. The previous flow had a different client UUID.
The failure was not a cloud timeout. The new flow checks account uniqueness
before persistence and defers device-cache and grant writes until the final
accepted setup step. Owned HTTP and OAuth sessions and webhook state are cleaned
on success, abort and cancellation; reauth uses its own OAuth/UID-probe client,
one-time state, and closes the probe in a finally block. Runtime grant replacement
and refresh share a lock, so a late rotation cannot overwrite the new grant.

A transient failure at the proactive refresh threshold no longer makes a
still-valid, already-applied access token unusable. Actual token expiry is
stored separately; older grants with expires_in can derive it from the old
0.7 threshold. This fallback is explicitly disallowed after a confirmed 401,
revocation, uncertain persisted rotation, or actual expiry. Retry remains
bounded and is scheduled before the remaining validity margin.

Per-entity setup logs now use DEBUG; OAuth callback codes, authorization URLs
and raw home inventories are not logged. Cloud property reads report a bounded
activity-driven aggregate window (requests, results, failed attempts, suppressed
attempts, mean/max latency) instead of repeated per-request error payloads.
No new traffic is generated by telemetry. Latency is client API time, not
device round-trip or MQTT delivery delay. HA 2026.11 native temperature
properties replace deprecated ones where supported; legacy property names are
retained on older HA. Tracker state and battery attribute are preserved without
overriding the deprecated HA properties.

Verification (2026-12-27):
- 43 CI-marked tests passed, 28 live/interactive excluded; 10 format tests.
- Six additional source-level regression tests run with real HA Core 2026.11.3
  imports and mocked OAuth/HTTP. They cover duplicate/final commit, cancellation,
  callback replay, successful flow progression, and platform API compatibility.
  Run `PYTHONPATH=. <HA-venv>/bin/python test/ha_native_smoke.py`.
- The preceding revision failed four of the initial five native regression
  cases (including duplicate persistence, cancellation cleanup and deprecated
  API contract); the new revision passed all five, then added the final-commit
  case.
- A fresh isolated HA Core 2026.11.3 test instance loaded the revised component,
  reused its existing authorized session and reconnected to the CN broker
  after controlled process restarts. No new OAuth error, session-leak error,
  or deprecated-property warning was observed in the startup window. This
  verifies startup/reconnect, not multi-day token rotation, end-to-end MQTT
  event latency, real-device actuation, or a controlled live regional outage.

The fault-injection tests run locally with synthetic transports. A live
upstream-versus-fork latency/availability A/B and 24–48 hour soak remain
required before production rollout. The existing production instance has
not been changed by this revision.

## Third pass: coordinate the bulk refresh queue with the read breaker

During the local CN soak, a real property-read timeout was followed three
seconds later by an HTTP-client error. The source explains why this can
happen: the queue retried every 3 seconds while the transport breaker started
with a 5-second cooldown (doubling to a maximum of 60 seconds). A suppressed
request was counted exactly like a failed upstream request; repeated early
wakes could exhaust the budget without making a network request. The live
log alone does not prove the second error was a breaker deferral.

The scheduler now distinguishes a typed breaker deferral from a real attempt,
retains pending properties, tries eligible local routes, and waits at least
the remaining cooldown before attempting the next bulk read. While another
caller owns a half-open probe it waits at least 3 seconds instead of spinning.
The original budget (one initial attempt plus three retries) still applies
to failed attempts; no changes to write/replay behavior.

Three offline regressions cover repeated timeouts (5/10/20-second cooldowns),
an early wake without losing queued work or retry budget, local fallback
during another caller's half-open probe, and the bounded failure budget.
Two tests failed on the preceding revision and all three pass with this fix.
Total: 46 CI-marked tests, 10 format checks and 6 native HA smoke tests pass.
This establishes scheduler recovery under synthetic faults, not guaranteed
recovery during a real Xiaomi regional outage.

## Fourth pass: existing expired grants must offer interactive re-authentication

On the TV Box, after enabling the existing China and Singapore entries,
the retry logs showed a generic MIoTOauthError and increasing backoff.
Both persisted grants had expired (legacy expires_in = 259200 seconds);
the provider's exact error code was not visible in the old log. The
Configure dialog incorrectly returned network_connect_error because its
guard required a specifically classified revoked grant. The network check
was short-circuited for generic OAuth errors.

Keep terminal rejection and transient error semantics separate. An explicit
Configure action now qualifies for re-authentication if the stored grant
has actually expired (using actual expiry or the legacy 0.7 threshold plus
the remaining lifetime), or is known revoked; it still requires the network
check to pass. A still-valid grant with a transient failure does not force
the user through OAuth. A completed but not yet durably stored rotation is
not treated as an expired grant. Numeric response codes, including decimal
string forms, are normalized; structured HTTP status and numeric provider
code are logged without response text, URLs, or tokens.

Verification: 51 CI-marked tests, 10 format tests, 8 native HA 2026.11.3
smoke tests. Four new targeted unit cases and the existing-entry Configure
flow regression failed before this change and pass afterward. The actual
old grants on the Box are expired; the precise upstream response from the
previous revision remains unknown. Re-authentication must be completed
interactively, against the existing entry, without recreating device or
entity configuration.

## Fifth pass: diagnose the authorization-code exchange and preserve live grant

The existing-entry Configure flow now opens, but the 18:09 China callback
reached HA and failed specifically in the code-to-token exchange. The
previous log captured the exception class only. Older-grant refresh on
both regions returned HTTP 200 with provider code -6. Clock skew was
approximately 0–1 seconds, and unauthenticated endpoint probes from both
Mac and Box returned HTTP 200 / -8. Current China DNS candidates matched
on both machines. Upstream issue #1091 describes a similar -6 response
varying by CDN node; that is a hypothesis, not a proven cause here.

For manual existing-entry reauth, request explicit fresh consent; record only
the HTTP status, numeric provider code and connected IP when exposed by
aiohttp. No token, code, URL, state or raw response body is logged. Do not
replay a one-time authorization code or pin arbitrary external IPs. After
a successful exchange, close the account-identity probe even for a mismatch
and use the serialized runtime grant replacement method, rather than
independently updating credentials while the refresh worker is running.

Verification: 52 CI-marked tests, 10 format checks, 10 native HA tests.
Added tests for safe endpoint diagnostics, explicit consent, account mismatch
and serialized grant replacement. Real authorization has to be attempted
again by the account owner; a CDN-related error is not fixed merely by
logging it.

## Sixth pass: restore the upstream authorize URL

A side-by-side login on 28 December (HA 2026.10.1, China region) succeeded
with upstream v0.5.0 and failed on this branch with HTTP 200 / provider code
-6 at the code exchange. The token requests were identical; only the
authorize URL differed. Both flows again send the client's device-bound
`state` and the upstream `skip_confirm` form. This replaces the random state
and explicit consent described above. The two changes were reverted
together, so which of them Xiaomi rejects is not established.

A login with the fixed branch (same setup) then succeeded.
