"""live/receiver.py hands each live order on once and in turn, whatever ends or fails: its scenes, in a process of their own.

    python3 -m unittest discover -s tests -p 'test_release_live_receiver.py' -v
"""
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class LiveReceiver(unittest.TestCase):
    def test_each_order_goes_out_once_and_in_turn(self):
        scenes = [sys.executable, str(REPO / "tests" / "live_receiver_scenes.py"), str(REPO / "live" / "receiver.py")]
        run = subprocess.run(scenes, capture_output=True, text=True, timeout=300)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.count(": right"), 25, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
