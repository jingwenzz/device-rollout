"""A pause and rollback demo: a failing batch stops the rollout.

Run from the repo root:

    PYTHONPATH=src python3 examples/demo_pause_rollback.py

Five devices move to v2 in batches of two with a failure threshold
of 0.5. In the first batch one device applies and one fails, so the
failure rate reaches the threshold and the rollout pauses before
the second batch is assigned. The operator then rolls back: the
device that applied v2 is set back to v1 through the same desired
and ack path, and the device that failed never left v1.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from device_rollout import Platform, RolloutEngine, SimulatedDevice, SyncLoop


def main() -> None:
    platform = Platform(":memory:", clock=lambda: 1000.0)
    platform.publish_config({"mode": "v1"})
    platform.publish_config({"mode": "v2"})

    ids = [f"device-{n}" for n in range(1, 6)]
    devices = {}
    for device_id in ids:
        platform.register_device(device_id, initial_version=1)
        devices[device_id] = SimulatedDevice(
            device_id,
            1,
            {"mode": "v1"},
            fail_versions={2} if device_id == "device-2" else set(),
        )

    engine = RolloutEngine(platform, SyncLoop(platform, devices))
    rollout = engine.create_rollout(
        2, ids, batch_size=2, failure_threshold=0.5
    )
    print(f"Rollout {rollout.rollout_id}: target=v{rollout.target_version} "
          f"threshold={rollout.failure_threshold} "
          f"batches={[list(b) for b in rollout.batches]} state={rollout.state}")

    batch = engine.run_next_batch(rollout.rollout_id)
    print(f"batch {batch.batch_index}: attempted={batch.attempted} "
          f"applied={batch.applied} failed={batch.failed} "
          f"skipped={batch.skipped} failure_rate={batch.failure_rate:.2f} "
          f"results={batch.results}")
    progress = engine.progress(rollout.rollout_id)
    print(f"  progress: state={progress.state} "
          f"batches {progress.completed_batches}/{progress.total_batches} "
          f"remaining={progress.remaining_devices}")

    result = engine.rollback(rollout.rollout_id)
    print(f"rollback to v{result.previous_version}: attempted={result.attempted} "
          f"applied={result.applied} failed={result.failed} "
          f"skipped={result.skipped} results={result.results}")
    print(f"  rollout state={rollout.state}")

    for device in platform.list_devices():
        print(f"{device.device_id}: desired=v{device.desired_version} "
              f"reported=v{device.reported_version} "
              f"status={platform.device_status(device.device_id)}")
    platform.close()


if __name__ == "__main__":
    main()
