import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from device_rollout import Platform, RolloutEngine, SimulatedDevice, SyncLoop


def make_setup(online=False, fail_versions=None):
    platform = Platform(":memory:", clock=lambda: 1000.0, heartbeat_timeout=30.0)
    platform.publish_config({"mode": "v1"})
    platform.publish_config({"mode": "v2"})
    platform.register_device("device-1", initial_version=1)
    device = SimulatedDevice(
        "device-1",
        1,
        {"mode": "v1"},
        fail_versions=fail_versions or set(),
        online=online,
    )
    loop = SyncLoop(platform, {"device-1": device})
    return platform, device, loop


class TestReconnect(unittest.TestCase):
    def test_offline_device_is_skipped_then_catches_up_on_reconnect(self):
        platform, device, loop = make_setup()
        platform.set_desired_version("device-1", 2)
        self.assertIsNone(loop.sync_device("device-1"))
        self.assertEqual(platform.get_device("device-1").reported_version, 1)
        ack = loop.reconnect("device-1")
        self.assertTrue(device.online)
        self.assertEqual(ack.result, "applied")
        self.assertEqual(ack.version, 2)
        self.assertEqual(platform.get_device("device-1").reported_version, 2)
        self.assertEqual(platform.device_status("device-1"), "in_sync")

    def test_reconnect_jumps_straight_to_latest_desired(self):
        platform, device, loop = make_setup()
        platform.publish_config({"mode": "v3"})
        platform.set_desired_version("device-1", 2)
        self.assertIsNone(loop.sync_device("device-1"))
        platform.set_desired_version("device-1", 3)
        ack = loop.reconnect("device-1")
        self.assertEqual(ack.version, 3)
        self.assertEqual(device.reported_version, 3)
        # Only one apply happened: the intermediate v2 was never applied.
        self.assertEqual(len(device.ack_history), 1)
        self.assertEqual(len(platform.list_acks()), 1)
        self.assertEqual(platform.device_status("device-1"), "in_sync")

    def test_reconnect_when_already_in_sync_does_nothing(self):
        platform, device, loop = make_setup()
        ack = loop.reconnect("device-1")
        self.assertIsNone(ack)
        self.assertEqual(device.ack_history, [])
        self.assertEqual(platform.list_acks(), [])
        self.assertEqual(platform.device_status("device-1"), "in_sync")

    def test_reconnect_failed_apply_stays_behind_then_retry_succeeds(self):
        platform, device, loop = make_setup(fail_versions={2})
        platform.set_desired_version("device-1", 2)
        ack = loop.reconnect("device-1")
        self.assertEqual(ack.result, "failed")
        self.assertEqual(platform.get_device("device-1").reported_version, 1)
        self.assertEqual(platform.device_status("device-1"), "failed")
        device.clear_version_failure(2)
        device.go_offline()
        ack = loop.reconnect("device-1")
        self.assertEqual(ack.result, "applied")
        self.assertEqual(platform.device_status("device-1"), "in_sync")

    def test_reconnect_unknown_device_is_rejected(self):
        platform, device, loop = make_setup()
        with self.assertRaises(KeyError):
            loop.reconnect("ghost")

    def test_reconnect_all_catches_up_every_offline_device(self):
        platform = Platform(":memory:", clock=lambda: 1000.0)
        platform.publish_config({"mode": "v1"})
        platform.publish_config({"mode": "v2"})
        devices = {}
        for device_id in ("device-b", "device-a"):
            platform.register_device(device_id, initial_version=1)
            platform.set_desired_version(device_id, 2)
            devices[device_id] = SimulatedDevice(
                device_id, 1, {"mode": "v1"}, online=False
            )
        loop = SyncLoop(platform, devices)
        self.assertTrue(all(a is None for a in loop.sync_all().values()))
        results = loop.reconnect_all()
        self.assertEqual(list(results), ["device-a", "device-b"])
        self.assertTrue(all(a.result == "applied" for a in results.values()))
        self.assertTrue(
            all(platform.device_status(d) == "in_sync" for d in devices)
        )


class TestReconnectWithRollout(unittest.TestCase):
    def make_fleet(self):
        platform = Platform(":memory:", clock=lambda: 1000.0)
        platform.publish_config({"mode": "v1"})
        platform.publish_config({"mode": "v2"})
        devices = {}
        for device_id in ("device-1", "device-2", "device-3"):
            platform.register_device(device_id, initial_version=1)
            devices[device_id] = SimulatedDevice(
                device_id,
                1,
                {"mode": "v1"},
                online=device_id != "device-3",
            )
        loop = SyncLoop(platform, devices)
        engine = RolloutEngine(platform, loop)
        return platform, devices, loop, engine

    def test_rollout_completes_while_offline_then_reconnect_catches_up(self):
        platform, devices, loop, engine = self.make_fleet()
        rollout = engine.create_rollout(
            2, ["device-1", "device-2", "device-3"],
            batch_size=3, failure_threshold=1.0,
        )
        progress = engine.run_all(rollout.rollout_id)
        self.assertEqual(progress.state, "completed")
        self.assertEqual(progress.applied, 2)
        self.assertEqual(progress.skipped, 1)
        # The offline device keeps its desired version and stays behind.
        record = platform.get_device("device-3")
        self.assertEqual(record.desired_version, 2)
        self.assertEqual(record.reported_version, 1)
        ack = loop.reconnect("device-3")
        self.assertEqual(ack.result, "applied")
        self.assertEqual(platform.device_status("device-3"), "in_sync")
        # Rollout bookkeeping is history: it is not rewritten by catch up.
        self.assertEqual(engine.progress(rollout.rollout_id).skipped, 1)

    def test_rollback_while_offline_then_reconnect_stays_on_old_version(self):
        platform2 = Platform(":memory:", clock=lambda: 1000.0)
        platform2.publish_config({"mode": "v1"})
        platform2.publish_config({"mode": "v2"})
        devices2 = {}
        for device_id in ("device-1", "device-2"):
            platform2.register_device(device_id, initial_version=1)
            devices2[device_id] = SimulatedDevice(
                device_id, 1, {"mode": "v1"}, online=device_id == "device-1",
                fail_versions={2} if device_id == "device-1" else set(),
            )
        loop2 = SyncLoop(platform2, devices2)
        engine2 = RolloutEngine(platform2, loop2)
        rollout2 = engine2.create_rollout(
            2, ["device-1", "device-2"], batch_size=2,
            failure_threshold=0.5,
        )
        engine2.run_next_batch(rollout2.rollout_id)
        self.assertEqual(engine2.get_rollout(rollout2.rollout_id).state, "paused")
        result = engine2.rollback(rollout2.rollout_id)
        # Both devices are skipped: device-1 never left v1 after its
        # failed apply, and device-2 was offline for the whole rollout.
        self.assertEqual(result.attempted, 2)
        self.assertEqual(result.skipped, 2)
        record = platform2.get_device("device-2")
        self.assertEqual(record.desired_version, 1)
        self.assertEqual(record.reported_version, 1)
        ack = loop2.reconnect("device-2")
        self.assertIsNone(ack)
        self.assertEqual(devices2["device-2"].reported_version, 1)
        self.assertEqual(devices2["device-2"].ack_history, [])
        self.assertEqual(platform2.device_status("device-2"), "in_sync")


if __name__ == "__main__":
    unittest.main()
