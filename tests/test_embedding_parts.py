"""Embedding parts: one part per label or concept name, lists split per code.

'|' separates concepts in dictionary lists, but a single name can contain it
too (LOINC "component | system | method", TIME-CHF TDISystlat's concept
"Peak Doppler systolic|Lateral| ultrasonography of heart tissue"). Parts are
no longer split on '|'; context names are split one per code, as the knowledge
graph stores them, so index and query parts follow the same rule.

Run from the repository root:  python -m unittest tests.test_embedding_parts
"""
import unittest

from src.data_model import EmbeddingType
from src.vector_db import context_concept_names, embedding_parts, embedding_text, get_csv_text


def row(**kw):
    base = {
        "variable name": "tdisystlat",
        "variable label": "Tissue Doppler imaging (TDI) lateral",
        "variable concept name": "Peak Doppler systolic|Lateral| ultrasonography of heart tissue",
        "additional context concept name": "",
        "additional context concept code": "",
        "additional context omop id": "",
    }
    base.update(kw)
    return base


class EmbeddingParts(unittest.TestCase):
    def test_a_concept_name_with_pipes_is_one_part(self):
        parts, _ = get_csv_text(row(), EmbeddingType.EH.value)
        self.assertEqual(embedding_parts(parts), ["tissue doppler imaging (tdi) lateral",
                                                  "peak doppler systolic|lateral| ultrasonography of heart tissue"])

    def test_context_list_is_split_one_name_per_code(self):
        r = row(**{"additional context concept name": "Diastolic phase|Echocardiography",
                   "additional context concept code": "snomed:1|snomed:2",
                   "additional context omop id": "11|22"})
        self.assertEqual(context_concept_names(r), ["diastolic phase", "echocardiography"])
        parts, _ = get_csv_text(r, EmbeddingType.EC.value)
        self.assertEqual(embedding_parts(parts), ["peak doppler systolic|lateral| ultrasonography of heart tissue",
                                                  "diastolic phase", "echocardiography"])

    def test_context_left_out_when_names_and_codes_differ(self):
        r = row(**{"additional context concept name": "Fractional shortening|Echocardiography",
                   "additional context concept code": "snomed:1",
                   "additional context omop id": "11"})
        self.assertEqual(context_concept_names(r), [])

    def test_query_side_labels_from_the_graph_are_not_split(self):
        # neuro_matcher._vector_parts passes the graph's labels, one per concept
        self.assertEqual(embedding_parts(["basal rhythm (sr| afib| other)", "ecg finding", "ECG finding"]),
                         ["basal rhythm (sr| afib| other)", "ecg finding"])

    def test_text_vector_is_unchanged(self):
        parts, _ = get_csv_text(row(), EmbeddingType.EH.value)
        self.assertEqual(embedding_text(parts),
                         embedding_text(["tissue doppler imaging (tdi) lateral", "peak doppler systolic",
                                         "lateral", "ultrasonography of heart tissue"]))


if __name__ == "__main__":
    unittest.main()
