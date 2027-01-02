import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src import v24_features


class TestKnttFormulasCatalog(unittest.TestCase):
    def setUp(self):
        v24_features._KNTT_CACHE = None

    def test_catalog_hierarchy_and_counts(self):
        cat = v24_features.get_kntt_catalog()
        self.assertEqual(cat["total_count"], 435)
        bands = {b["id"]: b for b in cat["bands"]}
        self.assertEqual(bands["k1-k5"]["grades"], [1, 2, 3, 4, 5])
        self.assertEqual(bands["k1-k5"]["count"], 0)
        self.assertFalse(bands["k1-k5"]["available"])

        self.assertEqual(bands["k6-k9"]["grades"], [6, 7, 8, 9])
        self.assertEqual(bands["k6-k9"]["count"], 435)
        self.assertTrue(bands["k6-k9"]["available"])

        self.assertEqual(bands["k10-k12"]["grades"], [10, 11, 12])
        self.assertEqual(bands["k10-k12"]["count"], 0)
        self.assertFalse(bands["k10-k12"]["available"])

        g8 = cat["grades"]["8"]
        self.assertEqual(g8["count"], 188)
        g8_shorts = [s["short_name"] for s in g8["subjects"]]
        self.assertEqual(g8_shorts, ["Toán", "KHTN", "Công nghệ", "Tin học"])

    def test_query_by_grade_subject_and_search(self):
        g8_khtn = v24_features.query_kntt_formulas(grade=8, subject="KHTN")
        self.assertEqual(len(g8_khtn), 87)
        g8_tech = v24_features.query_kntt_formulas(grade=8, subject="Công nghệ")
        self.assertEqual(len(g8_tech), 13)
        g6_math = v24_features.query_kntt_formulas(grade=6, subject="Toán")
        self.assertEqual(len(g6_math), 76)
        g1 = v24_features.query_kntt_formulas(grade=1)
        self.assertEqual(g1, [])


if __name__ == "__main__":
    unittest.main()
