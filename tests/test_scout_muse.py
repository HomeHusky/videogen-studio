import unittest
from app.scout_muse import arrange, prompts


class MuseTimingTest(unittest.TestCase):
    def test_group_boundaries_and_order(self):
        track = [dict(duration=n, visual=f"Shot {i}") for i,n in enumerate([3, 4, 5])]
        self.assertEqual(arrange(track, [2, 1]), 20)
        self.assertLess(track[1]["start"] + 4, 10)
        self.assertGreaterEqual(track[2]["start"], 10)
        first, second = prompts(track, [2, 1]).split("\n\n")
        self.assertLess(first.index("Shot 0"), first.index("Shot 1"))
        self.assertIn("Shot 2", second)

    def test_bad_groups_and_overflow(self):
        for sizes in ([], [1], [0,2], [2], [True,1]):
            with self.assertRaises(ValueError):
                arrange([dict(duration=6),dict(duration=5)], sizes)
