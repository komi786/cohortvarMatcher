"""Calibrate tau / alpha for OEH retrieval on the external clinVar_OE pairs, through
the production code path: dictionary CSV -> load_csv_points_dedup -> insert_in_db
(Qdrant, named "text" + "parts" vectors) -> search_in_db -> adaptive_retrieval.

Two retrievers on the same collection:
  maxsim : search_in_db(query_parts=...)  (symmetric MaxSim over stored part vectors)
  concat : search_in_db(query_text=...)   (single "text" vector, Qdrant cosine search)

clinVar_OE has labels and concept names but no OMOP ids, so each distinct concept
name gets one synthetic id: the post-cut-off dedup by OMOP id then works as in
production. Each pair is queried against its own target study; the pool is every
target variable of that study listed in clinVar_OE (positives and not-applicable).

Writes data/output/sensitivity_results/maxsim_calibration_{grid,scores}.csv.
Usage: python -m analysis.retriever.maxsim_calibration [--qdrant localhost]
"""
import argparse
import functools
import os
import sys

import numpy as np
import pandas as pd

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)
from src import vector_db as vdb  # noqa: E402
from src.data_model import EmbeddingType, MappingType  # noqa: E402
from src.vector_db import (clean_label_for_embedding, embedding_parts, embedding_text,  # noqa: E402
                           load_csv_points_dedup, insert_in_db, load_vectordb, search_in_db)

PAIRS = os.path.join(REPO, "data/threshold_analysis/clinVar_OE.csv")
OUT = os.path.join(REPO, "data/output/sensitivity_results")
WORK = os.path.join(OUT, "maxsim_calibration_dicts")
COLLECTION = "calib_clinvar_oe_biolord_eh"          # never the production collection
TAUS = np.round(np.arange(0.30, 0.701, 0.05), 2)
ALPHAS = [0.0, 0.70, 0.75, 0.80, 0.85]


def concept_ids(d: pd.DataFrame) -> dict:
    names = sorted({c.strip().strip('"').lower() for c in pd.concat([d.source_concept_name, d.target_concept_name]) if c.strip()})
    return {n: 9_000_000 + i for i, n in enumerate(names)}


def write_dictionaries(d: pd.DataFrame, ids: dict) -> dict:
    """One dictionary CSV per target study, in the column layout load_csv_points_dedup reads."""
    os.makedirs(WORK, exist_ok=True)
    paths = {}
    for study, g in d.groupby("target_study"):
        t = g.drop_duplicates("target_var_name")
        rows = pd.DataFrame({
            "variable name": t.target_var_name,
            "variable label": t.target_var_label,
            "variable concept name": t.target_concept_name,
            "variable omop id": [ids.get(c.strip().strip('"').lower(), "") for c in t.target_concept_name],
            "additional context concept name": "",
            "additional context omop id": "",
            "categorical": "",
        })
        paths[study] = os.path.join(WORK, f"{study}.csv")
        rows.to_csv(paths[study], index=False)
    return paths


def query_parts(label: str, concept: str):
    """As NeuroSymbolicMatcher._vector_parts / _vector_query in OEH mode (no context in clinVar_OE)."""
    lab = clean_label_for_embedding(label)
    con = concept if concept.strip() else None
    return embedding_parts([lab, con]), embedding_text([lab, con])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--qdrant", default="localhost")
    args = ap.parse_args()

    d = pd.read_csv(PAIRS, dtype=str, keep_default_na=False)
    d["pos"] = d.class_label.str.strip().str.lower() != "not applicable"
    ids = concept_ids(d)
    paths = write_dictionaries(d, ids)

    vectordb, model = load_vectordb(collection_name=COLLECTION, vectordb_path=args.qdrant,
                                    recreate=True, model_name="biolord")
    for study, p in paths.items():
        insert_in_db(vectordb, model, load_csv_points_dedup(p, study, embedding_mode=EmbeddingType.EH.value), COLLECTION)
    n = vectordb.count(COLLECTION).count
    assert n > 0 and vdb._has_parts(vectordb, COLLECTION), "calibration collection is empty or has no parts vector"

    pos = d[d.pos].copy()
    pos["gold"] = [ids.get(c.strip().strip('"').lower()) for c in pos.target_concept_name]
    orig_cutoff = vdb.adaptive_retrieval
    rows = []
    for alpha in ALPHAS:
        vdb.adaptive_retrieval = functools.partial(orig_cutoff, alpha=alpha)   # search_in_db looks it up at call time
        for tau in TAUS:
            for method in ("maxsim", "concat"):
                for _, r in pos.iterrows():
                    parts, text = query_parts(r.source_var_label, r.source_concept_name)
                    hits = search_in_db(vectordb, model, text, target_study=[r.target_study],
                                        collection_name=COLLECTION, mapping_mode=MappingType.OEH.value,
                                        min_threshold=float(tau), with_names=True,
                                        query_parts=parts if method == "maxsim" else None)
                    keys = [h[0] for h in hits]
                    rows.append(dict(method=method, alpha=alpha, tau=tau, source=r.source_var_name,
                                     target_study=r.target_study, target=r.target_var_name,
                                     kept=r.gold in keys, cands=len(hits)))
    vdb.adaptive_retrieval = orig_cutoff
    R = pd.DataFrame(rows)

    grid = (R.groupby(["method", "alpha", "tau"])
              .apply(lambda x: pd.Series({
                  "pair_ret": 100 * x.kept.mean(),
                  "src_ret": 100 * x.groupby("source").kept.max().mean(),
                  "cands": x.drop_duplicates(["source", "target_study"]).cands.mean()}))
              .reset_index())
    os.makedirs(OUT, exist_ok=True)
    grid.to_csv(os.path.join(OUT, "maxsim_calibration_grid.csv"), index=False)

    # Raw MaxSim scores straight from Qdrant-stored vectors, for checking against an offline recomputation.
    sc = []
    for _, r in pos.iterrows():
        parts, _ = query_parts(r.source_var_label, r.source_concept_name)
        for h in vdb._maxsim_search(vectordb, model, parts, [r.target_study], COLLECTION, limit=1000, min_threshold=-1):
            sc.append(dict(source=r.source_var_name, target_study=r.target_study,
                           point=h.payload.get("variable_names"), score=h.score))
    pd.DataFrame(sc).drop_duplicates().to_csv(os.path.join(OUT, "maxsim_calibration_scores.csv"), index=False)

    print(f"{len(pos)} positive pairs, {pos.source_var_name.nunique()} sources, "
          f"pools: {{{', '.join(f'{s}: {(d.target_study == s).sum()} rows' for s in paths)}}}")
    for alpha in ALPHAS:
        g = grid[grid.alpha == alpha]
        t = g.pivot(index="tau", columns="method", values=["src_ret", "pair_ret", "cands"]).round(2)
        print(f"\nalpha = {alpha}\n{t.to_string()}")


if __name__ == "__main__":
    main()
