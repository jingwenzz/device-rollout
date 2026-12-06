"""A staged rollout demo: five devices move to v2 in batches of two.

Run from the repo root:

    PYTHONPATH=src python3 examples/demo_rollout.py

Only the current batch gets the target as its desired version, so
after batch one the remaining devices are still on v1. One device is
set to fail v2 and one starts offline; both are counted in the batch
progress instead of being hidden. This demo sets the failure
threshold to 1.0 so the single failure does not pause it; pausing
at the threshold and rolling back have their own demo.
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
            fail_versions={2} if device_id == "device-4" else set(),
            online=device_id != "device-5",
        )

    engine = RolloutEngine(platform, SyncLoop(platform, devices))
    rollout = engine.create_rollout(2, ids, batch_size=2, failure_threshold=1.0)
    print(f"Rollout {rollout.rollout_id}: target=v{rollout.target_version} "
          f"batches={[list(b) for b in rollout.batches]} state={rollout.state}")

    while True:
        batch = engine.run_next_batch(rollout.rollout_id)
        if batch is None:
            break
        print(f"batch {batch.batch_index}: attempted={batch.attempted} "
              f"applied={batch.applied} failed={batch.failed} "
              f"skipped={batch.skipped} results={batch.results}")
        progress = engine.progress(rollout.rollout_id)
        print(f"  progress: state={progress.state} "
              f"batches {progress.completed_batches}/{progress.total_batches} "
              f"applied={progress.applied} failed={progress.failed} "
              f"skipped={progress.skipped} remaining={progress.remaining_devices}")

    for device in platform.list_devices():
        print(f"{device.device_id}: desired=v{device.desired_version} "
              f"reported=v{device.reported_version} "
              f"status={platform.device_status(device.device_id)}")
    platform.close()


if __name__ == "__main__":
    main()
