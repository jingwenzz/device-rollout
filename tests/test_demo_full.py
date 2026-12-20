import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestFullDemo(unittest.TestCase):
    def test_full_demo_runs_the_pause_fix_and_finish_story(self):
        result = subprocess.run(
            [sys.executable, "examples/demo_full.py"],
            cwd=ROOT,
            env={"PYTHONPATH": "src", "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        # The second batch fails two of four, reaches the threshold
        # and pauses with twelve devices still remaining.
        self.assertIn("state=paused", out)
        self.assertIn("failure_rate=0.50", out)
        self.assertIn("remaining=12", out)
        # Both failed devices are retried successfully after the fix.
        self.assertIn("device-06: retry ack result=applied", out)
        self.assertIn("device-07: retry ack result=applied", out)
        # The rollout then completes and every device ends in sync.
        self.assertIn("final progress: state=completed", out)
        self.assertIn("Summary: 20/20 devices in_sync on v2", out)
        self.assertIn("total acks in the log: 22", out)


if __name__ == "__main__":
    unittest.main()
