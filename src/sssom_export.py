"""
SSSOM export of a cross-study mapping CSV (the *_full.csv written by main.py).

One SSSOM/TSV file per study pair, written next to the CSV. Subjects and objects
are the data-element IRIs of the cohort graphs (utils.get_var_uri).

predicate_id is the variable-level harmonization class, not the OMOP concept
relation:
    Identical Match   -> cmeo:identicalMatch   (sub-property of semapv:isomorphicMatch)
    Compatible Match  -> cmeo:compatibleMatch  (sub-property of semapv:nonIsomorphicMatch)
    Partial Match     -> cmeo:partialMatch     (sub-property of semapv:nonIsomorphicMatch)
    Not Applicable    -> cmeo:harmonizableWith with predicate_modifier Not
All three cmeo:*Match properties are also sub-properties of cmeo:harmonizableWith,
itself a sub-property of skos:mappingRelation.

Every row is justified by semapv:CompositeMatching. The components that produced
the row (bounded path, similarity threshold, LLM) go in the matching_step
extension slot, the OMOP concept relation in concept_relation.

Run on existing outputs without rerunning the pipeline:
    python -m src.sssom_export data/output/cross_mapping/.../*_full.csv
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pandas as pd

from .utils import get_var_uri, normalize_text

CMEO = "https://w3id.org/CMEO/"
TOOL = "CohortVarMatcher"
TOOL_VERSION = "0.1.0"
LICENSE_UNSPECIFIED = "https://w3id.org/sssom/license/unspecified"

# KG-local IRIs until the terms get CMEO_ ids.
PREDICATE = {
    "identical match": "cmeo:identicalMatch",
    "compatible match": "cmeo:compatibleMatch",
    "partial match": "cmeo:partialMatch",
}
NOT_HARMONIZABLE = "cmeo:harmonizableWith"

STEP_PATH = "semapv:BoundedPathMatching"
STEP_SIMILARITY = "semapv:SemanticSimilarityThresholdMatching"
STEP_LLM = "semapv:LLMBasedMatching"

CONCEPT_RELATION = {
    "symbolic:exactmatch": "skos:exactMatch",
    "symbolic:closematch": "skos:closeMatch",
    "symbolic:broadmatch": "skos:broadMatch",
    "symbolic:narrowmatch": "skos:narrowMatch",
}

# (slot name, CSV column or None when computed, property IRI)
EXTENSIONS = [
    ("matching_step", None, CMEO + "matching_step"),
    ("concept_relation", None, CMEO + "concept_relation"),
    ("subject_visit", "source_visit", CMEO + "subject_visit"),
    ("object_visit", "target_visit", CMEO + "object_visit"),
    ("transformation_type", "transformation_type", CMEO + "transformation_type"),
    ("transformation_rule", "transformation_rule", CMEO + "transformation_rule"),
    ("harmonized_variable", "harmonized_variable", CMEO + "harmonized_variable"),
]

COLUMNS = [
    "subject_id", "subject_label", "predicate_id", "predicate_modifier",
    "object_id", "object_label", "mapping_justification",
    "subject_source", "object_source", "mapping_cardinality",
    "similarity_score", "similarity_measure", "comment",
] + [slot for slot, _, _ in EXTENSIONS]


def _clean(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip()
    return "" if text.lower() == "nan" else " ".join(text.split())


def _curie(study: str, var: str) -> str:
    """CURIE that expands to utils.get_var_uri(study, var)."""
    iri = str(get_var_uri(study, var))
    return f"{normalize_text(study)}:{iri[len(CMEO) + len(normalize_text(study)) + 1:]}"


def _description(raw) -> str:
    text = _clean(raw)
    if text.startswith("{"):
        try:
            return _clean(json.loads(text).get("description", ""))
        except (json.JSONDecodeError, AttributeError):
            return text
    return text


def _steps(row) -> str:
    relation = _clean(row.get("mapping_relation")).lower()
    steps = [STEP_PATH if relation.startswith("symbolic:") else STEP_SIMILARITY]
    if _clean(row.get("llm_status")).lower() == "ok":
        steps.append(STEP_LLM)
    return "|".join(steps)


def _cardinality(df: pd.DataFrame) -> pd.Series:
    """SSSOM cardinality over the positive mappings; negated rows stay blank."""
    positive = df["predicate_modifier"] == ""
    pos = df[positive]
    n_obj = pos.groupby("subject_id")["object_id"].transform("nunique")
    n_sub = pos.groupby("object_id")["subject_id"].transform("nunique")
    card = pd.Series("", index=df.index)
    card[positive] = [
        f"{'1' if s == 1 else 'n'}:{'1' if o == 1 else 'n'}" for s, o in zip(n_sub, n_obj)
    ]
    return card


def to_sssom(df: pd.DataFrame, source_study: str, default_target: str) -> pd.DataFrame:
    rows = []
    for row in df.to_dict(orient="records"):
        status = _clean(row.get("harmonization_status")).lower()
        target_study = _clean(row.get("member_study")) or default_target
        if status in PREDICATE:
            predicate, modifier = PREDICATE[status], ""
        elif status == "not applicable":
            predicate, modifier = NOT_HARMONIZABLE, "Not"
        else:
            continue  # unclassified rows are not mappings
        neural = not _clean(row.get("mapping_relation")).lower().startswith("symbolic:")
        out = {
            "subject_id": _curie(source_study, row["source"]),
            "subject_label": _clean(row.get("source_label")),
            "predicate_id": predicate,
            "predicate_modifier": modifier,
            "object_id": _curie(target_study, row["target"]),
            "object_label": _clean(row.get("target_label")),
            "mapping_justification": "semapv:CompositeMatching",
            "subject_source": f"cmeo:{normalize_text(source_study)}",
            "object_source": f"cmeo:{normalize_text(target_study)}",
            # symbolic rows carry a fixed path score, not a similarity
            "similarity_score": _clean(row.get("sim_score")) if neural else "",
            "similarity_measure": "cosine similarity" if neural else "",
            "comment": _description(row.get("Mapping Description")),
            "matching_step": _steps(row),
            "concept_relation": CONCEPT_RELATION.get(_clean(row.get("mapping_relation")).lower(), ""),
        }
        for slot, column, _ in EXTENSIONS:
            if column:
                out[slot] = _clean(row.get(column))
        rows.append(out)
    out_df = pd.DataFrame(rows, columns=COLUMNS).fillna("")
    if not out_df.empty:
        out_df["mapping_cardinality"] = _cardinality(out_df)
    return out_df


def _metadata(mapping_set_id: str, studies: list[str]) -> str:
    lines = [
        f"mapping_set_id: {mapping_set_id}",
        f"license: {LICENSE_UNSPECIFIED}",
        f"mapping_tool: {TOOL}",
        f"mapping_tool_version: {TOOL_VERSION}",
        f"mapping_date: {date.today().isoformat()}",
        "curie_map:",
        f"  cmeo: {CMEO}",
        "  semapv: https://w3id.org/semapv/vocab/",
        "  skos: http://www.w3.org/2004/02/skos/core#",
    ]
    lines += [f"  {normalize_text(s)}: {CMEO}{normalize_text(s)}/" for s in studies]
    lines.append("extension_definitions:")
    for slot, _, prop in EXTENSIONS:
        lines += [f"  - slot_name: {slot}", f"    property: {prop}"]
    return "".join(f"#{line}\n" for line in lines)


def write_sssom(csv_path: str | Path, source_study: str, target_study: str) -> Path | None:
    """Write <csv stem minus _full>.sssom.tsv next to the CSV; return its path."""
    csv_path = Path(csv_path)
    df = pd.read_csv(csv_path)
    sssom = to_sssom(df, source_study, target_study)
    if sssom.empty:
        return None
    studies = [source_study] + sorted(
        {_clean(s) for s in df.get("member_study", pd.Series([target_study]))} - {""} or {target_study}
    )
    stem = csv_path.stem.removesuffix("_full")
    out = csv_path.with_name(f"{stem}.sssom.tsv")
    with open(out, "w", encoding="utf-8") as f:
        f.write(_metadata(f"{CMEO}mapping_set/{stem}", studies))
        sssom.to_csv(f, sep="\t", index=False)
    return out


if __name__ == "__main__":
    for path in sys.argv[1:]:
        src, tgt = Path(path).name.split("_")[:2]
        print(write_sssom(path, src, tgt))
