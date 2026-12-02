"""Phase 3 tests: Stage 2 multi-patch generation, Jaccard deduplication, and Stage 3a Joint-Rubric gating."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from app.config import Settings
from app.pipeline.generator import (
    PatchGenerator,
    extract_diff_target_files,
    is_valid_unified_diff,
    jaccard_similarity,
    normalize_unified_diff,
)
from app.pipeline.verifier import RubricVerifier
from app.schemas import (
    CodeRegion,
    LocalizationResult,
    PatchCandidate,
    PatchVerificationScore,
    SolveRequest,
)


def _sample_localization(tmp_path: Path) -> tuple[SolveRequest, LocalizationResult]:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "calc.py").write_text(
        "def divide(a: float, b: float) -> float:\n    if b == 0:\n        return 0.0\n    return a / b\n",
        encoding="utf-8",
    )
    req = SolveRequest(
        repo_path_or_url=str(repo),
        issue_title="divide should raise ZeroDivisionError when b == 0",
        issue_description="Returning 0.0 hides division by zero.",
    )
    loc = LocalizationResult(
        regions=[
            CodeRegion(
                path="src/calc.py",
                start_line=1,
                end_line=4,
                rank=1,
                score=2.0,
                symbols=["divide"],
            )
        ],
        total_lines=4,
        line_budget=500,
        repo_root=str(repo),
    )
    return req, loc


def test_diff_validation_and_jaccard_deduplication(tmp_path: Path) -> None:
    req, loc = _sample_localization(tmp_path)
    raw = """```diff
--- a/src/calc.py
+++ b/src/calc.py
@@ -1,4 +1,4 @@
 def divide(a: float, b: float) -> float:
     if b == 0:
-        return 0.0
+        raise ZeroDivisionError("division by zero")
     return a / b
```"""
    diff_a = normalize_unified_diff(raw)
    assert is_valid_unified_diff(diff_a, loc.repo_root)
    assert extract_diff_target_files(diff_a) == ["src/calc.py"]

    # Near-identical diff (only message string differs slightly) -> Jaccard >= 0.8 -> dropped.
    diff_a_dup = diff_a.replace("division by zero", "cannot divide by zero")
    assert jaccard_similarity(diff_a, diff_a_dup) >= 0.8

    # Substantially different diff -> Jaccard < 0.8 -> retained.
    diff_b = (
        "--- a/src/calc.py\n"
        "+++ b/src/calc.py\n"
        "@@ -1,4 +1,2 @@\n"
        " def divide(a: float, b: float) -> float:\n"
        "-    if b == 0:\n"
        "-        return 0.0\n"
        "     return a / b\n"
    )
    assert jaccard_similarity(diff_a, diff_b) < 0.8

    generator = PatchGenerator(Settings(llm_api_key="x", jaccard_dedup_threshold=0.80))
    deduped = generator.deduplicate_candidates(
        [
            PatchCandidate(candidate_id="cand-1", diff=diff_a, target_files=["src/calc.py"]),
            PatchCandidate(candidate_id="cand-2", diff=diff_a_dup, target_files=["src/calc.py"]),
            PatchCandidate(candidate_id="cand-3", diff=diff_b, target_files=["src/calc.py"]),
        ]
    )
    assert [c.candidate_id for c in deduped] == ["cand-1", "cand-3"]


class _StubGeneratorLLM:
    is_configured = True

    def __init__(self) -> None:
        self.calls = 0

    async def complete_json(self, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        if self.calls in (1, 2):
            # Calls 1 and 2 emit identical diffs to verify deduplication in generate_candidates.
            return {
                "rationale": "Raise ZeroDivisionError explicitly.",
                "diff": (
                    "--- a/src/calc.py\n"
                    "+++ b/src/calc.py\n"
                    "@@ -1,4 +1,4 @@\n"
                    " def divide(a: float, b: float) -> float:\n"
                    "     if b == 0:\n"
                    "-        return 0.0\n"
                    "+        raise ZeroDivisionError('b is zero')\n"
                    "     return a / b\n"
                ),
            }
        return {
            "rationale": "Remove zero guard so Python raises natively.",
            "diff": (
                "--- a/src/calc.py\n"
                "+++ b/src/calc.py\n"
                "@@ -1,4 +1,2 @@\n"
                " def divide(a: float, b: float) -> float:\n"
                "-    if b == 0:\n"
                "-        return 0.0\n"
                "     return a / b\n"
            ),
        }


def test_patch_generator_with_mocked_llm(tmp_path: Path) -> None:
    req, loc = _sample_localization(tmp_path)
    settings = Settings(llm_api_key="test-key", num_candidates=3, jaccard_dedup_threshold=0.80)
    generator = PatchGenerator(settings=settings, llm_client=_StubGeneratorLLM())  # type: ignore[arg-type]

    candidates = asyncio.run(generator.generate_candidates(req, loc))
    assert len(candidates) == 2
    assert candidates[0].target_files == ["src/calc.py"]


class _StubVerifierLLM:
    is_configured = True

    def __init__(self) -> None:
        self.last_user_prompt = ""

    async def complete_json(self, *, user_prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.last_user_prompt = user_prompt
        return {
            "summary": {
                "task_state": "Fix divide(a, 0) behavior.",
                "constraints": "Preserve float division for non-zero denominators.",
                "failure_modes_to_avoid": "Silent wrong return values.",
            },
            "checklist": [
                {"item_id": 1, "criterion": "Raises ZeroDivisionError when b == 0", "weight": "must"},
                {"item_id": 2, "criterion": "Preserves a / b for valid inputs", "weight": "must"},
                {"item_id": 3, "criterion": "Minimal localized diff", "weight": "should"},
            ],
            "evaluations": [
                {
                    "candidate_id": "cand-1",
                    "root_cause_alignment": 0.95,
                    "edge_case_coverage": 0.90,
                    "regression_risk": 0.05,
                    "checklist_scores": [
                        {"item_id": 1, "score": 1.0, "reasoning": "Raises ZeroDivisionError."},
                        {"item_id": 2, "score": 1.0, "reasoning": "Non-zero path unchanged."},
                        {"item_id": 3, "score": 0.95, "reasoning": "Single-line surgical change."},
                    ],
                    "reasoning": "Clean, minimal fix directly resolving the reported bug.",
                    "overall_score": 0.94,
                },
                {
                    "candidate_id": "cand-2",
                    "root_cause_alignment": 0.60,
                    "edge_case_coverage": 0.40,
                    "regression_risk": 0.30,
                    "checklist_scores": [
                        # Fails 'must' criterion 1 (< 0.5) -> must be capped <= 0.45 and NOT selected.
                        {"item_id": 1, "score": 0.40, "reasoning": "Unclear custom error."},
                        {"item_id": 2, "score": 0.90, "reasoning": "Preserves division."},
                        {"item_id": 3, "score": 0.80, "reasoning": "Small diff."},
                    ],
                    "reasoning": "Partially addresses the guard but fails must requirement.",
                    "overall_score": 0.72,
                },
                {
                    "candidate_id": "cand-3",
                    "root_cause_alignment": 0.78,
                    "edge_case_coverage": 0.70,
                    "regression_risk": 0.15,
                    "checklist_scores": [
                        {"item_id": 1, "score": 0.85, "reasoning": "Native ZeroDivisionError."},
                        {"item_id": 2, "score": 1.0, "reasoning": "Preserves division."},
                        {"item_id": 3, "score": 0.90, "reasoning": "Minimal removal."},
                    ],
                    "reasoning": "Valid minimal fix relying on Python's division operator.",
                    "overall_score": 0.81,
                },
            ],
        }


def test_rubric_verifier_gating_and_must_penalty(tmp_path: Path) -> None:
    req, loc = _sample_localization(tmp_path)
    candidates = [
        PatchCandidate(candidate_id="cand-1", diff="diff1", target_files=["src/calc.py"], rationale="SECRET_RATIONALE_DO_NOT_LEAK"),
        PatchCandidate(candidate_id="cand-2", diff="diff2", target_files=["src/calc.py"]),
        PatchCandidate(candidate_id="cand-3", diff="diff3", target_files=["src/calc.py"]),
    ]
    stub_llm = _StubVerifierLLM()
    settings = Settings(llm_api_key="test-key", top_exec_patches=2, rubric_gate_threshold=0.50)
    verifier = RubricVerifier(settings=settings, llm_client=stub_llm)  # type: ignore[arg-type]

    scores = asyncio.run(verifier.score_and_gate(req, loc, candidates))

    # Judge prompt must not leak generator rationale (SWE-VERIFIER Appendix D).
    assert "SECRET_RATIONALE_DO_NOT_LEAK" not in stub_llm.last_user_prompt

    # Sorted descending: cand-1 (0.94), cand-3 (0.81), cand-2 (capped to 0.45 due to failing 'must').
    assert [s.candidate_id for s in scores] == ["cand-1", "cand-3", "cand-2"]
    assert scores[0].selected_for_sandbox is True
    assert scores[1].selected_for_sandbox is True
    assert scores[2].overall_score == 0.45
    assert scores[2].selected_for_sandbox is False


def test_select_for_sandbox_respects_threshold_and_limit() -> None:
    settings = Settings(top_exec_patches=2, rubric_gate_threshold=0.60)
    verifier = RubricVerifier(settings=settings)
    raw = [
        PatchVerificationScore(candidate_id="c1", root_cause_alignment=0.5, edge_case_coverage=0.5, regression_risk=0.4, overall_score=0.55),
        PatchVerificationScore(candidate_id="c2", root_cause_alignment=0.8, edge_case_coverage=0.8, regression_risk=0.2, overall_score=0.82),
        PatchVerificationScore(candidate_id="c3", root_cause_alignment=0.9, edge_case_coverage=0.9, regression_risk=0.1, overall_score=0.91),
        PatchVerificationScore(candidate_id="c4", root_cause_alignment=0.7, edge_case_coverage=0.7, regression_risk=0.2, overall_score=0.75),
    ]
    gated = verifier.select_for_sandbox(raw)
    assert [(g.candidate_id, g.selected_for_sandbox) for g in gated] == [
        ("c3", True),
        ("c2", True),
        ("c4", False),
        ("c1", False),
    ]
