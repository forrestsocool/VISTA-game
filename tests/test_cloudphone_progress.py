"""Outcome checks independent of model reasoning."""
import unittest

from vista.benchmarks.cloudphone.progress import ProgressMonitor


class ProgressTests(unittest.TestCase):
    def test_dungeon_needs_real_progress_even_with_menu_interleaved(self):
        watch = ProgressMonitor((("xp_bar", 2), ("money", 0)))
        sample = dict(money=7188857, xp_bar=124, auto=True)
        watch.observe(135, 0, sample)
        watch.observe(143, 38, {})
        self.assertIn("STALL", watch.observe(150, 63, sample))
        self.assertNotIn("STALL", watch.observe(151, 65, dict(sample, xp_bar=135)))
        self.assertIn("LOW HP", watch.observe(218, 68, dict(sample, low_hp=True)))

    def test_other_metrics_and_expiry_on_missing_samples(self):
        watch = ProgressMonitor((("ore", 0),))
        sample = {"ore": 25, "auto": 1}
        watch.observe(1, 0, sample)
        self.assertIn("ore", watch.observe(2, 65, sample))
        self.assertTrue(watch.stalled)
        watch.observe(3, 250, {})
        self.assertFalse(watch.stalled)
        self.assertFalse(watch.observe(4, 260, sample))

    def test_activity_never_injects_a_game_specific_objective(self):
        watch = ProgressMonitor()
        self.assertFalse(watch.observe(1, 0, {"activity": 55}))
        self.assertFalse(watch.observe(2, 600, {"activity": 75}))
