"""clean_label_remove_temporal_context: "at" must be a whole word.

Without word boundaries the optional double stamp "at at <visit>" matched the
end of a word, so "lat at visit month 18" became "l" and "Dose Nitrat at visit
month 12" became "Dose Nitr" (TIME-CHF labels).

Run from the repository root:  python -m unittest tests.test_label_cleaning
"""
import unittest

from src.utils import clean_label_remove_temporal_context as clean


class TemporalContext(unittest.TestCase):
    def test_word_ending_in_at_is_kept(self):
        self.assertEqual(clean("tissue Doppler imaging (TDI) lat at visit month 18"), "tissue Doppler imaging (TDI) lat")
        self.assertEqual(clean("Dose Nitrat at visit month 12"), "Dose Nitrat")
        self.assertEqual(clean("Dose Nitrat Baseline"), "Dose Nitrat Baseline")

    def test_visit_stamps_are_still_removed(self):
        self.assertEqual(clean("tissue Doppler imaging (TDI) lateral at visit month 12"), "tissue Doppler imaging (TDI) lateral")
        self.assertEqual(clean("right ventricle area shortening at baseline visit echocardiogram"),
                         "right ventricle area shortening echocardiogram")
        self.assertEqual(clean("Pulmonary valve velocity at visit month 18 at visit month 18"), "Pulmonary valve velocity")
        self.assertEqual(clean("hemoglobin at at visit month 12"), "hemoglobin")


if __name__ == "__main__":
    unittest.main()
