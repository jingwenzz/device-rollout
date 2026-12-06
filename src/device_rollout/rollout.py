"""The staged rollout engine: batches, pause and rollback.

A rollout moves a chosen set of devices to one target version in
batches instead of all at once. This module owns the grouping, the
bookkeeping and the safety stops:

1. ``create_rollout`` freezes the target version, the ordered device
   list, the batch plan and the failure threshold, either a fixed
   count per batch or a percentage of the fleet. The rollout starts
   in ``draft`` and no device desired version is changed yet.
2. ``start`` moves the rollout to ``rolling``.
3. ``run_next_batch`` handles exactly one batch: it sets the target
   as the desired version for that batch's devices only, then runs
   the existing sync loop once per device and records what came
   back. Devices in later batches keep their previous desired
   version until their own batch runs.
4. After each batch the failure rate of that batch is checked:
   ``failed / (applied + failed)``, with offline devices counted as
   skipped and never as failures. When the rate reaches the rollout
   failure threshold the rollout moves to ``paused`` and no further
   batch is assigned until ``resume`` is called. A rollout can also
   be paused manually with ``pause``.
5. ``rollback`` is a desired state change, not a special device
   command. Every device that had been assigned the target version
   gets its desired version set back to the rollout previous
   version and is synced once through the normal loop, so devices
   that applied the target apply the older config and ack it, and
   devices that never left the previous version stay untouched in
   reported state. The rollout then sits in the terminal
   ``rolled_back`` state.
6. When the last batch has been attempted without a pause the
   rollout moves to ``completed``. Completed here means every batch
   was attempted, not that every device succeeded: the per batch
   and overall progress counts show applied, failed and skipped
   separately.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .messages import Ack
from .platform import Platform
from .sync import SyncLoop

DEFAULT_FAILURE_THRESHOLD = 0.5


@dataclass(frozen=True)
class BatchProgress:
    """What happened in one attempted batch."""

    batch_index: int
    device_ids: tuple[str, ...]
    attempted: int
    applied: int
    failed: int
    skipped: int
    results: dict[str, str]

    @property
    def failure_rate(self) -> float:
        """Failed share of the devices that answered, per the design.

        Offline devices are skipped and stay out of both sides of
        the fraction, so a batch where nobody answered has rate 0.
        """
        answered = self.applied + self.failed
        if answered == 0:
            return 0.0
        return self.failed / answered


@dataclass(frozen=True)
class RolloutProgress:
    """Rollout wide progress, summed from the attempted batches."""

    state: str
    target_version: int
    total_devices: int
    total_batches: int
    completed_batches: int
    attempted: int
    applied: int
    failed: int
    skipped: int
    remaining_devices: int


@dataclass(frozen=True)
class RollbackProgress:
    """What happened when a rollout was rolled back."""

    previous_version: int
    attempted: int
    applied: int
    failed: int
    skipped: int
    results: dict[str, str]


@dataclass
class Rollout:
    """One rollout and its batch plan."""

    rollout_id: str
    target_version: int
    previous_version: int | None
    device_ids: tuple[str, ...]
    batches: tuple[tuple[str, ...], ...]
    failure_threshold: float = DEFAULT_FAILURE_THRESHOLD
    state: str = "draft"
    batch_results: list[BatchProgress] = field(default_factory=list)
    rollback_result: RollbackProgress | None = None

    @property
    def next_batch_index(self) -> int:
        return len(self.batch_results)

    @property
    def assigned_device_ids(self) -> tuple[str, ...]:
        """Devices already given the target desired version, in order."""
        return tuple(
            device_id
            for batch in self.batch_results
            for device_id in batch.device_ids
        )


class RolloutEngine:
    """Create and run staged rollouts over one platform."""

    def __init__(self, platform: Platform, sync_loop: SyncLoop) -> None:
        self._platform = platform
        self._sync_loop = sync_loop
        self._rollouts: dict[str, Rollout] = {}
        self._counter = 0

    def create_rollout(
        self,
        target_version: int,
        device_ids: list[str] | tuple[str, ...],
        *,
        batch_size: int | None = None,
        batch_percent: float | None = None,
        failure_threshold: float = DEFAULT_FAILURE_THRESHOLD,
    ) -> Rollout:
        """Plan a rollout in ``draft``; no desired version moves yet.

        Exactly one sizing mode is required: ``batch_size`` as a
        device count, or ``batch_percent`` as a percentage of the
        device list (rounded up, so a partial batch still holds at
        least one device). Device order is preserved in the batches.
        ``failure_threshold`` is the batch failure rate at which the
        rollout pauses automatically; it must be in (0, 1].
        """
        if (batch_size is None) == (batch_percent is None):
            raise ValueError("give exactly one of batch_size or batch_percent")
        if not 0 < failure_threshold <= 1:
            raise ValueError("failure_threshold must be in (0, 1]")
        config = self._platform.get_config(target_version)
        ids = tuple(device_ids)
        if not ids:
            raise ValueError("a rollout needs at least one device")
        if len(set(ids)) != len(ids):
            raise ValueError("device ids must not repeat in a rollout")
        for device_id in ids:
            self._platform.get_device(device_id)
        if batch_size is not None:
            if batch_size < 1:
                raise ValueError("batch_size must be at least 1")
            per_batch = batch_size
        else:
            if batch_percent is None or not 0 < batch_percent <= 100:
                raise ValueError("batch_percent must be in (0, 100]")
            per_batch = max(1, math.ceil(len(ids) * batch_percent / 100.0))
        batches = tuple(
            ids[start : start + per_batch]
            for start in range(0, len(ids), per_batch)
        )
        self._counter += 1
        rollout = Rollout(
            rollout_id=f"rollout-{self._counter}",
            target_version=target_version,
            previous_version=config.previous_version,
            device_ids=ids,
            batches=batches,
            failure_threshold=failure_threshold,
        )
        self._rollouts[rollout.rollout_id] = rollout
        return rollout

    def get_rollout(self, rollout_id: str) -> Rollout:
        try:
            return self._rollouts[rollout_id]
        except KeyError:
            raise KeyError(f"unknown rollout: {rollout_id}") from None

    def start(self, rollout_id: str) -> Rollout:
        """Move a draft rollout to ``rolling`` without running a batch."""
        rollout = self.get_rollout(rollout_id)
        if rollout.state == "draft":
            rollout.state = "rolling"
        elif rollout.state != "rolling":
            raise ValueError(f"cannot start a rollout in state {rollout.state}")
        return rollout

    def pause(self, rollout_id: str) -> Rollout:
        """Pause a rolling rollout manually; no new batch is assigned."""
        rollout = self.get_rollout(rollout_id)
        if rollout.state != "rolling":
            raise ValueError(f"cannot pause a rollout in state {rollout.state}")
        rollout.state = "paused"
        return rollout

    def resume(self, rollout_id: str) -> Rollout:
        """Resume a paused rollout.

        Goes back to ``rolling`` when batches remain. When the pause
        happened on the last batch there is nothing left to assign,
        so the rollout moves straight to ``completed`` instead.
        """
        rollout = self.get_rollout(rollout_id)
        if rollout.state != "paused":
            raise ValueError(f"cannot resume a rollout in state {rollout.state}")
        if rollout.next_batch_index >= len(rollout.batches):
            rollout.state = "completed"
        else:
            rollout.state = "rolling"
        return rollout

    def run_next_batch(self, rollout_id: str) -> BatchProgress | None:
        """Attempt the next batch, or return None when none remain.

        Starting implicitly if needed keeps the common path short:
        calling this on a draft rollout moves it to ``rolling``
        first. Only this batch's devices get the target as their
        desired version, and each one is synced exactly once. A
        paused rollout refuses to run a batch until it is resumed
        or rolled back.
        """
        rollout = self.get_rollout(rollout_id)
        if rollout.state in ("completed", "rolled_back"):
            return None
        if rollout.state == "draft":
            self.start(rollout_id)
        if rollout.state != "rolling":
            raise ValueError(f"cannot run a batch in state {rollout.state}")
        index = rollout.next_batch_index
        if index >= len(rollout.batches):
            rollout.state = "completed"
            return None
        batch = rollout.batches[index]
        results: dict[str, str] = {}
        applied = failed = skipped = 0
        for device_id in batch:
            self._platform.set_desired_version(device_id, rollout.target_version)
            ack: Ack | None = self._sync_loop.sync_device(device_id)
            if ack is None:
                results[device_id] = "skipped"
                skipped += 1
            elif ack.result == "applied":
                results[device_id] = "applied"
                applied += 1
            else:
                results[device_id] = "failed"
                failed += 1
        progress = BatchProgress(
            batch_index=index,
            device_ids=batch,
            attempted=len(batch),
            applied=applied,
            failed=failed,
            skipped=skipped,
            results=results,
        )
        rollout.batch_results.append(progress)
        if progress.failure_rate >= rollout.failure_threshold:
            rollout.state = "paused"
        elif rollout.next_batch_index >= len(rollout.batches):
            rollout.state = "completed"
        return progress

    def rollback(self, rollout_id: str) -> RollbackProgress:
        """Roll every assigned device back to the previous version.

        Only a ``rolling`` or ``paused`` rollout can be rolled back,
        and only when its target version has a previous version to
        return to. Each assigned device gets the previous version as
        its desired version and one sync through the normal loop;
        the per device outcome is counted the same way as a batch:
        applied, failed, or skipped (offline, or already reporting
        the previous version so no apply was needed). The rollout
        ends in ``rolled_back`` even when an individual device fails
        or is skipped, because that device's status stays visible
        on the platform for a later retry.
        """
        rollout = self.get_rollout(rollout_id)
        if rollout.state not in ("rolling", "paused"):
            raise ValueError(
                f"cannot roll back a rollout in state {rollout.state}"
            )
        if rollout.previous_version is None:
            raise ValueError("target version has no previous version to roll back to")
        previous = rollout.previous_version
        results: dict[str, str] = {}
        applied = failed = skipped = 0
        for device_id in rollout.assigned_device_ids:
            self._platform.set_desired_version(device_id, previous)
            ack: Ack | None = self._sync_loop.sync_device(device_id)
            if ack is None:
                results[device_id] = "skipped"
                skipped += 1
            elif ack.result == "applied":
                results[device_id] = "applied"
                applied += 1
            else:
                results[device_id] = "failed"
                failed += 1
        result = RollbackProgress(
            previous_version=previous,
            attempted=len(results),
            applied=applied,
            failed=failed,
            skipped=skipped,
            results=results,
        )
        rollout.rollback_result = result
        rollout.state = "rolled_back"
        return result

    def run_all(self, rollout_id: str) -> RolloutProgress:
        """Attempt batches until none remain or the rollout pauses."""
        rollout = self.get_rollout(rollout_id)
        while rollout.state not in ("paused", "completed", "rolled_back"):
            if self.run_next_batch(rollout_id) is None:
                break
        return self.progress(rollout_id)

    def progress(self, rollout_id: str) -> RolloutProgress:
        """Sum the attempted batches into one progress view."""
        rollout = self.get_rollout(rollout_id)
        attempted = sum(b.attempted for b in rollout.batch_results)
        return RolloutProgress(
            state=rollout.state,
            target_version=rollout.target_version,
            total_devices=len(rollout.device_ids),
            total_batches=len(rollout.batches),
            completed_batches=len(rollout.batch_results),
            attempted=attempted,
            applied=sum(b.applied for b in rollout.batch_results),
            failed=sum(b.failed for b in rollout.batch_results),
            skipped=sum(b.skipped for b in rollout.batch_results),
            remaining_devices=len(rollout.device_ids) - attempted,
        )
