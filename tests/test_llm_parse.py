"""Optional LLM answer fields are cleaned, never fatal (C20).

Only the verdict (status_code / status) is required. A malformed
harmonized_variable used to crash on .strip(); alignment_direction and transform
reached the output unchecked, and a transform object landed in
transformation_rule as Python-dict text.

Run from the repository root:  python -m unittest tests.test_llm_parse
"""
import json
import logging
import unittest

# Keep test runs from creating llm_logs.log (see tests/test_llm_failures.py).
logging.getLogger("cohortvarlinker.llm_logs").addHandler(logging.NullHandler())

from src.llm_call import _clean_direction, _clean_transform, _parse_single

BASE = {"status_code": 2, "status": "COMPATIBLE", "confidence": 0.9, "reason": "r"}


def parse(**fields):
    matched, _, _, reason = _parse_single(json.dumps({**BASE, **fields}))
    return matched, json.loads(reason)


class HarmonizedVariable(unittest.TestCase):
    def test_text_kept_and_stripped(self):
        _, d = parse(harmonized_variable="  systolic blood pressure ")
        self.assertEqual(d["harmonized_variable"], "systolic blood pressure")

    def test_non_string_becomes_empty_and_verdict_kept(self):
        for bad in (5, ["sbp", "dbp"], {"name": "sbp"}, None):
            matched, d = parse(harmonized_variable=bad)
            self.assertTrue(matched, bad)
            self.assertEqual(d["harmonized_variable"], "", bad)


class AlignmentDirection(unittest.TestCase):
    def test_variants_normalised_to_enum(self):
        for raw in ("source to target", "Source_to_Target", "source->target",
                    "  SOURCE  to   target ", "source-to-target"):
            self.assertEqual(_clean_direction(raw), "source to target", raw)
        self.assertEqual(_clean_direction("Both_for_Derivation"), "both for derivation")

    def test_outside_enum_becomes_empty(self):
        for raw in ("forward", "source target", 3, None, ""):
            self.assertEqual(_clean_direction(raw), "", raw)

    def test_both_direction_fields_agree(self):
        _, d = parse(alignment_direction="Target_to_Source")
        self.assertEqual(d["alignment_direction"], "target to source")
        self.assertEqual(d["transform_direction"], "target to source")


class Transform(unittest.TestCase):
    def test_empty_or_unusable_becomes_empty(self):
        for raw in ("", "   ", None, [1, 2], 7, {}, {"junk": 1}):
            self.assertEqual(_clean_transform(raw), "", raw)

    def test_plain_text_kept_as_source_operation(self):
        out = json.loads(_clean_transform("multiply by 0.0259"))
        self.assertEqual(out["source_operation"], "multiply by 0.0259")
        self.assertEqual(out["target_operation"], "")
        self.assertEqual(out["value_mapping"], {})
        self.assertEqual(out["missing_mapping"], "unknown")

    def test_partial_object_filled_and_unknown_keys_dropped(self):
        out = json.loads(_clean_transform(
            {"source_operation": "mg/dL -> mmol/L x 0.0259", "reference": "SI", "junk": 1}))
        self.assertEqual(set(out), {"source_operation", "target_operation", "information_loss",
                                    "reference", "value_mapping", "missing_mapping"})
        self.assertEqual(out["reference"], "SI")

    def test_value_mapping_and_numeric_rule_cleaned(self):
        out = json.loads(_clean_transform({
            "source_operation": "a",
            "value_mapping": {"source": {"1": "yes", "0": 0}, "other": {"x": "y"}},
            "missing_mapping": "no",
            "numeric_rule": {"source": "x*10", "target": None},
        }))
        self.assertEqual(out["value_mapping"], {"source": {"1": "yes", "0": "0"}})
        self.assertEqual(out["missing_mapping"], "unknown")   # schema allows only "unknown"
        self.assertEqual(out["numeric_rule"], {"source": "x*10"})

    def test_stored_as_json_string(self):
        _, d = parse(transform={"source_operation": "x10"})
        self.assertIsInstance(d["transform"], str)
        self.assertEqual(json.loads(d["transform"])["source_operation"], "x10")


class VerdictUnaffected(unittest.TestCase):
    def test_all_optional_fields_malformed_still_a_verdict(self):
        matched, d = parse(harmonized_variable=5, alignment_direction="forward", transform=[1])
        self.assertTrue(matched)
        self.assertEqual(d["status"], "COMPATIBLE")
        self.assertEqual((d["harmonized_variable"], d["alignment_direction"], d["transform"]), ("", "", ""))


if __name__ == "__main__":
    unittest.main()
