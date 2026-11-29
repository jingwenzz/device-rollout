"""The staged rollout engine: batches and per batch progress.

A rollout moves a chosen set of devices to one target version in
batches instead of all at once. This module owns only the grouping
and the bookkeeping:

1. ``create_rollout`` freezes the target version, the ordered device
   list and the batch plan, either a fixed count per batch or a
   percentage of the fleet. The rollout starts in ``draft`` and no
   device desired version is changed yet.
2. ``start`` moves the rollout to ``rolling``.
3. ``run_next_batch`` handles exactly one batch: it sets the target
   as the desired version for that batch's devices only, then runs
   the existing sync loop once per device and records what came
   back. Devices in later batches keep their previous desired
   version until their own batch runs.
4. When the last batch has been attempted the rollout moves to
   ``completed``. Completed here means every batch was attempted,
   not that every device succeeded: the per batch and overall
   progress counts show applied, failed and skipped separately.

There is deliberately no failure threshold pause and no rollback in
this module. A failed device is counted in the progress and stays
``failed`` on the platform; pausing on a failure rate and rolling
back to the previous version are the next step.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .messages import Ack
from .platform import Platform
from .sync import SyncLoop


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


@dataclass
class Rollout:
    """One rollout and its batch plan."""

    rollout_id: str
    target_version: int
    previous_version: int | None
    device_ids: tuple[str, ...]
    batches: tuple[tuple[str, ...], ...]
    state: str = "draft"
    batch_results: list[BatchProgress] = field(default_factory=list)

    @property
    def next_batch_index(self) -> int:
        return len(self.batch_results)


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
    ) -> Rollout:
        """Plan a rollout in ``draft``; no desired version moves yet.

        Exactly one sizing mode is required: ``batch_size`` as a
        device count, or ``batch_percent`` as a percentage of the
        device list (rounded up, so a partial batch still holds at
        least one device). Device order is preserved in the batches.
        """
        if (batch_size is None) == (batch_percent is None):
            raise ValueError("give exactly one of batch_size or batch_percent")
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

    def run_next_batch(self, rollout_id: str) -> BatchProgress | None:
        """Attempt the next batch, or return None when none remain.

        Starting implicitly if needed keeps the common path short:
        calling this on a draft rollout moves it to ``rolling``
        first. Only this batch's devices get the target as their
        desired version, and each one is synced exactly once.
        """
        rollout = self.get_rollout(rollout_id)
        if rollout.state == "completed":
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
        if rollout.next_batch_index >= len(rollout.batches):
            rollout.state = "completed"
        return progress

    def run_all(self, rollout_id: str) -> RolloutProgress:
        """Attempt every remaining batch and return overall progress."""
        while self.run_next_batch(rollout_id) is not None:
            pass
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
