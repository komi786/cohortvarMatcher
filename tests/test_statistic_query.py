"""Statistics query keeps min/max/quartiles when some rows of a group lack them.

On Oxigraph >= 0.4.7, MAX over a group returns nothing as soon as one row has
the value unbound (SAMPLE skips such rows). Here two data elements share the
identifier "sbp", only one with statistics: MAX blanked min/max for "sbp".
Runs the production query on an in-memory pyoxigraph store (same engine as the
server), so nothing is written to the running triple store.

Run from the repository root:  python -m unittest tests.test_statistic_query
"""
import unittest

from pyoxigraph import RdfFormat, Store

from src.query_builder import SPARQLQueryBuilder as Q, T

STUDY = "unit-test-study"
DE = "https://w3id.org/CMEO/unit-test-study/"
DATA = f"""
{Q.PREFIXES.replace("PREFIX", "@prefix").replace(">", "> .")}
<{Q.GRAPHS_URI}/{STUDY}> {{
  <{DE}sbp>   a {T.data_element} ; dc:identifier "sbp" .
  <{DE}sbp/statistic> {T.has_part} <{DE}sbp/min>, <{DE}sbp/max> .
  <{DE}sbp/min> a {T.minimum_value} ; {T.has_value} 90 .
  <{DE}sbp/max> a {T.maximum_value} ; {T.has_value} 200 .
  <{DE}sbp_2> a {T.data_element} ; dc:identifier "sbp" .
  <{DE}age>   a {T.data_element} ; dc:identifier "age" .
  <{DE}age/statistic> {T.has_part} <{DE}age/min> .
  <{DE}age/min> a {T.minimum_value} ; {T.has_value} 18 .
}}
"""


def run(query):
    store = Store()
    store.load(DATA.encode(), format=RdfFormat.TRIG)
    return {s["identifier"].value:
            {name: (s[name].value if s[name] is not None else None)
             for name in ("min_val", "max_val")}
            for s in store.query(query)}


class StatisticQuery(unittest.TestCase):
    def setUp(self):
        self.query = Q.build_statistic_query(STUDY, '"sbp" "age"')

    def test_unbound_row_does_not_blank_min_max(self):
        rows = run(self.query)
        self.assertEqual(rows["sbp"], {"min_val": "90", "max_val": "200"})

    def test_plain_variable(self):
        rows = run(self.query)
        self.assertEqual(rows["age"], {"min_val": "18", "max_val": None})

    def test_max_would_blank_it(self):
        # The case is a real trigger: the old MAX aggregates lose the values.
        old = self.query
        for s in ("min", "max", "q1", "q3"):
            old = old.replace(f"(SAMPLE(?_{s}_v)", f"(MAX(?_{s}_v)")
        self.assertNotEqual(old, self.query)
        self.assertEqual(run(old)["sbp"], {"min_val": None, "max_val": None})


if __name__ == "__main__":
    unittest.main()
