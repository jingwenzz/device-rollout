# device-rollout

Config version management and staged rollout for a simulated device fleet.

The platform tracks what each device should run (desired) and what it
actually runs (reported). Devices apply a new config version all or
nothing and answer with an ack, so a sent command is never confused
with an applied one. See `docs/design.md` for the full design: the
desired and reported model, the ack semantics, the rollout state
machine, and how duplicate and out of order messages are handled.

v1 uses simulated devices only. No real hardware, no firmware updates,
no multi tenancy, and no permissions system.

## Current state

The device simulator is in place. A simulated device can start, send
heartbeats carrying its current version, receive a desired version,
apply it and ack, or fail the apply when a failure is injected.

The platform backend skeleton is in place too. It stores config
versions and the device registry in SQLite: every device record holds
its desired and reported version, desired is written only by the
platform, reported only from device messages, and a device status
(offline, in sync, pending, failed) is derived from the record, the
heartbeat timeout and the ack log instead of being stored.

The sync loop is in place. It delivers a device desired version with
a per device increasing sequence, hands the device ack back to the
platform, and only then does reported move. Syncing a device that is
already in sync sends nothing and produces no second ack, a duplicate
ack is not double counted, and a stale applied ack is logged without
moving reported state.

The staged rollout engine is in place. A rollout freezes its target
version and device list in draft, then attempts one batch at a time:
only the current batch gets the target as its desired version, each
device in the batch is synced once, and the batch progress counts
applied, failed and skipped (offline) separately before the overall
progress sums them up.

Failure threshold pausing and rollback are in place too. After each
batch the engine compares the batch failure rate, failed divided by
applied plus failed so offline devices never count as failures,
against the rollout threshold. At or above the threshold the rollout
pauses and assigns no further batch until it is resumed, and a
rollout can also be paused manually. Rolling back sets the desired
version of every already assigned device back to the previous
version and syncs it through the normal loop, so a device that
applied the target applies the older config and acks it, while a
device that never left the previous version needs no apply at all.
The rollout then ends in the rolled back state.

Offline and reconnect catch up are in place too. A device that is
offline when its batch runs is skipped and blocks nothing, and a
rollout can complete while it stays behind with its desired version
kept on the platform. On reconnect the device always sends a
heartbeat first, so the platform stops deriving offline for it even
when it was already in sync, and then it runs the normal sync path
to the current desired version. Catch up is one jump to that latest
version: versions published while the device was offline are not
replayed, and if a rollback moved its desired version back while it
was offline, reconnecting simply finds it in sync on the old version.

That completes the v1 scope in `docs/design.md`: simulated devices,
a platform that keeps desired and reported apart, an idempotent
sync loop, staged rollouts with failure threshold pausing and
rollback, and offline catch up, all covered by the test suite and
walked end to end by the full fleet demo below.

## Run the tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The tests use only the standard library. They cover heartbeats,
successful applies, duplicate and stale assignments, rollback to a
lower version carried by a newer sequence, injected failures, and
offline behaviour, plus the platform side: config publishing and
version links, registry behaviour, desired versus reported queries,
derived status, and persistence across reopening the database, plus
the sync loop: ack driven reported updates, duplicate sync and
duplicate ack idempotency, stale ack handling, and failed status,
plus the rollout engine: batch planning by count and by percentage,
one batch at a time assignment, per batch and overall progress,
failure rate pausing at the threshold, resume, and rollback to the
previous version through the normal sync path, plus reconnect catch
up: skipping offline devices, jumping straight to the latest desired
version on reconnect, and staying on the old version after a
rollback that happened while offline, plus a subprocess test that
runs the full fleet demo and checks its pause, retry and completion
output.

## Run the demos

```bash
PYTHONPATH=src python3 examples/demo_device.py
PYTHONPATH=src python3 examples/demo_platform.py
PYTHONPATH=src python3 examples/demo_sync.py
PYTHONPATH=src python3 examples/demo_rollout.py
PYTHONPATH=src python3 examples/demo_pause_rollback.py
PYTHONPATH=src python3 examples/demo_reconnect.py
PYTHONPATH=src python3 examples/demo_full.py
```

The device demo walks one healthy device and one device that is set
to fail version 2 through an assignment, a duplicate delivery, and a
retry after the failure is cleared.

The platform demo publishes two config versions, registers three
devices, and sets a new desired version for two of them. It shows the
gap the rest of the system exists to close: desired moves on intent
alone, reported only moves when a device actually applies.

The sync demo closes that gap for three devices set to desired v2:
one applies, one fails and stays on v1 with a failed status, and one
offline device is skipped. A duplicate sync produces no second ack,
and clearing the failure lets a retry bring the failed device in sync.

The rollout demo moves five devices to v2 in batches of two. It
prints each batch result and the running progress, with one failing
device and one offline device counted as failed and skipped rather
than hidden.

The pause and rollback demo runs the same fleet shape with a
failure threshold of 0.5. One failure in the first batch of two
reaches the threshold, the rollout pauses before the second batch
is assigned, and the rollback then returns the device that applied
v2 to v1 through the same desired and ack path.

The reconnect demo rolls three devices to v2 while one is offline,
then publishes v3 as that device desired version while it is still
offline. On reconnect the device heartbeats, jumps straight to v3
in a single apply, and never applies the missed v2.

The full fleet demo is the end to end run: twenty devices move
from v1 to v2 in batches of four. Two injected failures in the
second batch reach the failure threshold and pause the rollout
with twelve devices remaining. The operator clears the failures,
retries the two failed devices through the normal sync loop,
resumes, and the remaining batches complete, ending with all
twenty devices in sync on v2. The batch log keeps the two original
failures on record, so the demo prints the final device table as
the authoritative end state.
