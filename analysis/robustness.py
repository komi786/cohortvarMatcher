"""Robustness of candidate retrieval to metadata perturbation (retrieval only, no LLM).

Each test perturbs 15% of the eligible TIME-CHF source variables and 15% of the eligible
variables of every target study, never both variables of an annotated pair, reruns
candidate retrieval (symbolic G, embedding E, combined G+E; BioLORD) and counts how many
annotated harmonizable pairs with a perturbed variable are still retrieved.

usage
  python -m analysis.robustness                          # every test x seeds 1-3, then the table
  python -m analysis.robustness --test typing_error --seed 1
  python -m analysis.robustness --table                  # table only, from finished runs
  python -m analysis.robustness --code-dir ../paper_code # run against another checkout (e.g. the paper tag)

inputs (local, gitignored)
  data/cohorts/cross_mapping_used_in_article/   dictionaries used for the paper
  data/ground_truth_pairs.xlsx                  corrected ground truth
  data/studies_metadata.xlsx                    study-level metadata
  data/robustness_inputs/                       erroneous_codes, equivalent_codes, abbreviations, implicit_units (.csv)
  graph_nx.pkl.gz                               cached OMOP graph

outputs: data/output/robustness/<run>/ per run, table_robustness.csv/.tex and
table_robustness_by_side.csv in data/output/robustness/.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
DICTS = REPO / "data/cohorts/cross_mapping_used_in_article"
GT = REPO / "data/ground_truth_pairs.xlsx"
STUDIES = REPO / "data/studies_metadata.xlsx"
MAPS = REPO / "data/robustness_inputs"
OMOP_GRAPH = REPO / "graph_nx.pkl.gz"
OUT = REPO / "data/output/robustness"

RATE, SEEDS, MODEL = 0.15, (1, 2, 3), "biolord"
SOURCE, TARGETS = "time-chf", ["aachen-hf", "gissi-hf", "viennahf-register", "biostat-chf"]
MODES = {"OO": "G", "NE": "E", "OEH": "G+E"}
GRAPH_VOCABS = {"SNOMED", "LOINC", "RXNORM", "ATC"}   # equivalent-code replacements limited to these


def study_key(folder: str) -> str:
    """Study key used for variable selection and the perturbation maps. The outcomes folder
    was called GISSI-HF_Outcomes when the experiment was designed; keeping that key keeps
    the selected variables identical whatever the folder is called now."""
    return folder.strip().lower().replace("-outcomes", "_outcomes")


def norm(x) -> str:
    return str(x).strip().lower()


# =========================================================================== perturbations
# Each function takes one dictionary row (c: lower-case -> actual column name) and returns
# {column: new value}; an empty dict means the row cannot be perturbed this way.

def label_to_variable_name(row, c, **_):
    return {c["variablelabel"]: str(row[c["variablename"]])}


_KEYS = ["qwertyuiop", "asdfghjkl", "zxcvbnm"]
# timing words are removed before matching, so a typo there would not test matching
_NO_TYPO = {"baseline", "month", "months", "follow", "visit", "visits", "years", "weeks", "during",
            "after", "before", "first", "second", "third", "fourth", "fifth", "sixth"}


def _neighbour_key(ch: str, h: int) -> str:
    low = ch.lower()
    for r, keys in enumerate(_KEYS):
        if low in keys:
            j = keys.index(low)
            cand = [keys[k] for k in (j - 1, j + 1) if 0 <= k < len(keys)]
            cand += [_KEYS[rr][j] for rr in (r - 1, r + 1) if 0 <= rr < 3 and j < len(_KEYS[rr])]
            out = cand[h % len(cand)]
            return out.upper() if ch.isupper() else out
    return ch


def typing_error(row, c, study, seed, **_):
    """One typo in one word of at least 5 letters: transposition, deletion, doubled letter or
    neighbouring key. Word, position and kind are fixed by a hash of (study, variable, seed)."""
    label = str(row[c["variablelabel"]])
    words = [m for m in re.finditer(r"[A-Za-z]{5,}", label) if m.group().lower() not in _NO_TYPO]
    if not words:
        return {}
    h = int(hashlib.sha256(f"{study}|{norm(row[c['variablename']])}|{seed}|E1".encode()).hexdigest(), 16)
    w = words[h % len(words)]
    word, h = w.group(), h // 7
    i = 1 + h % (len(word) - 2)                       # never the first or last letter
    kind = (h // 97) % 4
    if kind == 0:
        new = word[:i] + word[i + 1] + word[i] + word[i + 2:]
    elif kind == 1:
        new = word[:i] + word[i + 1:]
    elif kind == 2:
        new = word[:i] + word[i] + word[i:]
    else:
        new = word[:i] + _neighbour_key(word[i], h // 389) + word[i + 1:]
    if new == word:                                   # e.g. transposing 'll'
        new = word[:i] + word[i + 1:]
    return {c["variablelabel"]: label[:w.start()] + new + label[w.end():]}


def abbreviate_clinical_term(row, c, study, abbreviations, **_):
    hit = abbreviations.get((study, norm(row[c["variablename"]])))
    return {c["variablelabel"]: hit[0]} if hit and hit[0] else {}


def label_to_abbreviation(row, c, study, abbreviations, **_):
    hit = abbreviations.get((study, norm(row[c["variablename"]])))
    return {c["variablelabel"]: hit[1]} if hit and hit[1] else {}


def _swap_code(row, c, study, code_map):
    hit = code_map.get((study, norm(row[c["variablename"]])))
    if not hit:
        return {}
    code, omop_id, name = hit
    return {c["variable concept code"]: code, c["variable omop id"]: omop_id, c["variable concept name"]: name}


def equivalent_code(row, c, study, equivalent_codes, **_):
    return _swap_code(row, c, study, equivalent_codes)


def erroneous_code(row, c, study, erroneous_codes, **_):
    """Code replaced by a sibling or parent concept."""
    return _swap_code(row, c, study, erroneous_codes)


UNIT_ALIASES = [
    {"kg", "kilogram", "kilograms"}, {"g", "gram", "grams"}, {"mg", "milligram", "milligrams"},
    {"cm", "centimeter", "centimeters", "centimetre"}, {"m", "meter", "meters", "metre"},
    {"mm", "millimeter", "millimeters"},
    {"bpm", "beats/min", "beats per minute", "/min", "1/min", "b/min", "{beats}/min"},
    {"mmhg", "mm hg", "mm[hg]", "millimeter mercury column"},
    {"year", "years", "yr", "yrs", "a"}, {"day", "days", "d"}, {"month", "months", "mo"},
    {"ms", "msec", "millisecond", "milliseconds"}, {"%", "percent"},
    {"umol/l", "µmol/l", "μmol/l", "micromol/l"}, {"u/l", "[u]/l", "iu/l", "unit per liter"},
    {"mg/dl", "mg/100ml"}, {"g/dl", "g/100ml"}, {"kg/m2", "kg/m^2", "kg/m²"},
]


def _norm_unit(u) -> str:
    u = re.sub(r"^ucum:", "", str(u or "").strip().lower()).replace("µ", "u").replace("μ", "u")
    return re.sub(r"\s+", " ", u)


def _unit_spellings(*units) -> list[str]:
    base = {_norm_unit(u) for u in units if str(u or "").strip()}
    out = set(base)
    for grp in UNIT_ALIASES:
        g = {_norm_unit(x) for x in grp}
        if base & g:
            out |= g
    return sorted((x for x in out if x), key=len, reverse=True)


def _strip_unit(label: str, *units) -> str:
    new = label
    for u in _unit_spellings(*units):
        pat, end = re.escape(u).replace("\\ ", "\\s*"), r"(?![A-Za-z0-9])"
        new = re.sub(rf"\s*[\(\[]\s*(in\s+)?{pat}{end}\s*[\)\]]", "", new, flags=re.I)   # (kg), [in mg]
        new = re.sub(rf"\s+in\s+{pat}{end}(?!\s+of\b)", "", new, flags=re.I)          # 'in years'
        if len(u) > 1 or u == "%":
            new = re.sub(rf"(,|\s)\s*{pat}{end}\s*$", "", new, flags=re.I)             # trailing ', kg'
    return label if new == label else (re.sub(r"\s{2,}", " ", new).strip(" ,") or label)


def remove_unit(row, c, study, implicit_units, **_):
    """Unit fields blanked, and the unit removed from the label where the label states it."""
    key = (study, norm(row[c["variablename"]]))
    if key not in implicit_units:
        return {}
    ch = {c[k]: "" for k in ("units", "unit concept name", "unit concept code", "unit omop id") if k in c}
    units = [row[c["units"]]] + [row[c[k]] for k in ("unit concept code", "unit concept name") if k in c]
    label = str(row[c["variablelabel"]])
    new = _strip_unit(label, *units) if implicit_units[key] else label
    if new != label:
        ch[c["variablelabel"]] = new
    return ch


# test -> (table label, perturbations). Composite tests change the same variables with both.
TESTS = {
    "baseline":                       ("None (all pairs)", []),
    "variable_name":                  ("Replaced by variable name", [label_to_variable_name]),
    "typing_error":                   ("Typing error", [typing_error]),
    "abbreviated_term":               ("Clinical term abbreviated", [abbreviate_clinical_term]),
    "abbreviation_only":              ("Reduced to an abbreviation", [label_to_abbreviation]),
    "unit_removed":                   ("Unit removed", [remove_unit]),
    "equivalent_code":                ("Equivalent code from another vocabulary", [equivalent_code]),
    "equivalent_code+variable_name":  ("with label replaced by variable name", [label_to_variable_name, equivalent_code]),
    "erroneous_code":                 ("Erroneous code", [erroneous_code]),
    "erroneous_code+variable_name":   ("with label replaced by variable name", [erroneous_code, label_to_variable_name]),
}
LABEL_TESTS = ["variable_name", "typing_error", "abbreviated_term", "abbreviation_only", "unit_removed"]
CODE_TESTS = ["equivalent_code", "equivalent_code+variable_name", "erroneous_code", "erroneous_code+variable_name"]


def load_maps() -> dict:
    """The fixed perturbation inputs, keyed by (study key, variable name)."""
    def read(name):
        return pd.read_csv(MAPS / f"{name}.csv", dtype=str, keep_default_na=False)

    def codes(df):
        return {(study_key(r["study"]), norm(r["variablename"])):
                (r["new_code"].strip().lower(), r["new_omop_id"].strip().split(".")[0], r["new_concept_name"].strip())
                for _, r in df.iterrows() if r["new_code"].strip() and r["new_omop_id"].strip()}

    ab = read("abbreviations")
    iu = read("implicit_units")
    eq = read("equivalent_codes")
    return {
        "abbreviations": {(study_key(r["study"]), norm(r["variablename"])): (r["abbreviated_label"], r["abbreviation_only"])
                          for _, r in ab.iterrows() if r["abbreviated_label"].strip()},
        # only vocabularies the OMOP graph contains; ICD is not in the Athena download and no dictionary uses it
        "equivalent_codes": codes(eq[eq["new_vocabulary"].str.strip().str.upper().isin(GRAPH_VOCABS)]),
        "erroneous_codes": codes(read("erroneous_codes")),
        "implicit_units": {(study_key(r["study"]), norm(r["variablename"])): r["label_repeats_unit"].lower() == "true"
                           for _, r in iu.iterrows()},
    }


def eligible(fn, row, c, study, maps) -> bool:
    key = (study, norm(row[c["variablename"]]))
    if fn is label_to_abbreviation:
        return bool(maps["abbreviations"].get(key, ("", ""))[1])
    table = {abbreviate_clinical_term: "abbreviations", equivalent_code: "equivalent_codes",
             erroneous_code: "erroneous_codes", remove_unit: "implicit_units"}.get(fn)
    return table is None or key in maps[table]       # label_to_variable_name, typing_error: every row


# =========================================================================== selection
def row_order(study: str, df: pd.DataFrame, c: dict, seed: int) -> list[int]:
    """Random row order per (study, seed), the same for every test."""
    idx = [i for i, v in enumerate(df[c["variablename"]]) if str(v).strip()]
    h = int(hashlib.sha256(f"{study}|{seed}".encode()).hexdigest()[:8], 16)
    return [int(i) for i in np.random.default_rng(h).permutation(idx)]


def gt_partners() -> dict[str, set]:
    """{source variable: {(target study, target variable)}} over all annotated pairs."""
    from src.utils import canonical_var_key
    g = pd.read_excel(GT)
    g = g[g.source_study.str.strip().str.lower() == SOURCE]
    out: dict[str, set] = {}
    for sv, ts, tv in zip(g.source_var_name, g.target_study, g.target_var_name):
        if pd.notna(sv) and pd.notna(tv):
            out.setdefault(canonical_var_key(sv), set()).add((norm(ts), canonical_var_key(tv)))
    return out


def perturb_dictionaries(test: str, seed: int, out_dir: Path) -> pd.DataFrame:
    """Write perturbed copies of all dictionaries (EDA files copied unchanged) and return a
    log of every change. Source pool: the annotated source variables. Target pool: every
    variable except the annotated partners of perturbed source variables."""
    from src.utils import canonical_var_key
    fns, maps = TESTS[test][1], load_maps()
    partners = gt_partners()
    excluded: set = set()
    log = []
    folders = sorted((d for d in os.listdir(DICTS) if (DICTS / d).is_dir() and glob.glob(str(DICTS / d / "*.csv"))),
                     key=lambda d: d.lower() != SOURCE)                       # source first
    for folder in folders:
        csv = sorted(glob.glob(str(DICTS / folder / "*.csv")))[0]
        df = pd.read_csv(csv, dtype=str, keep_default_na=False)
        c = {col.strip().lower(): col for col in df.columns}
        study = study_key(folder)
        (out_dir / folder).mkdir(parents=True, exist_ok=True)
        for f in glob.glob(str(DICTS / folder / "*.json")):
            shutil.copy(f, out_dir / folder)
        order = row_order(study, df, c, seed)
        name = lambda i: canonical_var_key(df.iat[i, df.columns.get_loc(c["variablename"])])
        is_source = study == SOURCE
        gt_study = "gissi-hf" if study == "gissi-hf_outcomes" else study
        side = ({i for i in order if name(i) in partners} if is_source
                else {i for i in order if (gt_study, name(i)) not in excluded})
        pools = [{i for i in side if eligible(fn, df.iloc[i], c, study, maps)} for fn in fns]
        if len(fns) > 1:                                                      # composite: same variables
            pools = [set.intersection(*pools)] * len(fns)
        touched = set()
        for fn, pool in zip(fns, pools):
            ranked = [i for i in order if i in pool]
            for i in sorted(ranked[:math.ceil(RATE * len(ranked))]):
                row = df.iloc[i]
                ch = fn(row, c, study=study, seed=seed, **maps)
                log.append({"study": folder, "variablename": row[c["variablename"]], "perturbation": fn.__name__,
                            "applied": bool(ch),
                            "changes": "; ".join(f"{k}: {row[k]!r} -> {v!r}" for k, v in ch.items())})
                for k, v in ch.items():
                    df.iat[i, df.columns.get_loc(k)] = v
                if ch:
                    touched.add(i)
        if is_source:
            for i in touched:
                excluded |= partners.get(name(i), set())
        df.to_csv(out_dir / folder / os.path.basename(csv), index=False)
    return pd.DataFrame(log, columns=["study", "variablename", "perturbation", "applied", "changes"])


# =========================================================================== private triplestore
def start_triplestore() -> str:
    """In-memory SPARQL endpoint in a background thread, so the real Oxigraph store is never
    touched. Serves /query, /update and /store as the pipeline expects."""
    import pyoxigraph as ox
    store = ox.Store()
    fmt = {"application/trig": ox.RdfFormat.TRIG, "text/turtle": ox.RdfFormat.TURTLE,
           "application/n-triples": ox.RdfFormat.N_TRIPLES, "application/n-quads": ox.RdfFormat.N_QUADS}
    unbound = "␟__unbound__"
    # argument limited to one level of brackets, so queries that already guard against
    # unbound values (GROUP_CONCAT(COALESCE(...)) inside IF) are left alone
    gc_re = re.compile(r'GROUP_CONCAT\s*\(\s*(DISTINCT\s+)?((?:[^;()]|\([^()]*\))+?)\s*;\s*SEPARATOR\s*=\s*"([^"]*)"\s*\)\s*AS\s*\?(\w+)',
                       re.I | re.S)

    def term(t):
        if isinstance(t, ox.NamedNode):
            return {"type": "uri", "value": t.value}
        if isinstance(t, ox.BlankNode):
            return {"type": "bnode", "value": t.value}
        d = {"type": "literal", "value": t.value}
        if t.language:
            d["xml:lang"] = t.language
        elif t.datatype and t.datatype.value != "http://www.w3.org/2001/XMLSchema#string":
            d["datatype"] = t.datatype.value
        return d

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def send(self, code, body=b"", ctype="text/plain"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def param(self, key):
            q = parse_qs(urlparse(self.path).query)
            if key in q:
                return q[key][0]
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n).decode() if n else ""
            if (self.headers.get("Content-Type") or "").startswith("application/x-www-form-urlencoded"):
                return parse_qs(body).get(key, [None])[0]
            return body

        def query(self, q):
            # pyoxigraph drops a whole GROUP_CONCAT when one value is unbound; the Oxigraph
            # server skips that value. Emulate the server.
            seps = {}

            def sub(m):
                seps[m.group(4)] = m.group(3)
                return f'GROUP_CONCAT({m.group(1) or ""}COALESCE({m.group(2)}, "{unbound}"); SEPARATOR="{m.group(3)}") AS ?{m.group(4)}'
            q = gc_re.sub(sub, q)
            res = store.query(q, use_default_graph_as_union=False)
            if isinstance(res, bool) or type(res).__name__ == "QueryBoolean":
                return self.send(200, json.dumps({"head": {}, "boolean": bool(res)}).encode(), "application/sparql-results+json")
            if isinstance(res, ox.QuerySolutions):
                names = [v.value for v in res.variables]
                gc = set(re.findall(r"GROUP_CONCAT\s*\(.*?\)\s*AS\s*\?(\w+)", q, flags=re.I | re.S))
                rows = []
                for sol in res:
                    b = {}
                    for v in names:
                        t = sol[v]
                        if t is not None:
                            b[v] = term(t)
                            if v in seps:
                                sep = seps[v]
                                val = b[v]["value"]
                                b[v]["value"] = sep.join(x for x in val.split(sep) if x != unbound) if sep else val.replace(unbound, "")
                        elif v in gc:
                            b[v] = {"type": "literal", "value": ""}
                    rows.append(b)
                return self.send(200, json.dumps({"head": {"vars": names}, "results": {"bindings": rows}}).encode(),
                                 "application/sparql-results+json")
            return self.send(200, ox.serialize(res, format=ox.RdfFormat.N_TRIPLES) or b"", "text/turtle")

        def do_GET(self):
            path = urlparse(self.path).path.rstrip("/")
            return self.query(self.param("query")) if path == "/query" else self.send(404)

        def do_POST(self):
            path = urlparse(self.path).path.rstrip("/")
            try:
                if path == "/query":
                    return self.query(self.param("query"))
                if path == "/update":
                    store.update(self.param("update"))
                    return self.send(204)
                if path == "/store":
                    n = int(self.headers.get("Content-Length") or 0)
                    ctype = (self.headers.get("Content-Type") or "application/trig").split(";")[0].strip()
                    store.load(self.rfile.read(n), format=fmt.get(ctype, ox.RdfFormat.TRIG))
                    return self.send(204)
                return self.send(404)
            except Exception as e:                                          # report, keep serving
                return self.send(400, str(e).encode())

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}"


# =========================================================================== one run
def run(test: str, seed: int, code_dir: Path, out_root: Path) -> pd.DataFrame:
    """Perturb, build the knowledge graphs, index, retrieve candidates in three modes, score."""
    name = test if test == "baseline" else f"{test}_s{seed}"
    out = out_root / name
    shutil.rmtree(out, ignore_errors=True)
    dicts = out / "dictionaries"
    t_start = time.time()

    # the pipeline reads its settings at import: point it at a private store and block
    # every network service before anything from src is imported
    os.environ["SPARQL_ENDPOINT"] = start_triplestore()
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", LITELLM_BASE_URL="http://127.0.0.1:9")
    for k in ("OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "FIREWORKS_API_KEY", "LITELLM_API_KEY"):
        os.environ[k] = ""
    sys.path.insert(0, str(code_dir))
    os.chdir(code_dir)                    # the pipeline finds ../data/models relative to the working folder

    import requests
    from qdrant_client import QdrantClient, models as qm
    from src.config import settings
    from src.study_kg import generate_studies_kg
    from src.variables_kg import process_variables_metadata_file
    from src.vector_db import load_csv_points_dedup, insert_in_db
    from src.embed_model import get_model
    from src.omop_graph_nx import OmopGraphNX
    from src.run import StudyMapper
    from src.data_model import EmbeddingType
    from src.utils import get_member_studies, canonical_var_key
    import main as pipeline
    assert settings.sparql_endpoint == os.environ["SPARQL_ENDPOINT"]

    changes = perturb_dictionaries(test, seed, dicts)
    changes.to_csv(out / "changes.csv", index=False)

    def publish(g):
        r = requests.post(f"{settings.sparql_endpoint}/store", data=g.serialize(format="trig").encode(),
                          headers={"Content-Type": "application/trig"}, timeout=600)
        r.raise_for_status()

    folders = sorted(p for p in dicts.iterdir() if p.is_dir())
    publish(generate_studies_kg(str(STUDIES)))
    for p in folders:
        eda = next((str(f) for f in p.glob("*.json") if f.name.lower().startswith("eda")), None)
        g, _ = process_variables_metadata_file(str(sorted(p.glob("*.csv"))[0]), cohort_name=p.name, eda_file_path=eda,
                                               study_metadata_graph_file_path=str(out / "studies_metadata.trig"))
        if g is None or isinstance(g, Exception):
            raise RuntimeError(f"knowledge graph failed for {p.name}: {g!r}")
        publish(g)

    pipeline.clear_all_caches()
    model, dim = get_model(MODEL)
    collection = f"robustness_{name}_{MODEL}".lower()
    client = QdrantClient(location=":memory:")
    client.create_collection(collection_name=collection,
                             vectors_config=qm.VectorParams(size=dim, distance=qm.Distance.COSINE),
                             hnsw_config=qm.HnswConfigDiff(m=32, ef_construct=200, full_scan_threshold=10000),
                             optimizers_config=qm.OptimizersConfigDiff(indexing_threshold=100))
    for p in folders:
        points = load_csv_points_dedup(str(sorted(p.glob("*.csv"))[0]), p.name.lower(), embedding_mode=EmbeddingType.EH.value)
        for i in range(0, len(points), 300):
            insert_in_db(client, model, points[i:i + 300], collection)

    # the paper runs queried only the annotated source variables
    wanted = set(pipeline.get_requested_variables(str(GT), SOURCE))

    class AnnotatedSourceMapper(StudyMapper):
        def _enrich_with_profiles(self, col, mapping_mode):
            if col.study == SOURCE:
                col.variables = [v for v in col.variables if canonical_var_key(v.name) in wanted]
                col._by_omop_id = col._by_name = None
                col._build_indexes()
            return StudyMapper._enrich_with_profiles(col, mapping_mode)

    omop_graph = OmopGraphNX(csv_file_path=settings.concepts_file_path, output_file=str(OMOP_GRAPH))
    members = {t: get_member_studies(t) for t in TARGETS}
    for mode in MODES:
        mapper = AnnotatedSourceMapper(vector_db=client, vector_collection=collection, embedding_model=model,
                                       omop_graph=None if mode == "NE" else omop_graph, mapping_mode=mode, llm_model=None)
        cdir = out / "candidates" / mode
        cdir.mkdir(parents=True, exist_ok=True)
        for t in TARGETS + [m for t in TARGETS for m in members[t]]:
            mapper.run_pipeline(src_study=SOURCE, tgt_study=t, mapping_mode=mode).to_csv(
                cdir / f"{SOURCE}_{t}_{MODEL}+no_llm_{mode}_full.csv", index=False)
        for parent, mem in members.items():
            if mem:
                pipeline.concatenate_member_csvs_to_parent(source_study=SOURCE, parent_study=parent, member_studies=mem,
                                                           output_dir=str(cdir), model_name=MODEL, mapping_mode=mode, llm="no_llm")

    metrics = score(out, changes)
    metrics.insert(0, "run", name)
    metrics.to_csv(out / "metrics.csv", index=False)
    print(f"{name}: done in {time.time() - t_start:.0f} s")
    return metrics


def score(out: Path, changes: pd.DataFrame) -> pd.DataFrame:
    """Per mode and target: annotated harmonizable pairs and missed pairs, split by which side
    of the pair was perturbed. Always keyed on the ORIGINAL dictionaries, so a perturbed
    label never changes how a pair is matched to the ground truth."""
    import evaluate_cross_study as ev
    from src.utils import canonical_var_key
    ev.STUDY_FOLDER_ALIASES["gissi-hf-outcomes"] = "gissi-hf"
    labels = ev.load_dictionaries(str(DICTS))
    done = changes[changes.applied.astype(bool)] if len(changes) else changes.reindex(columns=["study", "variablename"])
    perturbed = {}
    for folder, var in zip(done.study, done.variablename):
        key = study_key(folder)
        perturbed.setdefault("gissi-hf" if key == "gissi-hf_outcomes" else key, set()).add(canonical_var_key(var))

    def side(pairs, t):
        if pairs.empty:
            return pd.Series(dtype=str)
        x = pd.DataFrame({"k": list(zip(pairs.src_label_key, pairs.tgt_label_key)),
                          "s": pairs.src_var.map(canonical_var_key).isin(perturbed.get(SOURCE, set())).values,
                          "t": pairs.tgt_var.map(canonical_var_key).isin(perturbed.get(t, set())).values})
        x = x.groupby("k")[["s", "t"]].any()
        return x.apply(lambda r: "both" if r.s and r.t else "source" if r.s else "target" if r.t else "untouched", axis=1)

    rows = []
    for mode, label in MODES.items():
        for t in TARGETS:
            f = out / "candidates" / mode / f"{SOURCE}_{t}_{MODEL}+no_llm_{mode}_full.csv"
            pred = ev.load_predictions(str(f), labels[SOURCE], labels[t], source_study=SOURCE, target_study=t)
            gt = ev.load_ground_truth(str(GT), SOURCE, t, labels[SOURCE], labels[t])
            d = out / "evaluation" / mode
            d.mkdir(parents=True, exist_ok=True)
            res = ev.evaluate_predictions(gt, pred, str(d), f"{SOURCE}_{t}", SOURCE, t)
            pos = gt[gt["correct class"].astype(str).str.strip().str.lower().isin(ev.POSITIVE_GT_CLASSES)]
            n, m = side(pos, t).value_counts(), side(res["not_in_predictions"], t).value_counts()
            r = {"mode": label, "target": t, "pairs": res["n_positive_gt_pairs"], "missed": len(res["not_in_predictions"]),
                 "non_annotated": len(res["not_in_ground_truth"])}
            for s in ("source", "target", "both", "untouched"):
                r[f"pairs_{s}"], r[f"missed_{s}"] = int(n.get(s, 0)), int(m.get(s, 0))
            rows.append(r)
    return pd.DataFrame(rows)


# =========================================================================== table
def make_table(out_root: Path) -> pd.DataFrame:
    """Recall (%) on affected pairs per test and mode, from the seed means of affected and
    missed pairs; the baseline row uses all pairs."""
    runs = []
    for f in glob.glob(str(out_root / "*" / "metrics.csv")):
        m = pd.read_csv(f)
        test, _, seed = m.run[0].rpartition("_s")
        m["test"], m["seed"] = (test, int(seed)) if test else (m.run[0], 0)
        runs.append(m)
    if not runs:
        sys.exit(f"no finished runs in {out_root}")
    df = pd.concat(runs).groupby(["test", "seed", "mode"]).sum(numeric_only=True).reset_index()
    df["affected"] = df.pairs_source + df.pairs_target
    df["affected_missed"] = df.missed_source + df.missed_target
    seeds = df.groupby(["test", "mode"]).mean(numeric_only=True)

    rows, side_rows = [], []
    for test in ["baseline"] + LABEL_TESTS + CODE_TESTS:
        if test not in seeds.index.get_level_values(0):
            continue
        s = seeds.loc[test]
        n, miss = (s.pairs, s.missed) if test == "baseline" else (s.affected, s.affected_missed)
        rec = (100 * (1 - miss / n)).round(1)
        rows.append({"test": test, "perturbation": TESTS[test][0], "pairs": round(n["G"]),
                     "symbolic": rec["G"], "embedding": rec["E"], "combined": rec["G+E"]})
        if test != "baseline":
            for sd in ("source", "target"):
                side_rows.append({"test": test, "side": sd, "pairs": round(s[f"pairs_{sd}"]["G+E"], 1),
                                  **{MODES_INV[k]: round(100 * (1 - s[f"missed_{sd}"][k] / s[f"pairs_{sd}"][k]), 1)
                                     for k in ("G", "E", "G+E")}})
    table = pd.DataFrame(rows)
    table.to_csv(out_root / "table_robustness.csv", index=False)
    pd.DataFrame(side_rows).to_csv(out_root / "table_robustness_by_side.csv", index=False)
    (out_root / "table_robustness.tex").write_text(to_latex(table))
    print(table.to_string(index=False))
    print(f"\nwritten to {out_root}/table_robustness.csv, .tex and table_robustness_by_side.csv")
    return table


MODES_INV = {"G": "symbolic", "E": "embedding", "G+E": "combined"}


def to_latex(t: pd.DataFrame) -> str:
    def line(r, indent):
        return f"{indent}{r.perturbation} & {r.pairs} & {r.symbolic:.1f} & {r.embedding:.1f} & {r.combined:.1f} \\\\"
    by = {r.test: r for r in t.itertuples()}
    out = []
    if "baseline" in by:
        out += [line(by["baseline"], ""), "\\midrule"]
    for head, tests in (("Label", LABEL_TESTS), ("Concept code", CODE_TESTS)):
        out.append(f"\\multicolumn{{5}}{{@{{}}l}}{{\\textit{{{head}}}}} \\\\")
        out += [line(by[x], "\\quad\\quad " if "+" in x else "\\quad ") for x in tests if x in by]
    return "\n".join(out) + "\n"


# =========================================================================== command line
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--test", choices=list(TESTS), help="run one test (default: all tests, all seeds)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--table", action="store_true", help="only rebuild the table from finished runs")
    ap.add_argument("--code-dir", type=Path, default=REPO, help="checkout whose pipeline code is used")
    ap.add_argument("--out", type=Path, default=OUT)
    a = ap.parse_args()
    code_dir, out = a.code_dir.resolve(), a.out.resolve()
    out.mkdir(parents=True, exist_ok=True)

    if a.table:
        make_table(out)
    elif a.test:
        run(a.test, a.seed, code_dir, out)
    else:
        # one process per run: the pipeline keeps module-level caches between studies
        todo = [("baseline", 0)] + [(t, s) for s in SEEDS for t in LABEL_TESTS + CODE_TESTS]
        for test, seed in todo:
            name = test if test == "baseline" else f"{test}_s{seed}"
            if (out / name / "metrics.csv").exists():
                print(f"skip {name} (finished)")
                continue
            print(f"run {name} ...", flush=True)
            subprocess.run([sys.executable, "-m", "analysis.robustness", "--test", test, "--seed", str(seed),
                            "--code-dir", str(code_dir), "--out", str(out)], cwd=REPO, check=True)
        make_table(out)


if __name__ == "__main__":
    main()
