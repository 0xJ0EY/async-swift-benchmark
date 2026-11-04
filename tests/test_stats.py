import math
import unittest

from bench import stats


class DescribeTests(unittest.TestCase):
    def test_describe(self):
        d = stats.describe([4.0, 1.0, 3.0, 2.0])

        self.assertEqual(d["n"], 4)
        self.assertEqual(d["median"], 2.5)
        self.assertEqual(d["mean"], 2.5)
        self.assertAlmostEqual(d["stdev"], 1.2909944, places=6)
        self.assertAlmostEqual(d["cv"], 1.2909944 / 2.5, places=6)
        self.assertEqual((d["q1"], d["q3"], d["iqr"]), (1.75, 3.25, 1.5))
        self.assertEqual((d["min"], d["max"]), (1.0, 4.0))

    def test_describe_empty(self):
        self.assertEqual(stats.describe([]), {"n": 0})

    def test_percentile(self):
        self.assertEqual(stats.percentile([1, 2, 3, 4], 0.5), 2.5)
        self.assertEqual(stats.percentile([1, 2, 3, 4], 0), 1)
        self.assertEqual(stats.percentile([1, 2, 3, 4], 1), 4)


class MannWhitneyTests(unittest.TestCase):
    def test_ranks_with_ties(self):
        self.assertEqual(stats.ranks([1, 2, 2, 3, 2, 3, 4, 4]), [1, 3, 3, 5.5, 3, 5.5, 7.5, 7.5])

    def test_separated_samples(self):
        # U = 25, z = (|25 - 12.5| - 0.5) / sqrt(25 * 11 / 12) = 2.5067, p = 0.01219 (as scipy's asymptotic method)
        u, p = stats.mann_whitney([1, 2, 3, 4, 5], [6, 7, 8, 9, 10])

        self.assertEqual(u, 25)
        self.assertAlmostEqual(p, 0.012186, places=5)

    def test_ties(self):
        # Rank sum of b = 23.5, U = 13.5, variance = 16/12 * (9 - 36/56), z = 1.4979, p = 0.1342
        u, p = stats.mann_whitney([1, 2, 2, 3], [2, 3, 4, 4])

        self.assertEqual(u, 13.5)
        self.assertAlmostEqual(p, 0.13416, places=4)

    def test_symmetric(self):
        a, b = [1.2, 3.4, 2.2, 5.0, 4.1], [2.0, 6.1, 3.3, 7.2, 5.5, 4.4]

        self.assertAlmostEqual(stats.mann_whitney(a, b)[1], stats.mann_whitney(b, a)[1])

    def test_identical_samples(self):
        self.assertEqual(stats.mann_whitney([1, 2, 3], [1, 2, 3])[1], 1.0)
        self.assertEqual(stats.mann_whitney([2, 2, 2], [2, 2, 2])[1], 1.0)


class HodgesLehmannTests(unittest.TestCase):
    def test_small_sample(self):
        # Differences b - a: -1, 0, 0, 1, 1, 1, 2, 2, 3, too few to drop any for the interval
        shift, ci = stats.hodges_lehmann([1, 2, 3], [2, 3, 4])

        self.assertEqual(shift, 1)
        self.assertEqual(ci, (-1, 3))

    def test_shift(self):
        a = [float(x) for x in range(30)]
        b = [x + 10 for x in a]
        shift, (low, high) = stats.hodges_lehmann(a, b)

        self.assertEqual(shift, 10)
        self.assertTrue(0 < low < 10 < high)

    def test_no_shift(self):
        a = [1.0, 1.1, 0.9, 1.05, 0.95, 1.02, 0.98, 1.01]
        shift, (low, high) = stats.hodges_lehmann(a, list(reversed(a)))

        self.assertEqual(shift, 0)
        self.assertTrue(low < 0 < high)


class BootstrapTests(unittest.TestCase):
    def test_deterministic_for_a_seed(self):
        a, b = [1.0, 1.1, 0.9, 1.05, 0.95], [1.2, 1.3, 1.1, 1.25, 1.15]

        self.assertEqual(
            stats.bootstrap_change_pct(a, b, iterations=500, seed=7),
            stats.bootstrap_change_pct(a, b, iterations=500, seed=7),
        )

    def test_contains_the_change(self):
        a = [10.0 + 0.1 * (i % 7) for i in range(30)]
        b = [x * 1.2 for x in a]
        low, high = stats.bootstrap_change_pct(a, b, iterations=2000, seed=1)

        self.assertTrue(low <= 20 <= high)

    def test_identical(self):
        a = [10.0 + 0.1 * (i % 7) for i in range(30)]
        low, high = stats.bootstrap_change_pct(a, list(a), iterations=2000, seed=1)

        self.assertTrue(low <= 0 <= high)


class BenjaminiHochbergTests(unittest.TestCase):
    def test_adjustment(self):
        # Sorted: 0.005 * 4/1 = 0.02, 0.01 * 4/2 = 0.02, 0.03 * 4/3 = 0.04, 0.04 * 4/4 = 0.04
        adjusted = stats.benjamini_hochberg([0.01, 0.04, 0.03, 0.005])

        for value, expected in zip(adjusted, [0.02, 0.04, 0.04, 0.02]):
            self.assertAlmostEqual(value, expected)

    def test_monotone_and_capped(self):
        adjusted = stats.benjamini_hochberg([0.9, 0.8, 0.01])

        self.assertAlmostEqual(adjusted[2], 0.03)
        self.assertAlmostEqual(adjusted[1], 0.9)
        self.assertAlmostEqual(adjusted[0], 0.9)
        self.assertTrue(all(value <= 1 for value in adjusted))


class CompareTests(unittest.TestCase):
    def test_compare(self):
        a = [10.0 + 0.1 * (i % 7) for i in range(30)]
        b = [x + 1 for x in a]
        c = stats.compare(a, b, iterations=1000, seed=3)

        self.assertAlmostEqual(c["hl_shift_s"], 1.0)
        self.assertTrue(c["median_change_pct"] > 0)
        self.assertTrue(c["ci95_pct"][0] > 0)
        self.assertTrue(c["mann_whitney_p"] < 1e-6)

    def test_compare_without_bootstrap(self):
        self.assertIsNone(stats.compare([1.0, 2.0], [2.0, 3.0], iterations=0)["ci95_pct"])

    def test_too_few_values(self):
        self.assertIsNone(stats.compare([1.0], [1.0, 2.0]))

    def test_erfc_reference(self):
        # The two-sided p of z = 1.96 is 0.05, so the normal approximation is wired up correctly
        self.assertAlmostEqual(math.erfc(1.959964 / math.sqrt(2)), 0.05, places=6)


if __name__ == "__main__":
    unittest.main()
