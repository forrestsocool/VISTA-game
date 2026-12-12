"""Outcome checks independent of model reasoning."""
import unittest

from vista.benchmarks.cloudphone.progress import ProgressMonitor


class ProgressTests(unittest.TestCase):
    def test_dungeon_needs_real_progress_even_with_menu_interleaved(self):
        watch = ProgressMonitor("redfinger-m3")
        sample = dict(money=7188857, xp_bar=124, auto=True)
        watch.observe(135, 0, sample)
        watch.observe(143, 38, {})
        self.assertIn("STALL", watch.observe(150, 63, sample))
        self.assertNotIn("STALL", watch.observe(151, 65, dict(sample, xp_bar=135)))
        self.assertIn("LOW HP", watch.observe(218, 68, dict(sample, low_hp=True)))

    def test_activity_gain_resumes_eligibility_once(self):
        watch = ProgressMonitor("redfinger-m2")
        watch.observe(9, 0, {"activity": 35})
        self.assertIn("200", watch.observe(60, 800, {"activity": 41}))
        self.assertNotIn("200", watch.observe(61, 810, {"activity": 41}))
