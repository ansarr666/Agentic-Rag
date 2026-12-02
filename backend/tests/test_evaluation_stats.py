"""Unit tests for statistical significance tests, benchmark loader, and multi-judge calibration."""

import csv
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from evaluation.ablation_study import run_ablation_study
from evaluation.benchmark_loader import convert_hotpotqa_rows
from evaluation.judge_calibration import build_calibration_suite, run_judge_calibration
from evaluation.statistics import (
    cohens_kappa,
    mcnemar_test,
    paired_bootstrap_ci,
    paired_bootstrap_delta,
)


def test_paired_bootstrap_ci_and_delta():
    ci = paired_bootstrap_ci([0.2, 0.4, 0.6, 0.8, 1.0], n_resamples=500, seed=7)
    assert ci["mean"] == pytest.approx(0.6, abs=1e-4)
    assert ci["ci_low"] <= ci["mean"] <= ci["ci_high"]

    base = [0.0, 0.2, 0.1, 0.3, 0.0, 0.2, 0.1, 0.2, 0.0, 0.1] * 2
    treat = [0.8, 0.9, 0.7, 1.0, 0.8, 0.9, 0.7, 0.9, 0.8, 0.9] * 2
    sig = paired_bootstrap_delta(base, treat, n_resamples=500, seed=7)
    assert sig["delta_mean"] > 0.5
    assert sig["p_value"] < 0.05
    assert sig["significant_95"] is True

    same = paired_bootstrap_delta(base, base, n_resamples=200)
    assert same["delta_mean"] == 0.0
    assert same["p_value"] == 1.0
    assert same["significant_95"] is False


def test_mcnemar_exact_discordant_pairs():
    base = [True, False, False, False, False, False, False, False, False, False]
    treat = [True, True, True, True, True, True, True, True, True, False]
    res = mcnemar_test(base, treat)
    assert res["only_baseline"] == 0
    assert res["only_treatment"] == 8
    assert res["p_value"] < 0.01
    assert res["significant_95"] is True

    identical = mcnemar_test(base, base)
    assert identical["discordant"] == 0
    assert identical["p_value"] == 1.0


def test_cohens_kappa_variants():
    perfect = cohens_kappa([True, False, True, False], [True, False, True, False])
    assert perfect["kappa"] == 1.0
    assert perfect["agreement"] == 1.0

    mixed = cohens_kappa(
        [True, True, True, False, False, False, True, False],
        [True, True, False, False, False, True, True, False],
    )
    assert 0.2 < mixed["kappa"] < 0.9
    assert mixed["agreement"] == pytest.approx(0.75)

    # Degenerate uniform labels should return 1.0 without division by zero
    uniform = cohens_kappa([True, True, True], [True, True, True])
    assert uniform["kappa"] == 1.0


def test_convert_hotpotqa_rows_multi_doc_schema():
    raw_rows = [
        {
            "id": "hp_1",
            "question": "Were Scott Derrickson and Ed Wood of the same nationality?",
            "answer": "yes",
            "type": "comparison",
            "level": "hard",
            "supporting_facts": {"title": ["Scott Derrickson", "Ed Wood"], "sent_id": [0, 0]},
            "context": {
                "title": ["Scott Derrickson", "Ed Wood", "Unrelated Distractor"],
                "sentences": [
                    ["Scott Derrickson is an American film director."],
                    ["Ed Wood was an American filmmaker and actor."],
                    ["Paris is the capital of France."],
                ],
            },
        }
    ]
    corpus = convert_hotpotqa_rows(raw_rows, max_queries=5)
    assert len(corpus["documents"]) == 3
    assert len(corpus["queries"]) == 1
    q = corpus["queries"][0]
    assert len(q["ground_truth_docs"]) == 2
    assert "yes" not in [c.lower() for c in q["expected_concepts"]]
    assert any("American" in c for c in q["expected_concepts"])


def test_ablation_study_multi_doc_significance(tmp_path):
    corpus_path = tmp_path / "mini_multi.json"
    corpus_path.write_text(json.dumps({
        "documents": [
            {"doc_id": "d1", "content": "Alpha protocol requires AES-256 encryption and rotating keys weekly."},
            {"doc_id": "d2", "content": "Beta gateway enforces mutual TLS 1.3 across all internal microservices."},
            {"doc_id": "d3", "content": "Gamma cafeteria serves espresso and sandwiches daily."},
        ],
        "queries": [
            {
                "id": "q1",
                "query": "Which encryption and TLS protocols protect Alpha and Beta?",
                "ground_truth_docs": ["d1", "d2"],
                "expected_concepts": ["AES-256", "TLS 1.3"],
            },
            {
                "id": "q2",
                "query": "How often are Alpha protocol keys rotated?",
                "ground_truth_doc": "d1",
                "expected_concepts": ["weekly"],
            },
        ],
    }), encoding="utf-8")

    out_path = tmp_path / "report.json"
    samples_path = tmp_path / "samples.json"
    report = run_ablation_study(
        dataset_path=corpus_path,
        output_path=out_path,
        lightweight=True,
        n_bootstrap=100,
        export_samples_path=samples_path,
    )
    assert "confidence_intervals" in report
    assert "significance_tests" in report
    assert "full_ccr_pipeline_vs_dense_only" in report["significance_tests"]
    assert "mrr_delta" in report["significance_tests"]["full_ccr_pipeline_vs_dense_only"]
    assert samples_path.exists()
    assert len(json.loads(samples_path.read_text(encoding="utf-8"))) == 4


def test_judge_calibration_kappa_and_human_labels(tmp_path):
    suite = build_calibration_suite(samples_path=None)

    fake_llm = MagicMock()
    fake_llm.provider = "mock_judge"

    def _mock_structured(prompt, json_schema=None, timeout=6.0):
        lower = prompt.lower()
        faithful = not any(w in lower for w in ("toronto", "3 business days", "s3 glacier", "directly to public prospects"))
        return {"claims": [{"claim": "Summary claim", "verdict": "supported" if faithful else "contradicted"}]}

    fake_llm.generate_structured.side_effect = _mock_structured

    human_csv = tmp_path / "human.csv"
    with open(human_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["sample_id", "human_faithful"])
        for s in suite:
            writer.writerow([s["sample_id"], 1 if s["gold_faithful"] else 0])

    report = run_judge_calibration(
        samples=suite,
        human_labels_csv=human_csv,
        llm_provider=fake_llm,
        output_path=tmp_path / "cal_report.json",
        cache_path=tmp_path / "judge_cache.json",
    )
    assert report["num_samples"] == len(suite)
    assert "llm_mock_judge" in report["judges"]
    assert report["judges"]["llm_mock_judge"]["vs_human_gold"]["kappa"] == 1.0
    assert len(report["pairwise_cohens_kappa"]) == 3
