# Xiaomi Home CN live property recovery test

27 December 2026, 17:27–17:28 ICT. Tested source revision
82f964c802de9762277132f798ac4fc427f5cfec in an independent Python process
using native HA Core 2026.11.3 dependencies and the current test instance's
authorized access token. Only the property-get API is allowed; no refresh-token
rotation, device control, MQTT login, network routing change or production Box
operation. The real HA test process remains running independently.

## Observed results (seconds from queued recovery phase)

| Time | Outcome |
|---:|---|
| Before fault | Real HTTP 200, 2/2 requested properties matched; 1.503 s. |
| 0.201 | Injected transport timeout in this process (250 ms delay). |
| 0.965 | Early wake during cooldown; both properties retained, retry budget unchanged at one. |
| 5.453 | Injected HTTP 503 (local synthetic response, not Xiaomi response). |
| 15.454 | Real retry sent after 10 s cooldown. |
| 19.822 | Real HTTP 200, 4.368 s response headers. |
| 19.823 | Both callbacks delivered (2/2), including values from actual cloud. |
| 19.918 | Queue empty, retry count 0, circuit breaker reset, timer cleared. |

Actual upstream calls: 2 total (baseline and recovery, both HTTP 200).
Client stats: ok 2, failed 2 (injected), suppressed 1 (no HTTP), requested 8
(includes injected two-property batches), returned 4 actual properties. This
measures HTTP and callback recovery, not device actuation or MQTT delivery.

At 17:28:10, the native HA test remained PID 56081, uptime 36:46,
HTTP 200, MQTT established, zero new ERROR/timeout/401/96009 lines.
Grant mtime remained 16:05:22. The read-only test made no grant writes.

## Reproduce intentionally (requires authorized local test configuration)

From the fork checkout:
```sh
cd ~/Desktop/code/ha_xiaomi_home
PYTHONPATH="$PWD" ~/Desktop/code/ha-xiaomi-test/.venv/bin/python \
  test/ha_live_property_recovery.py \
  ~/Desktop/code/ha-xiaomi-test/config
```

The two errors were synthetic; real WAN outage recovery, larger samples,
end-to-end MQTT event delivery and natural refresh-token rotation remain
unverified. Do not extrapolate p50/p95 or availability from two batches.
