#!/usr/bin/env python3
"""
Search Diagnostics & Retrieval Comparator

Evaluates retrieval performance across query formulation strategies:
Natural Language, Direct Keyword, and Optimized Legal Query Expansion.
Dynamically synthesizes corpus-specific benchmark queries for user-supplied
procurement packages while preserving canonical benchmarks on synthetic_data.
"""

import os
import sys
import re
import math
import json
import argparse
from typing import Dict, Any, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from scripts.corpus_indexer import (
    configure_safe_stdio,
    load_corpus_documents,
    resolve_cli_data_dir,
)

_MD_STRIP_TABLE = str.maketrans("*_#`", "    ")
_QUOTED_PHRASE_RE = re.compile(r'"([^"]*)"')
_QUOTED_SPAN_RE = re.compile(r'"[^"]*"')
_STOP_OPERATORS = frozenset({"and", "or", "not"})
_STRATEGY_SPECS = (
    ("naive", "naive_query", "naive_score", "hit_naive"),
    ("ui_direct", "ui_query", "ui_score", "hit_ui"),
    ("optimized", "optimized_query", "opt_score", "hit_opt"),
)

BENCHMARK_QUERIES = [
    {
        "id": "Q1_UNSTATED_CRITERIA",
        "category": "Unstated Evaluation Criteria",
        "target_docs": ["technical_evaluation_report.md", "debriefing_letter.md"],
        "target_phrase": "on-premises physical datacenter hardware bridge",
        "naive_query": "Did the government use any unfair or unstated criteria against Apex?",
        "ui_query": "Apex Significant Weakness mainframe datacenter bridge",
        "optimized_query": "\"Significant Weakness\" \"mainframe\" \"datacenter\" Apex",
    },
    {
        "id": "Q2_MANDATORY_PERSONNEL",
        "category": "Key Personnel Minimum Qualifications",
        "target_docs": ["proposal_nexus_awardee.md", "technical_evaluation_report.md"],
        "target_phrase": "four (4) years of total it cloud",
        "naive_query": "What are the qualifications of the awardee key personnel?",
        "ui_query": "Nexus Johnathan Brooks Lead Cloud Solutions Architect experience",
        "optimized_query": "\"Johnathan Brooks\" \"Lead Cloud Solutions Architect\" experience",
    },
    {
        "id": "Q3_MANDATORY_SLA",
        "category": "Mandatory Availability SLA",
        "target_docs": ["proposal_nexus_awardee.md", "technical_evaluation_report.md"],
        "target_phrase": "monthly availability of 99.95%",
        "naive_query": "Did Nexus meet the technical SLA requirements?",
        "ui_query": "Nexus SLA uptime availability 99.95%",
        "optimized_query": "\"99.95%\" SLA uptime availability Nexus",
    },
    {
        "id": "Q4_PAST_PERFORMANCE_RELEVANCE",
        "category": "Past Performance Scope & Dollar Threshold",
        "target_docs": ["proposal_nexus_awardee.md", "technical_evaluation_report.md"],
        "target_phrase": "retail storefront portal",
        "naive_query": "How was past performance scored for both offerors?",
        "ui_query": "Nexus past performance Retail Storefront Portal 3,200,000 relevance",
        "optimized_query": "\"Retail Storefront Portal\" \"3,200,000\" relevance Nexus",
    },
    {
        "id": "Q5_TRADEOFF_RATIONALE",
        "category": "Source Selection Tradeoff",
        "target_docs": ["ssdd_source_selection_decision.md"],
        "target_phrase": "advantages in key personnel and past performance do not warrant",
        "naive_query": "Why did the SSA decide to pick Nexus over Apex?",
        "ui_query": "Source Selection Authority tradeoff price premium 12,300,000",
        "optimized_query": "\"Source Selection Authority\" \"tradeoff\" \"price premium\" Nexus",
    },
]


def clean_text(text: str) -> str:
    """Removes markdown syntax and standardizes whitespace for robust matching."""
    return " ".join(text.translate(_MD_STRIP_TABLE).split()).lower()


class LocalCorpusEngine:
    """Local BM25 & Keyword Engine to diagnose retrieval precision across query modes."""

    def __init__(
        self,
        data_dir: Optional[str] = None,
        file_paths: Optional[List[str]] = None,
        documents: Optional[Dict[str, str]] = None,
    ):
        self.data_dir = data_dir
        self.file_paths = file_paths or []
        self.documents: Dict[str, str] = {}
        self.clean_docs: Dict[str, str] = {}
        if documents is not None:
            for name, raw in documents.items():
                self.documents[name] = raw
                self.clean_docs[name] = clean_text(raw)
        else:
            self.load_corpus()

    def load_corpus(self) -> None:
        loaded = load_corpus_documents(self.data_dir, self.file_paths)
        self.documents = dict(loaded)
        self.clean_docs = {name: clean_text(raw) for name, raw in loaded.items()}

    def search(self, query: str, top_k: int = 3) -> List[Tuple[str, float, str]]:
        """Performs lexical, exact phrase, and token-match scoring."""
        if top_k <= 0:
            return []
        query_lower = query.lower()
        results = []

        exact_phrases = [p.strip() for p in _QUOTED_PHRASE_RE.findall(query_lower) if p.strip()]
        unquoted = _QUOTED_SPAN_RE.sub(" ", query_lower)
        tokens: List[str] = []
        for raw_tok in unquoted.split():
            cleaned = raw_tok.strip("(),'")
            if len(cleaned) > 2 and cleaned not in _STOP_OPERATORS:
                tokens.append(cleaned)

        for doc_name, doc_clean in self.clean_docs.items():
            score = 0.0
            for phrase in exact_phrases:
                count = doc_clean.count(phrase)
                if count > 0:
                    score += 20.0 + (5.0 * count)
            for token in tokens:
                count = doc_clean.count(token)
                if count > 0:
                    score += 1.0 + math.log(count + 1)
            if score > 0:
                results.append((doc_name, round(score, 2), self.documents[doc_name][:150]))

        results.sort(key=lambda x: x[1], reverse=True)
        return results[:top_k]


def build_dynamic_queries(engine: LocalCorpusEngine) -> List[Dict[str, Any]]:
    """Synthesizes corpus-specific retrieval queries when running on custom user documents."""
    if not engine.documents:
        return []

    canonical_targets_present = all(
        any(t in engine.documents for t in q["target_docs"]) for q in BENCHMARK_QUERIES
    )
    if canonical_targets_present:
        return BENCHMARK_QUERIES

    queries: List[Dict[str, Any]] = []
    for idx, (doc_name, clean_body) in enumerate(engine.clean_docs.items(), start=1):
        phrase_m = (
            re.search(r"(significant weakness[^\n.]{8,45})", clean_body)
            or re.search(r"(minimum of [a-z0-9 ()]{4,35})", clean_body)
            or re.search(r"(shall [a-z0-9 ]{10,45})", clean_body)
            or re.search(r"([a-z0-9]{4,}\s+[a-z0-9]{4,}\s+[a-z0-9]{4,}\s+[a-z0-9]{4,})", clean_body)
        )
        if not phrase_m:
            continue
        target_phrase = phrase_m.group(1).strip()
        words = [w for w in target_phrase.split() if len(w) > 3]
        key_a = words[0] if words else "evaluation"
        key_b = words[-1] if len(words) > 1 else "proposal"
        stem = os.path.splitext(os.path.basename(doc_name))[0].upper()
        slug = re.sub(r"[^A-Z0-9]", "_", stem)[:18]
        queries.append({
            "id": f"Q{idx}_{slug}",
            "category": f"Corpus Evidence ({doc_name})",
            "target_docs": [doc_name],
            "target_phrase": target_phrase,
            "naive_query": "Did the contracting agency act improperly or unfairly in this procurement?",
            "ui_query": f"{key_a} {key_b} {' '.join(words[1:3])}".strip(),
            "optimized_query": f"\"{target_phrase[:32].strip()}\" {key_a} {key_b}",
        })
        if len(queries) >= 5:
            break
    return queries


def evaluate_diagnostics(engine: LocalCorpusEngine, top_k: int = 2) -> Dict[str, Any]:
    """Evaluates Naive, Direct Keyword, and Optimized retrieval symmetrically at top_k."""
    active_queries = build_dynamic_queries(engine)
    total = len(active_queries)
    results: Dict[str, Any] = {
        "naive": {"hits": 0, "total": total, "accuracy": 0.0},
        "ui_direct": {"hits": 0, "total": total, "accuracy": 0.0},
        "optimized": {"hits": 0, "total": total, "accuracy": 0.0},
        "details": [],
    }
    if total == 0:
        return results

    for q in active_queries:
        target_docs = q["target_docs"]
        target_phrase = clean_text(q["target_phrase"])
        detail: Dict[str, Any] = {
            "query_id": q["id"],
            "category": q["category"],
            "target_docs": target_docs,
            "naive_query": q["naive_query"],
            "ui_query": q["ui_query"],
            "optimized_query": q["optimized_query"],
        }
        for mode_key, query_key, score_key, hit_key in _STRATEGY_SPECS:
            matches = engine.search(q[query_key], top_k=top_k)
            is_hit = any(r[0] in target_docs and target_phrase in engine.clean_docs.get(r[0], "") for r in matches)
            if is_hit:
                results[mode_key]["hits"] += 1
            detail[score_key] = matches[0][1] if matches else 0.0
            detail[hit_key] = is_hit
        results["details"].append(detail)

    for mode_key, _, _, _ in _STRATEGY_SPECS:
        results[mode_key]["accuracy"] = round((results[mode_key]["hits"] / total) * 100, 1)

    return results


def run_diagnostics(
    data_dir: Optional[str],
    file_paths: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Runs comparative retrieval benchmarks across Naive, Keyword, and Optimized queries."""
    engine = LocalCorpusEngine(data_dir=data_dir, file_paths=file_paths)
    return evaluate_diagnostics(engine)


def print_diagnostic_report(results: Dict[str, Any]) -> None:
    print("=" * 80)
    print("SEARCH DIAGNOSTICS & RETRIEVAL COMPARISON REPORT")
    print("=" * 80)
    print(f"{'Query ID':<26} | {'Category':<28} | {'Naive':<11} | {'Keyword':<11} | {'Optimized'}")
    print("-" * 90)

    for item in results["details"]:
        n_str = "PASS [HIT]" if item["hit_naive"] else "FAIL [MISS]"
        u_str = "PASS [HIT]" if item["hit_ui"] else "FAIL [MISS]"
        o_str = "PASS [HIT]" if item["hit_opt"] else "FAIL [MISS]"
        print(f"{item['query_id']:<26} | {item['category'][:28]:<28} | {n_str:<11} | {u_str:<11} | {o_str}")

    print("-" * 90)
    print(f"1. Natural Language Query Accuracy:   {results['naive']['accuracy']:.1f}% ({results['naive']['hits']}/{results['naive']['total']})")
    print(f"2. Direct Keyword Query Accuracy:     {results['ui_direct']['accuracy']:.1f}% ({results['ui_direct']['hits']}/{results['ui_direct']['total']})")
    print(f"3. Optimized Legal Query Accuracy:    {results['optimized']['accuracy']:.1f}% ({results['optimized']['hits']}/{results['optimized']['total']})")
    print("=" * 80)


def main() -> None:
    configure_safe_stdio()
    parser = argparse.ArgumentParser(description="Search Diagnostics & Accuracy Comparator")
    parser.add_argument("--data", default=None, help="Path to procurement dataset directory (default: synthetic_data)")
    parser.add_argument("--files", nargs="*", default=[], help="Additional explicit files")
    parser.add_argument("--json", action="store_true", help="Output results in JSON format")

    args = parser.parse_args()
    try:
        target_dir = resolve_cli_data_dir(args.data, args.files)
    except ValueError as exc:
        parser.error(str(exc))

    results = run_diagnostics(target_dir, args.files)

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        print_diagnostic_report(results)


if __name__ == "__main__":
    main()
