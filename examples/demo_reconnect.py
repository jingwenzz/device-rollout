"""Offline and reconnect catch up demo.

Run from the repo root:

    PYTHONPATH=src python3 examples/demo_reconnect.py

Three devices start on v1. A rollout moves them to v2 while device-3
is offline: the rollout completes for the online devices and device-3
is counted as skipped, not failed. While device-3 is still offline,
v3 is published and becomes its desired version. On reconnect it
sends a heartbeat, learns the current desired version, and jumps
straight to v3 in one apply, never applying the missed v2.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from device_rollout import Platform, RolloutEngine, SimulatedDevice, SyncLoop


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

    ids = ["device-1", "device-2", "device-3"]
    devices = {}
    for device_id in ids:
        platform.register_device(device_id, initial_version=1)
        devices[device_id] = SimulatedDevice(
            device_id, 1, {"mode": "v1"}, online=device_id != "device-3"
        )

    loop = SyncLoop(platform, devices)
    engine = RolloutEngine(platform, loop)
    rollout = engine.create_rollout(2, ids, batch_size=3, failure_threshold=1.0)
    progress = engine.run_all(rollout.rollout_id)
    print(f"Rollout to v2 while device-3 is offline: state={progress.state} "
          f"applied={progress.applied} failed={progress.failed} "
          f"skipped={progress.skipped}")
    show(platform)

    print("\nPublishing v3 and setting it as desired for device-3 only:")
    platform.publish_config({"mode": "v3"})
    platform.set_desired_version("device-3", 3)
    print(f"sync while still offline: {loop.sync_device('device-3')}")

    print("\nReconnecting device-3:")
    ack = loop.reconnect("device-3")
    print(f"device-3: ack result={ack.result} version=v{ack.version} "
          f"(acks from this device: {len(devices['device-3'].ack_history)})")
    show(platform)
    print(f"\nTotal acks in the log: {len(platform.list_acks())}")
    platform.close()


if __name__ == "__main__":
    main()
