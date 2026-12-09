"""
SSSOM export of a cross-study mapping CSV (the *_full.csv written by main.py).

One SSSOM/TSV and one SSSOM/RDF (Turtle) file per study pair, written next to
the CSV. Subjects and objects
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

import hashlib
import json
import sys
from datetime import date
from pathlib import Path

import pandas as pd
from rdflib import BNode, Graph, Literal, Namespace, URIRef
from rdflib.namespace import DCTERMS, OWL, RDF, RDFS, XSD

from .utils import get_var_uri, normalize_text

CMEO = "https://w3id.org/CMEO/"
TOOL = "CohortVarMatcher"
TOOL_VERSION = "0.1.0"
LICENSE_UNSPECIFIED = "https://w3id.org/sssom/license/unspecified"
SSSOM = Namespace("https://w3id.org/sssom/")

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
    # input variables of a derived (computed) side, for that row's visit
    ("subject_derivation_inputs", None, CMEO + "subject_derivation_inputs"),
    ("object_derivation_inputs", None, CMEO + "object_derivation_inputs"),
]

# extension slots whose values are CURIEs ('|'-separated), written as IRIs in RDF
IRI_SLOTS = {"matching_step", "concept_relation",
             "subject_derivation_inputs", "object_derivation_inputs"}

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


def _input_curies(study: str, names) -> str:
    """'|'-joined variable names -> '|'-joined CURIEs of those variables."""
    return "|".join(_curie(study, n) for n in _clean(names).split("|") if n)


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
        out["subject_derivation_inputs"] = _input_curies(source_study, row.get("source_derivation_inputs"))
        out["object_derivation_inputs"] = _input_curies(target_study, row.get("target_derivation_inputs"))
        rows.append(out)
    out_df = pd.DataFrame(rows, columns=COLUMNS).fillna("")
    if not out_df.empty:
        out_df["mapping_cardinality"] = _cardinality(out_df)
    return out_df


def _prefixes(studies: list[str]) -> dict[str, str]:
    prefixes = {
        "cmeo": CMEO,
        "semapv": "https://w3id.org/semapv/vocab/",
        "skos": "http://www.w3.org/2004/02/skos/core#",
    }
    prefixes.update({normalize_text(s): f"{CMEO}{normalize_text(s)}/" for s in studies})
    return prefixes


def _metadata(mapping_set_id: str, prefixes: dict[str, str]) -> str:
    lines = [
        f"mapping_set_id: {mapping_set_id}",
        f"license: {LICENSE_UNSPECIFIED}",
        f"mapping_tool: {TOOL}",
        f"mapping_tool_version: {TOOL_VERSION}",
        f"mapping_date: {date.today().isoformat()}",
        "curie_map:",
    ]
    lines += [f"  {k}: {v}" for k, v in prefixes.items()]
    lines.append("extension_definitions:")
    for slot, _, prop in EXTENSIONS:
        lines += [f"  - slot_name: {slot}", f"    property: {prop}"]
    return "".join(f"#{line}\n" for line in lines)


def to_rdf(sssom: pd.DataFrame, mapping_set_id: str, prefixes: dict[str, str]) -> Graph:
    """SSSOM/RDF in the shape sssom-py writes, plus what it drops.

    Each mapping is an owl:Axiom record (annotatedSource/Property/Target) with a
    stable IRI and its extension values. Positive mappings also get the direct
    triple subject-predicate-object; negated ones never do.
    """
    g = Graph()
    for k, v in {**prefixes, "sssom": str(SSSOM), "owl": str(OWL), "dcterms": str(DCTERMS)}.items():
        g.bind(k, v)

    def iri(curie: str) -> URIRef:
        prefix, _, local = curie.partition(":")
        return URIRef(prefixes[prefix] + local) if prefix in prefixes else URIRef(curie)

    mset = URIRef(mapping_set_id)
    g.add((mset, RDF.type, SSSOM.MappingSet))
    g.add((mset, DCTERMS.license, URIRef(LICENSE_UNSPECIFIED)))
    g.add((mset, DCTERMS.created, Literal(date.today().isoformat(), datatype=XSD.date)))
    g.add((mset, SSSOM.mapping_tool, Literal(TOOL)))
    g.add((mset, SSSOM.mapping_tool_version, Literal(TOOL_VERSION)))
    for slot, _, prop in EXTENSIONS:
        ext = BNode()
        g.add((mset, SSSOM.extension_definitions, ext))
        g.add((ext, RDF.type, SSSOM.ExtensionDefinition))
        g.add((ext, SSSOM.slot_name, Literal(slot)))
        g.add((ext, SSSOM.property, URIRef(prop)))

    seen: dict[str, int] = {}
    for row in sssom.to_dict(orient="records"):
        subj, pred, obj = iri(row["subject_id"]), iri(row["predicate_id"]), iri(row["object_id"])
        key = hashlib.sha1(f"{subj}|{pred}|{obj}".encode()).hexdigest()[:16]
        seen[key] = seen.get(key, 0) + 1
        rec = URIRef(f"{mapping_set_id}/mapping/{key}" + (f"_{seen[key]}" if seen[key] > 1 else ""))
        g.add((mset, SSSOM.mappings, rec))
        g.add((rec, RDF.type, OWL.Axiom))
        g.add((rec, OWL.annotatedSource, subj))
        g.add((rec, OWL.annotatedProperty, pred))
        g.add((rec, OWL.annotatedTarget, obj))
        if row["predicate_modifier"] == "Not":
            g.add((rec, SSSOM.predicate_modifier, SSSOM.NegatedPredicate))
        else:
            g.add((subj, pred, obj))
        g.add((rec, SSSOM.mapping_justification, iri(row["mapping_justification"])))
        g.add((rec, SSSOM.subject_source, iri(row["subject_source"])))
        g.add((rec, SSSOM.object_source, iri(row["object_source"])))
        for slot in ("subject_label", "object_label", "similarity_measure", "mapping_cardinality"):
            if row[slot]:
                g.add((rec, SSSOM[slot], Literal(row[slot])))
        if row["similarity_score"]:
            g.add((rec, SSSOM.similarity_score, Literal(float(row["similarity_score"]), datatype=XSD.double)))
        if row["comment"]:
            g.add((rec, RDFS.comment, Literal(row["comment"])))
        for slot, _, prop in EXTENSIONS:
            value = row[slot]
            if not value:
                continue
            if slot in IRI_SLOTS:
                for part in value.split("|"):
                    g.add((rec, URIRef(prop), iri(part)))
            else:
                g.add((rec, URIRef(prop), Literal(value)))
    return g


def write_sssom(csv_path: str | Path, source_study: str, target_study: str) -> Path | None:
    """Write <csv stem minus _full>.sssom.tsv and .sssom.ttl next to the CSV; return the TSV path."""
    csv_path = Path(csv_path)
    df = pd.read_csv(csv_path)
    sssom = to_sssom(df, source_study, target_study)
    if sssom.empty:
        return None
    studies = [source_study] + sorted(
        {_clean(s) for s in df.get("member_study", pd.Series([target_study]))} - {""} or {target_study}
    )
    prefixes = _prefixes(studies)
    stem = csv_path.stem.removesuffix("_full")
    mapping_set_id = f"{CMEO}mapping_set/{stem}"
    out = csv_path.with_name(f"{stem}.sssom.tsv")
    with open(out, "w", encoding="utf-8") as f:
        f.write(_metadata(mapping_set_id, prefixes))
        sssom.to_csv(f, sep="\t", index=False)
    to_rdf(sssom, mapping_set_id, prefixes).serialize(out.with_suffix(".ttl"), format="turtle")
    return out


if __name__ == "__main__":
    for path in sys.argv[1:]:
        src, tgt = Path(path).name.split("_")[:2]
        print(write_sssom(path, src, tgt))
