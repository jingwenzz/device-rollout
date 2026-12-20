"""Full fleet demo: twenty devices, a pause, a fix and a finish.

Run from the repo root:

    PYTHONPATH=src python3 examples/demo_full.py

Twenty devices start on v1 and move to v2 in batches of four with
the default failure threshold of 0.5. The first batch applies
cleanly. In the second batch two devices are set to fail v2, so the
batch failure rate reaches the threshold and the rollout pauses
before any later batch is assigned. The operator clears the
injected failures, retries the two failed devices through the
normal sync loop (their desired version is still v2), resumes the
rollout, and the remaining batches run to completion. The batch
log keeps the two original failures on record; the final device
table is the source of truth for where every device ended up.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from device_rollout import Platform, RolloutEngine, SimulatedDevice, SyncLoop

FAIL_IDS = ("device-06", "device-07")


def show(platform: Platform) -> None:
    for device in platform.list_devices():
        print(
            f"{device.device_id}: desired=v{device.desired_version} "
            f"reported=v{device.reported_version} "
            f"status={platform.device_status(device.device_id)}"
        )


def main() -> None:
    platform = Platform(":memory:", clock=lambda: 1000.0)
    platform.publish_config({"mode": "v1"})
    platform.publish_config({"mode": "v2"})

    ids = [f"device-{n:02d}" for n in range(1, 21)]
    devices = {}
    for device_id in ids:
        platform.register_device(device_id, initial_version=1)
        devices[device_id] = SimulatedDevice(
            device_id,
            1,
            {"mode": "v1"},
            fail_versions={2} if device_id in FAIL_IDS else set(),
        )

    loop = SyncLoop(platform, devices)
    engine = RolloutEngine(platform, loop)
    rollout = engine.create_rollout(2, ids, batch_size=4)
    print(f"Rollout {rollout.rollout_id}: target=v{rollout.target_version} "
          f"devices={len(ids)} batches={[list(b) for b in rollout.batches]} "
          f"state={rollout.state}")

    while rollout.state not in ("paused", "completed"):
        batch = engine.run_next_batch(rollout.rollout_id)
        if batch is None:
            break
        print(f"batch {batch.batch_index}: attempted={batch.attempted} "
              f"applied={batch.applied} failed={batch.failed} "
              f"skipped={batch.skipped} failure_rate={batch.failure_rate:.2f} "
              f"results={batch.results}")
        progress = engine.progress(rollout.rollout_id)
        print(f"  progress: state={progress.state} "
              f"batches {progress.completed_batches}/{progress.total_batches} "
              f"applied={progress.applied} failed={progress.failed} "
              f"skipped={progress.skipped} remaining={progress.remaining_devices}")

    print("\nDevices that failed in the paused batch:")
    show_failed = [d for d in FAIL_IDS]
    for device_id in show_failed:
        record = platform.get_device(device_id)
        print(f"{device_id}: desired=v{record.desired_version} "
              f"reported=v{record.reported_version} "
              f"status={platform.device_status(device_id)}")

    print("\nClearing the injected failures and retrying those devices:")
    for device_id in FAIL_IDS:
        devices[device_id].clear_failures()
        ack = loop.sync_device(device_id)
        print(f"{device_id}: retry ack result={ack.result} version=v{ack.version} "
              f"status={platform.device_status(device_id)}")

    engine.resume(rollout.rollout_id)
    print(f"\nResumed: state={rollout.state}")
    final = engine.run_all(rollout.rollout_id)
    for batch in rollout.batch_results[2:]:
        print(f"batch {batch.batch_index}: attempted={batch.attempted} "
              f"applied={batch.applied} failed={batch.failed} "
              f"skipped={batch.skipped} results={batch.results}")
    print(f"final progress: state={final.state} "
          f"batches {final.completed_batches}/{final.total_batches} "
          f"attempted={final.attempted} applied={final.applied} "
          f"failed={final.failed} skipped={final.skipped} "
          f"remaining={final.remaining_devices}")
    print("Note: applied and failed above sum the batch log, which keeps "
          "the two original failures; the retried devices were synced "
          "outside a batch, so the device table below is authoritative.")

    print("\nFinal device state:")
    show(platform)
    in_sync = sum(
        1 for d in ids if platform.device_status(d) == "in_sync"
    )
    print(f"\nSummary: {in_sync}/{len(ids)} devices in_sync on v2, "
          f"total acks in the log: {len(platform.list_acks())}")
    platform.close()


if __name__ == "__main__":
    main()
