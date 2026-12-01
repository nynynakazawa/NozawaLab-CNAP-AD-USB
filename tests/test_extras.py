"""Per-beat values added in 2026-12 (IBI, waveform extremes and slope, SV)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import realtime_capture as rc  # noqa: E402


class WaveformBeatExtrasTest(unittest.TestCase):
    def test_values(self):
        extras = rc.waveform_beat_extras([80.0, 90.0, 120.0, 100.0], 0.8, 6.0, 100.0)
        self.assertAlmostEqual(extras["IBI [ms]"], 800.0)
        self.assertEqual((extras["Wave Max [mmHg]"], extras["Wave Min [mmHg]"]), (120.0, 80.0))
        self.assertAlmostEqual(extras["Wave Mean [mmHg]"], 97.5)
        self.assertAlmostEqual(extras["Wave dP/dt max [mmHg/s]"], 3000.0)
        self.assertAlmostEqual(extras["SV [mL]"], 6.0 * 1000 / 75.0)

    def test_missing_co_leaves_sv_empty(self):
        self.assertIsNone(rc.waveform_beat_extras([80.0, 120.0], 1.0, None, 100.0)["SV [mL]"])
        self.assertIsNone(rc.waveform_beat_extras([80.0, 120.0], 1.0, 0.0, 100.0)["SV [mL]"])

    def test_new_columns_are_appended(self):
        tail = rc.BEAT_FIELDNAMES[-6:]
        self.assertEqual(tail[0], "IBI [ms]")
        self.assertEqual(rc.BEAT_FIELDNAMES.index("Beat Pressure Conversion"), len(rc.BEAT_FIELDNAMES) - 7)


if __name__ == "__main__":
    unittest.main()
