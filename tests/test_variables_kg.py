"""The cohort variable graph: reshaping of dictionary rows and the built graph for Aachen-HF.

Builds the graph in memory; nothing is written to the triplestore or to data/graphs.

Run from the repository root:  python -m unittest tests.test_variables_kg
"""
import unittest
from pathlib import Path

import pandas as pd
from rdflib import RDF, URIRef

from src.variables_kg import (CMEO, OBI, STUDIES_GRAPH, additional_concepts, categories_of,
                              numeric, process_variables_metadata_file)

ROOT = Path(__file__).resolve().parent.parent
AACHEN = ROOT / "data" / "cohorts" / "cross_mapping_used_in_article" / "Aachen-HF"


def row(**cells) -> pd.Series:
    base = {"variablename": "x", "vartype": "str", "categorical": None,
            "categorical value concept name": None, "categorical value concept code": None,
            "categorical value omop id": None, "additional context concept name": None,
            "additional context concept code": None, "additional context omop id": None}
    return pd.Series({**base, **cells})


class Reshape(unittest.TestCase):
    def test_categories_get_the_concept_in_the_same_position(self):
        cats = categories_of(row(categorical="ramipril=ramipril|enalapril=enalapril",
                                 **{"categorical value concept name": "ramipril|enalapril",
                                    "categorical value concept code": "rxnorm:35296|rxnorm:3827",
                                    "categorical value omop id": "1334456|1341927"}), [])
        self.assertEqual([(c.label, c.concept.code, c.concept.omop_id) for c in cats],
                         [("ramipril", "rxnorm:35296", 1334456), ("enalapril", "rxnorm:3827", 1341927)])

    def test_missing_category_codes_warn_instead_of_crashing(self):
        warnings = []
        cats = categories_of(row(categorical="1=yes|0=no",
                                 **{"categorical value concept name": "yes|no",
                                    "categorical value concept code": "loinc:LA33-6",
                                    "categorical value omop id": "45877994"}), warnings)
        self.assertEqual(len(cats), 2)
        self.assertIsNone(cats[1].concept.code)
        self.assertEqual(len(warnings), 1)

    def test_unequal_additional_context_is_left_out_with_a_warning(self):
        warnings = []
        concepts = additional_concepts(row(**{"additional context concept name": "type|severity",
                                              "additional context concept code": "snomed:410656007",
                                              "additional context omop id": "4259643"}), warnings)
        self.assertEqual(concepts, [])
        self.assertEqual(len(warnings), 1)

    def test_numeric_eda_values(self):
        self.assertEqual(numeric("12"), (12, numeric(1)[1]))
        self.assertAlmostEqual(numeric(" 0.5 ")[0], 0.5)
        for empty in ("nan", "", "n/a", None, float("nan")):
            self.assertIsNone(numeric(empty))


@unittest.skipUnless(AACHEN.exists(), "Aachen-HF dictionary not present")
class AachenGraph(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dictionary = next(AACHEN.glob("*.csv"))
        eda = next(AACHEN.glob("*.json"), None)
        cls.ds, cls.cohort_id = process_variables_metadata_file(str(dictionary), cohort_name="Aachen-HF",
                                                                eda_file_path=str(eda) if eda else None,
                                                                verbose=False)
        cls.cohort_graph = URIRef("https://w3id.org/CMEO/graph/aachen-hf")
        cls.n_variables = pd.read_csv(dictionary)["VARIABLENAME"].str.lower().nunique()

    def contexts(self):
        return {str(c.identifier) if hasattr(c, "identifier") else str(c)
                for _, _, _, c in self.ds.quads((None, None, None, None))}

    def test_only_the_cohort_and_studies_graphs(self):
        self.assertEqual(self.contexts(), {str(self.cohort_graph), str(STUDIES_GRAPH)})

    def test_every_variable_is_linked_from_the_study(self):
        variables = set(self.ds.graph(self.cohort_graph).subjects(RDF.type, CMEO.data_element))
        linked = set(self.ds.graph(STUDIES_GRAPH).objects())
        self.assertEqual(len(variables), self.n_variables)
        self.assertEqual(linked, variables)

    def test_ace_categories_and_concepts(self):
        g = self.ds.graph(self.cohort_graph)
        ace = URIRef("https://w3id.org/CMEO/aachen-hf/ace")
        specs = {str(s).rsplit("/", 1)[-1] for s in g.objects(ace, OBI.has_value_specification)
                 if (s, RDF.type, OBI.categorical_value_specification) in g}
        self.assertEqual(specs, {"ramipril", "enalapril", "perindopril"})
        code_set = URIRef(f"{ace}/code_set")       # variable concept first, then additional context
        self.assertEqual(len(list(g.objects(code_set, RDF["_1"]))), 1)
        self.assertEqual(len(list(g.objects(code_set, RDF["_2"]))), 1)
    def test_local_codes_live_under_the_cohort_not_the_graph(self):
        nodes = {str(x) for t in self.ds.graph(self.cohort_graph) for x in t if isinstance(x, URIRef)}
        self.assertFalse([n for n in nodes if n.startswith(f"{self.cohort_graph}/")])
        self.assertIn("https://w3id.org/CMEO/aachen-hf/icv2000000042", nodes)


if __name__ == "__main__":
    unittest.main()
