"""The study metadata graph answers the matcher's own queries.

Builds the graph from data/studies_metadata.xlsx (src/study_kg.py), loads it into
an in-memory Oxigraph store and runs the project's SPARQL code on it. Nothing is written
to the live store or to data/graphs.

Run from the repository root:  python -m unittest tests.test_study_kg
"""
import unittest
from pathlib import Path
from unittest import mock

import pyoxigraph as ox

import src.utils as U
from src.query_builder import SPARQLQueryBuilder as QB
from src.study_kg import GRAPH_IRI, generate_studies_kg, parse_date, items

ROOT = Path(__file__).resolve().parent.parent
XLSX = ROOT / "data" / "studies_metadata.xlsx"
DC_ID = "<http://purl.org/dc/elements/1.1/identifier>"
SDE = "<http://purl.obolibrary.org/obo/OBI_0000471>"


def rows(store, query):
    res = store.query(query)
    names = [v.value for v in res.variables]
    return [{k: (r[k].value if r[k] is not None else None) for k in names} for r in res]


class StoreWrapper:
    """Stands in for SPARQLWrapper inside src.utils, answering from the in-memory store."""
    store = None

    def __init__(self, *a, **k): pass
    def setReturnFormat(self, *a): pass
    def setQuery(self, q): self.q = q
    def query(self): return self

    def convert(self):
        return {"results": {"bindings": [{k: {"value": v} for k, v in r.items() if v is not None}
                                         for r in rows(StoreWrapper.store, self.q)]}}


class CellParsing(unittest.TestCase):
    def test_dates(self):
        self.assertEqual(parse_date("2008"), ("year", "2008"))
        self.assertEqual(parse_date("January 2008"), ("year_month", "2008-01"))
        self.assertEqual(parse_date("1.11.2013"), ("datetime", "2013-11-01T00:00:00"))
        self.assertEqual(parse_date("tbd"), (None, None))

    def test_list_cells_split_on_semicolon_only(self):
        self.assertEqual(items(" a; b ;; "), ["a", "b"])
        self.assertEqual(items("wrapped\ntext"), ["wrapped\ntext"])


@unittest.skipUnless(XLSX.exists(), "data/studies_metadata.xlsx not present")
class StudyGraph(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ds = generate_studies_kg(XLSX, verbose=False)
        cls.store = ox.Store()
        cls.store.load(input=ds.serialize(format="nquads").encode(), format=ox.RdfFormat.N_QUADS)
        cls.ids = sorted(r["n"] for r in rows(cls.store, f"SELECT DISTINCT ?n WHERE {{ GRAPH ?g {{ ?s a {SDE} ; {DC_ID} ?n }} }}"))
        StoreWrapper.store = cls.store

    def test_all_triples_in_named_graph(self):
        graphs = {r["g"] for r in rows(self.store, "SELECT DISTINCT ?g WHERE { GRAPH ?g { ?s ?p ?o } }")}
        self.assertEqual(graphs, {GRAPH_IRI})
        self.assertEqual(rows(self.store, "SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }")[0]["n"], "0")

    def test_no_placeholder_literals(self):
        bad = rows(self.store, 'SELECT ?o WHERE { GRAPH ?g { ?s ?p ?o FILTER(isLiteral(?o) && '
                               'LCASE(STR(?o)) IN ("", "nan", "none", "<na>")) } }')
        self.assertEqual(bad, [])

    def test_study_context_for_every_study(self):
        self.assertGreater(len(self.ids), 0)
        for sid in self.ids:
            with self.subTest(study=sid):
                res = rows(self.store, QB.build_study_context_query(sid))
                self.assertEqual(len(res), 1)
                self.assertEqual(res[0]["study_name"], sid)
                for value in res[0].values():
                    self.assertNotIn((value or "x").strip().lower(), {"nan", "none", ""})

    def test_member_studies_query(self):
        with mock.patch.object(U, "SPARQLWrapper", StoreWrapper):
            members = {sid: U.get_member_studies(sid) for sid in self.ids}
        children = [c for m in members.values() for c in m]
        self.assertTrue(set(children) <= set(self.ids))
        self.assertEqual(members.get("gissi-hf"), ["gissi-hf-outcomes"])     # found from either side
        self.assertEqual(members.get("gissi-hf-outcomes"), ["gissi-hf"])


if __name__ == "__main__":
    unittest.main()
