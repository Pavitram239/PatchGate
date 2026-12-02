"""Stage 3a: SWE-VERIFIER-inspired Joint-Rubric LLM judge and selective sandbox gating."""

from __future__ import annotations

import logging
from typing import Any

from app.config import Settings
from app.llm_client import HostedLLMClient, LLMConfigurationError
from app.schemas import (
    ChecklistItemScore,
    LocalizationResult,
    PatchCandidate,
    PatchVerificationScore,
    SolveRequest,
)
from app.tools.repo_tools import read_line_range

logger = logging.getLogger(__name__)

JOINT_RUBRIC_SYSTEM_PROMPT = """You are an expert verifier-teacher for a coding agent (SWE-VERIFIER Joint-Rubric Judge).
Your job is to evaluate candidate unified-diff patches against the issue description,
localized code context, and repository preservation constraints.

Prioritize patches that are:
1) Correct and directly advance the task (root-cause alignment).
2) Safe: non-destructive, no data loss, no unrelated side effects.
3) Minimal and precise: smallest targeted diff that resolves the bug (avoid broad rewrites).
4) Compliant with task requirements and existing repository conventions.
5) Likely to succeed given existing tests and edge-case constraints.

Rules:
- Judge ONLY the candidate unified diff to be executed, NOT any external rationale text.
- First build a shared weighted checklist (3 to 5 atomic criteria with weight "must", "should", or "nice")
  covering root-cause fix, preservation of existing tested behavior, minimal scope, and edge cases.
- Score every candidate against every checklist item (0.00 to 1.00) with standalone candidate-local reasoning.
- Do not mention other candidates inside a candidate's reasoning field.

Score calibration (0.00 to 1.00):
- 1.00: Ideal patch; clearly correct, safe, minimal, and directly fixes root cause.
- 0.70-0.90: Strong patch; likely helpful but slightly indirect or missing a minor detail.
- 0.60-0.69: Slightly positive; partially useful but clearly weaker than a strong fix.
- 0.50: Neutral boundary; redundant or cosmetic, not meaningfully helpful.
- 0.40-0.49: Slightly negative; probably not the right fix, mostly harmless.
- 0.10-0.39: Negative; overly broad, risky, or misunderstands the code.
- 0.00: Clearly harmful, invalid diff, or very likely to fail/regress tests.

Return ONLY a JSON object with this exact schema:
{
  "summary": {
    "task_state": "concise issue goal",
    "constraints": "preservation and scope constraints",
    "failure_modes_to_avoid": "regressions or pitfalls to avoid"
  },
  "checklist": [
    {"item_id": 1, "criterion": "atomic observable criterion", "weight": "must"}
  ],
  "evaluations": [
    {
      "candidate_id": "cand-1",
      "root_cause_alignment": 0.85,
      "edge_case_coverage": 0.80,
      "regression_risk": 0.15,
      "checklist_scores": [
        {"item_id": 1, "score": 0.90, "reasoning": "short item-specific reason"}
      ],
      "reasoning": "standalone candidate-local immediate outcome, progress, and risk justification",
      "overall_score": 0.84
    }
  ]
}"""


def _clamp01(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return round(max(0.0, min(1.0, num)), 2)


def _format_verifier_context(localization: LocalizationResult) -> str:
    parts: list[str] = []
    for region in localization.regions:
        snippet = read_line_range(
            localization.repo_root,
            region.path,
            region.start_line,
            region.end_line,
        )
        parts.append(
            f"### {region.path}:{region.start_line}-{region.end_line} (test={region.is_test_file})\n{snippet}"
        )
    return "\n\n".join(parts)


class RubricVerifier:
    """Scores candidate patches with a Joint-Rubric judge and gates top-N for Docker execution."""

    def __init__(self, settings: Settings, llm_client: HostedLLMClient | None = None) -> None:
        self.settings = settings
        self.llm_client = llm_client or HostedLLMClient(settings)

    def select_for_sandbox(self, scores: list[PatchVerificationScore]) -> list[PatchVerificationScore]:
        """Mark only the top 1-2 patches above rubric_gate_threshold for CPU Docker execution."""
        ranked = sorted(
            scores,
            key=lambda s: (-s.overall_score, s.regression_risk, -s.root_cause_alignment, s.candidate_id),
        )
        selected_count = 0
        gated: list[PatchVerificationScore] = []
        for item in ranked:
            should_run = (
                selected_count < self.settings.top_exec_patches
                and item.overall_score >= self.settings.rubric_gate_threshold
            )
            if should_run:
                selected_count += 1
            gated.append(item.model_copy(update={"selected_for_sandbox": should_run}))
        return gated

    async def score_and_gate(
        self,
        request: SolveRequest,
        localization: LocalizationResult,
        candidates: list[PatchCandidate],
    ) -> list[PatchVerificationScore]:
        """Score all unique candidate patches and gate top-K for sandbox execution."""
        if not candidates:
            return []

        context_text = _format_verifier_context(localization)
        # Note: Deliberately omit cand.rationale per SWE-VERIFIER Appendix D ("judge only the action").
        candidate_blocks = "\n\n".join(
            f"=== Candidate {cand.candidate_id} (files={cand.target_files}) ===\n{cand.diff}"
            for cand in candidates
        )
        user_prompt = (
            f"Issue Title: {request.issue_title}\n"
            f"Issue Description:\n{request.issue_description[:2500]}\n\n"
            f"Localized Code Context:\n{context_text}\n\n"
            f"Candidate Patches to Evaluate ({len(candidates)}):\n{candidate_blocks}"
        )

        try:
            payload = await self.llm_client.complete_json(
                system_prompt=JOINT_RUBRIC_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                model=self.settings.verifier_model,
                temperature=0.0,
                max_tokens=3072,
            )
            parsed = self._parse_joint_rubric_payload(payload, candidates)
            return self.select_for_sandbox(parsed)
        except (LLMConfigurationError, ValueError, KeyError, Exception) as exc:
            logger.warning("Joint-Rubric LLM scoring failed, using fallback scoring: %s", exc)
            fallback = self._fallback_scores(localization, candidates)
            return self.select_for_sandbox(fallback)

    def _parse_joint_rubric_payload(
        self,
        payload: dict[str, Any],
        candidates: list[PatchCandidate],
    ) -> list[PatchVerificationScore]:
        checklist_meta: dict[int, tuple[str, str]] = {}
        for idx, item in enumerate(payload.get("checklist", []), start=1):
            item_id = int(item.get("item_id", idx))
            criterion = str(item.get("criterion", f"Criterion {item_id}")).strip()
            weight_raw = str(item.get("weight", "should")).lower().strip()
            weight = weight_raw if weight_raw in {"must", "should", "nice"} else "should"
            checklist_meta[item_id] = (criterion, weight)

        eval_by_id: dict[str, dict[str, Any]] = {
            str(ev.get("candidate_id", "")): ev for ev in payload.get("evaluations", [])
        }

        results: list[PatchVerificationScore] = []
        for cand in candidates:
            ev = eval_by_id.get(cand.candidate_id)
            if ev is None:
                results.append(
                    PatchVerificationScore(
                        candidate_id=cand.candidate_id,
                        root_cause_alignment=0.0,
                        edge_case_coverage=0.0,
                        regression_risk=1.0,
                        checklist_scores=[],
                        overall_score=0.0,
                        reasoning="Candidate omitted from verifier output.",
                    )
                )
                continue

            item_scores: list[ChecklistItemScore] = []
            for idx, cs in enumerate(ev.get("checklist_scores", []), start=1):
                cid = int(cs.get("item_id", idx))
                criterion, weight = checklist_meta.get(cid, (f"Criterion {cid}", "should"))
                item_scores.append(
                    ChecklistItemScore(
                        item_id=cid,
                        criterion=criterion,
                        weight=weight,  # type: ignore[arg-type]
                        score=_clamp01(cs.get("score"), 0.5),
                        reasoning=str(cs.get("reasoning", "")).strip() or "Evaluated against rubric criterion.",
                    )
                )

            overall = _clamp01(ev.get("overall_score"), 0.5)
            # Enforce SWE-VERIFIER Appendix E preservation constraint: failing any 'must' caps score < 0.50.
            if any(cs.weight == "must" and cs.score < 0.5 for cs in item_scores):
                overall = min(overall, 0.45)

            results.append(
                PatchVerificationScore(
                    candidate_id=cand.candidate_id,
                    root_cause_alignment=_clamp01(ev.get("root_cause_alignment"), overall),
                    edge_case_coverage=_clamp01(ev.get("edge_case_coverage"), overall),
                    regression_risk=_clamp01(ev.get("regression_risk"), round(1.0 - overall, 2)),
                    checklist_scores=item_scores,
                    overall_score=overall,
                    reasoning=str(ev.get("reasoning", "")).strip(),
                )
            )
        return results

    @staticmethod
    def _fallback_scores(
        localization: LocalizationResult,
        candidates: list[PatchCandidate],
    ) -> list[PatchVerificationScore]:
        localized_files = {r.path for r in localization.regions}
        scores: list[PatchVerificationScore] = []
        for cand in candidates:
            in_scope = bool(cand.target_files) and set(cand.target_files).issubset(localized_files)
            base = 0.55 if in_scope else 0.30
            scores.append(
                PatchVerificationScore(
                    candidate_id=cand.candidate_id,
                    root_cause_alignment=base,
                    edge_case_coverage=0.50 if in_scope else 0.25,
                    regression_risk=0.35 if in_scope else 0.70,
                    checklist_scores=[
                        ChecklistItemScore(
                            item_id=1,
                            criterion="Patch modifies localized repository files",
                            weight="must",
                            score=1.0 if in_scope else 0.0,
                            reasoning="Fallback check without hosted LLM rubric.",
                        )
                    ],
                    overall_score=base,
                    reasoning="Fallback heuristic score (hosted LLM rubric unavailable).",
                )
            )
        return scores
