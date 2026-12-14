"""Offline checks for the three-seat fit, using only invented reports."""
import itertools
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from seat_timing import best_delays, load_seats


class ThreeSeats(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.files = []
        # Every row is one seat. Entries are arrivals relative to speaker A in ms.
        for i, arrivals in enumerate(((0, 12, -6), (0, 20, -2), (0, 16, -4)), 1):
            report = {
                "run": f"synthetic-{i}",
                "microphone": "simulated",
                "reference": "A",
                "speakers": {
                    name: {"arrivalRelativeMs": t, "repeats": 5, "repeatUncertaintyMs": 0.2}
                    for name, t in zip("ABC", arrivals)
                },
            }
            path = Path(temp.name, f"seat-{i}.json")
            path.write_text(json.dumps(report))
            self.files.append(path)

    def test_optimal_delays(self):
        times, addresses, ref, run = load_seats(self.files)
        self.assertEqual(addresses, ["A", "B", "C"])
        self.assertEqual(run, "synthetic-3")
        delta = best_delays(times, addresses.index(ref))
        # A single offset can shift the differences for a speaker pair, but
        # cannot shrink their range. At least one seat must miss by half that
        # range or more. A solution attaining the bound certifies optimality.
        lower_bound = max(np.ptp(times[:, i] - times[:, j]) / 2
                          for i, j in itertools.combinations(range(3), 2))
        before = np.ptp(times, axis=1)
        after = np.ptp(times + delta, axis=1)
        np.testing.assert_allclose(delta, [0, -16, 4])
        np.testing.assert_allclose(before, [18, 22, 20])
        np.testing.assert_allclose(after, [4, 4, 0])
        self.assertEqual(lower_bound, 4)
        self.assertEqual(max(after), lower_bound)

    def reject(self, edit):
        report = json.loads(self.files[-1].read_text())
        edit(report)
        self.files[-1].write_text(json.dumps(report))
        with self.assertRaises(ValueError):
            load_seats(self.files)

    def test_unstable_readings(self):
        self.reject(lambda report: report["speakers"]["C"].update(repeatUncertaintyMs=3.1))

    def test_repeated_run(self):
        self.reject(lambda report: report.update(run="synthetic-1"))

    def test_changed_reference(self):
        self.reject(lambda report: report.update(reference="B"))

    def test_changed_microphone(self):
        self.reject(lambda report: report.update(microphone="other"))

    def test_already_applied(self):
        self.reject(lambda report: report.update(applied=True))


if __name__ == "__main__":
    unittest.main()
