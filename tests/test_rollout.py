import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from device_rollout import Platform, RolloutEngine, SimulatedDevice, SyncLoop


def make_engine(count=5, fail_ids=(), offline_ids=()):
    platform = Platform(":memory:", clock=lambda: 1000.0, heartbeat_timeout=30.0)
    platform.publish_config({"mode": "v1"})
    platform.publish_config({"mode": "v2"})
    devices = {}
    ids = []
    for n in range(1, count + 1):
        device_id = f"device-{n}"
        ids.append(device_id)
        platform.register_device(device_id, initial_version=1)
        devices[device_id] = SimulatedDevice(
            device_id,
            1,
            {"mode": "v1"},
            fail_versions={2} if device_id in fail_ids else set(),
            online=device_id not in offline_ids,
        )
    engine = RolloutEngine(platform, SyncLoop(platform, devices))
    return platform, devices, engine, ids


class TestBatchPlanning(unittest.TestCase):
    def test_batches_split_by_count_and_stay_draft(self):
        _, _, engine, ids = make_engine()
        rollout = engine.create_rollout(2, ids, batch_size=2)
        self.assertEqual(rollout.state, "draft")
        self.assertEqual(
            rollout.batches,
            (("device-1", "device-2"), ("device-3", "device-4"), ("device-5",)),
        )
        self.assertEqual(rollout.previous_version, 1)

    def test_batches_split_by_percent_rounding_up(self):
        _, _, engine, ids = make_engine()
        rollout = engine.create_rollout(2, ids, batch_percent=50)
        self.assertEqual([len(b) for b in rollout.batches], [3, 2])

    def test_create_rejects_bad_sizing_and_unknowns(self):
        _, _, engine, ids = make_engine()
        with self.assertRaises(ValueError):
            engine.create_rollout(2, ids)
        with self.assertRaises(ValueError):
            engine.create_rollout(2, ids, batch_size=2, batch_percent=50)
        with self.assertRaises(ValueError):
            engine.create_rollout(2, ids, batch_size=0)
        with self.assertRaises(ValueError):
            engine.create_rollout(2, ids, batch_percent=0)
        with self.assertRaises(ValueError):
            engine.create_rollout(2, [], batch_size=1)
        with self.assertRaises(ValueError):
            engine.create_rollout(2, ["device-1", "device-1"], batch_size=1)
        with self.assertRaises(KeyError):
            engine.create_rollout(2, ["ghost"], batch_size=1)
        with self.assertRaises(KeyError):
            engine.create_rollout(99, ids, batch_size=1)

    def test_draft_does_not_move_desired(self):
        platform, _, engine, ids = make_engine()
        engine.create_rollout(2, ids, batch_size=2)
        self.assertTrue(
            all(platform.get_device(d).desired_version == 1 for d in ids)
        )


class TestBatchRunning(unittest.TestCase):
    def test_only_current_batch_gets_target_desired(self):
        platform, _, engine, ids = make_engine()
        rollout = engine.create_rollout(2, ids, batch_size=2)
        batch = engine.run_next_batch(rollout.rollout_id)
        self.assertEqual(batch.batch_index, 0)
        self.assertEqual((batch.attempted, batch.applied, batch.failed, batch.skipped), (2, 2, 0, 0))
        self.assertEqual(rollout.state, "rolling")
        self.assertEqual(platform.get_device("device-1").reported_version, 2)
        self.assertEqual(platform.get_device("device-3").desired_version, 1)
        self.assertEqual(platform.get_device("device-3").reported_version, 1)

    def test_progress_accumulates_and_completes(self):
        _, _, engine, ids = make_engine()
        rollout = engine.create_rollout(2, ids, batch_size=2)
        engine.run_next_batch(rollout.rollout_id)
        mid = engine.progress(rollout.rollout_id)
        self.assertEqual((mid.completed_batches, mid.attempted, mid.remaining_devices), (1, 2, 3))
        final = engine.run_all(rollout.rollout_id)
        self.assertEqual(final.state, "completed")
        self.assertEqual((final.total_batches, final.completed_batches), (3, 3))
        self.assertEqual((final.applied, final.failed, final.skipped), (5, 0, 0))
        self.assertIsNone(engine.run_next_batch(rollout.rollout_id))

    def test_failed_and_offline_are_counted_not_hidden(self):
        platform, _, engine, ids = make_engine(
            fail_ids={"device-2"}, offline_ids={"device-3"}
        )
        rollout = engine.create_rollout(2, ids, batch_size=5)
        batch = engine.run_next_batch(rollout.rollout_id)
        self.assertEqual((batch.applied, batch.failed, batch.skipped), (3, 1, 1))
        self.assertEqual(batch.results["device-2"], "failed")
        self.assertEqual(batch.results["device-3"], "skipped")
        self.assertEqual(platform.device_status("device-2"), "failed")
        # The failure rate is 1 of 4 answered, below the default
        # threshold, so the rollout completes with failures visible.
        self.assertEqual(rollout.state, "completed")
        progress = engine.progress(rollout.rollout_id)
        self.assertEqual((progress.failed, progress.skipped), (1, 1))


class TestPauseAndRollback(unittest.TestCase):
    def test_threshold_must_be_a_fraction(self):
        _, _, engine, ids = make_engine()
        with self.assertRaises(ValueError):
            engine.create_rollout(2, ids, batch_size=2, failure_threshold=0)
        with self.assertRaises(ValueError):
            engine.create_rollout(2, ids, batch_size=2, failure_threshold=1.5)

    def test_failure_rate_at_threshold_pauses_and_blocks_next_batch(self):
        platform, _, engine, ids = make_engine(fail_ids={"device-2"})
        rollout = engine.create_rollout(
            2, ids, batch_size=2, failure_threshold=0.5
        )
        batch = engine.run_next_batch(rollout.rollout_id)
        # One applied and one failed: rate 0.5 reaches the threshold.
        self.assertEqual(batch.failure_rate, 0.5)
        self.assertEqual(rollout.state, "paused")
        with self.assertRaises(ValueError):
            engine.run_next_batch(rollout.rollout_id)
        # The next batch was never assigned its target desired version.
        self.assertEqual(platform.get_device("device-3").desired_version, 1)
        progress = engine.progress(rollout.rollout_id)
        self.assertEqual((progress.state, progress.remaining_devices), ("paused", 3))

    def test_failure_rate_below_threshold_keeps_rolling(self):
        _, _, engine, ids = make_engine(count=4, fail_ids={"device-2"})
        rollout = engine.create_rollout(
            2, ids, batch_size=4, failure_threshold=0.5
        )
        batch = engine.run_next_batch(rollout.rollout_id)
        self.assertEqual(batch.failure_rate, 0.25)
        self.assertEqual(rollout.state, "completed")

    def test_offline_devices_do_not_count_toward_failure_rate(self):
        _, _, engine, ids = make_engine(
            count=3, fail_ids={"device-1"}, offline_ids={"device-2", "device-3"}
        )
        rollout = engine.create_rollout(
            2, ids, batch_size=3, failure_threshold=0.5
        )
        batch = engine.run_next_batch(rollout.rollout_id)
        # Only device-1 answered and it failed: rate 1.0, so paused
        # even though two of the three devices were merely skipped.
        self.assertEqual((batch.applied, batch.failed, batch.skipped), (0, 1, 2))
        self.assertEqual(batch.failure_rate, 1.0)
        self.assertEqual(rollout.state, "paused")

    def test_run_all_stops_at_pause(self):
        _, _, engine, ids = make_engine(fail_ids={"device-1", "device-2"})
        rollout = engine.create_rollout(
            2, ids, batch_size=2, failure_threshold=0.5
        )
        progress = engine.run_all(rollout.rollout_id)
        self.assertEqual(progress.state, "paused")
        self.assertEqual(progress.completed_batches, 1)

    def test_resume_after_fix_completes_rollout(self):
        platform, devices, engine, ids = make_engine(fail_ids={"device-2"})
        rollout = engine.create_rollout(
            2, ids, batch_size=2, failure_threshold=0.5
        )
        engine.run_next_batch(rollout.rollout_id)
        self.assertEqual(rollout.state, "paused")
        devices["device-2"].clear_failures()
        engine.resume(rollout.rollout_id)
        self.assertEqual(rollout.state, "rolling")
        final = engine.run_all(rollout.rollout_id)
        self.assertEqual(final.state, "completed")
        self.assertEqual(final.applied, 4)
        # The device that failed in the paused batch still holds the
        # target as desired; resuming does not retry it on its own.
        self.assertEqual(platform.device_status("device-2"), "failed")

    def test_resume_on_last_batch_pause_completes(self):
        _, _, engine, ids = make_engine(count=2, fail_ids={"device-1"})
        rollout = engine.create_rollout(
            2, ids, batch_size=2, failure_threshold=0.5
        )
        engine.run_next_batch(rollout.rollout_id)
        self.assertEqual(rollout.state, "paused")
        engine.resume(rollout.rollout_id)
        self.assertEqual(rollout.state, "completed")

    def test_manual_pause_and_resume(self):
        _, _, engine, ids = make_engine()
        rollout = engine.create_rollout(2, ids, batch_size=2)
        engine.start(rollout.rollout_id)
        engine.pause(rollout.rollout_id)
        self.assertEqual(rollout.state, "paused")
        with self.assertRaises(ValueError):
            engine.pause(rollout.rollout_id)
        engine.resume(rollout.rollout_id)
        self.assertEqual(rollout.state, "rolling")

    def test_rollback_returns_applied_devices_to_previous_version(self):
        platform, _, engine, ids = make_engine(fail_ids={"device-2"})
        rollout = engine.create_rollout(
            2, ids, batch_size=2, failure_threshold=0.5
        )
        engine.run_next_batch(rollout.rollout_id)
        self.assertEqual(rollout.state, "paused")
        result = engine.rollback(rollout.rollout_id)
        self.assertEqual(rollout.state, "rolled_back")
        self.assertEqual(result.previous_version, 1)
        # device-1 applied v2, so it applies v1 again and acks it.
        # device-2 failed v2 and never left v1, so it is skipped.
        self.assertEqual(
            result.results, {"device-1": "applied", "device-2": "skipped"}
        )
        self.assertEqual((result.attempted, result.applied, result.failed), (2, 1, 0))
        for device_id in ("device-1", "device-2"):
            record = platform.get_device(device_id)
            self.assertEqual(
                (record.desired_version, record.reported_version), (1, 1)
            )
            self.assertEqual(platform.device_status(device_id), "in_sync")
        # Devices in later batches were never assigned the target.
        self.assertEqual(platform.get_device("device-3").desired_version, 1)
        self.assertIs(rollout.rollback_result, result)
        self.assertIsNone(engine.run_next_batch(rollout.rollout_id))

    def test_rollback_from_rolling_state(self):
        platform, _, engine, ids = make_engine()
        rollout = engine.create_rollout(2, ids, batch_size=2)
        engine.run_next_batch(rollout.rollout_id)
        self.assertEqual(rollout.state, "rolling")
        result = engine.rollback(rollout.rollout_id)
        self.assertEqual(rollout.state, "rolled_back")
        self.assertEqual(result.applied, 2)
        self.assertTrue(
            all(
                platform.get_device(d).reported_version == 1
                for d in ("device-1", "device-2")
            )
        )

    def test_rollback_rejected_in_wrong_state(self):
        _, _, engine, ids = make_engine()
        rollout = engine.create_rollout(2, ids, batch_size=2)
        with self.assertRaises(ValueError):
            engine.rollback(rollout.rollout_id)
        engine.run_all(rollout.rollout_id)
        self.assertEqual(rollout.state, "completed")
        with self.assertRaises(ValueError):
            engine.rollback(rollout.rollout_id)


if __name__ == "__main__":
    unittest.main()
