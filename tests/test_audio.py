"""In-memory checks for timing and PCM routing. No ports or devices are opened."""
import struct
import unittest

from room import SampleClock, render_role


class ClockTests(unittest.TestCase):
    def test_jitter_slews_within_300_ppm(self):
        clock = SampleClock()
        start = clock.schedule(1.0, 48000, 480, 0.6)
        self.assertAlmostEqual(start, 1.59)
        self.assertTrue(clock.restarted)
        # A packet arrives 12 ms late, but its presentation time stays nearly contiguous.
        following = clock.schedule(1.022, 48000, 480, 0.6)
        self.assertFalse(clock.restarted)
        self.assertAlmostEqual(following - start, 0.010003, places=8)

    def test_gap_and_rate_change_reset_timeline(self):
        clock = SampleClock()
        clock.schedule(1.0, 48000, 480, 0.6)
        self.assertAlmostEqual(clock.schedule(3.0, 48000, 480, 0.6), 3.59)
        self.assertTrue(clock.restarted)
        self.assertAlmostEqual(clock.schedule(3.01, 44100, 441, 0.6), 3.60)
        self.assertTrue(clock.restarted)


class MixTests(unittest.TestCase):
    pcm = struct.pack("<4h", 1200, -600, -1000, 400)

    def test_stereo_and_mute(self):
        self.assertEqual(render_role(self.pcm, "stereo"), self.pcm)
        self.assertEqual(render_role(self.pcm, "off"), bytes(8))

    def test_channel_roles(self):
        for role, expected in {
            "center": (300, 300, -300, -300),
            "left": (1200, 1200, -1000, -1000),
            "right": (-600, -600, 400, 400),
        }.items():
            with self.subTest(role=role):
                self.assertEqual(struct.unpack("<4h", render_role(self.pcm, role)), expected)
