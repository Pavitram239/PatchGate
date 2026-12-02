"""Evaluation harness computing SWE-Explore localization metrics and SWE-VERIFIER gating metrics."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.config import Settings, get_settings
from app.pipeline.explorer import Localizer
from app.pipeline.generator import PatchGenerator
from app.pipeline.sandbox import DockerSandbox
from app.pipeline.verifier import RubricVerifier
from app.schemas import CodeRegion, SolveRequest


@dataclass(slots=True)
class ExplorationMetrics:
    """Upstream exploration metrics defined in SWE-Explore Section 3.4 & Appendix C."""

    hit_file: float
    hit_region: float
    precision: float
    recall_line: float
    f1: float
    ndcg_at_b: float
    first_useful_hit: float
    ctx_eff: float = 0.0


@dataclass(slots=True)
class PipelineInstanceResult:
    """Per-instance evaluation output across upstream localization and downstream repair."""

    instance_id: str
    exploration: ExplorationMetrics
    num_candidates: int = 0
    num_sandbox_runs: int = 0
    resolved: bool = False


def _region_lines(region: CodeRegion) -> set[tuple[str, int]]:
    return {(region.path, ln) for ln in range(region.start_line, region.end_line + 1)}


def compute_exploration_metrics(
    predicted: list[CodeRegion],
    ground_truth: list[CodeRegion],
    budget_b: int = 500,
    ground_truth_optional: list[CodeRegion] | None = None,
) -> ExplorationMetrics:
    """Compute SWE-Explore line-level, file-level, context-efficiency, and budgeted nDCG@B metrics."""
    if not predicted or not ground_truth:
        return ExplorationMetrics(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    gt_lines: set[tuple[str, int]] = set().union(*(_region_lines(r) for r in ground_truth))
    opt_lines: set[tuple[str, int]] = (
        set().union(*(_region_lines(r) for r in ground_truth_optional))
        if ground_truth_optional
        else set()
    )
    pred_lines: set[tuple[str, int]] = set().union(*(_region_lines(r) for r in predicted))

    overlap = pred_lines & gt_lines
    prec = len(overlap) / len(pred_lines) if pred_lines else 0.0
    rec = len(overlap) / len(gt_lines) if gt_lines else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
    ctx_eff = len(pred_lines & (gt_lines | opt_lines)) / len(pred_lines) if pred_lines else 0.0

    gt_files = {r.path for r in ground_truth}
    pred_files = {r.path for r in predicted}
    hit_file = len(pred_files & gt_files) / len(gt_files)

    hit_reg_count = sum(1 for gt in ground_truth if any(_region_lines(p) & _region_lines(gt) for p in predicted))
    hit_region = hit_reg_count / len(ground_truth)

    first_hit_rank = next(
        (idx for idx, r in enumerate(predicted) if _region_lines(r) & gt_lines),
        None,
    )
    fuh = (1.0 - first_hit_rank / len(predicted)) if first_hit_rank is not None else 0.0

    dcg = _budgeted_dcg(predicted, gt_lines, budget_b)
    ideal_regions = _ideal_order_greedy(ground_truth, budget_b)
    idcg = _budgeted_dcg(ideal_regions, gt_lines, budget_b)
    ndcg = (dcg / idcg) if idcg > 0 else 0.0

    return ExplorationMetrics(
        hit_file=hit_file,
        hit_region=hit_region,
        precision=prec,
        recall_line=rec,
        f1=f1,
        ndcg_at_b=ndcg,
        first_useful_hit=fuh,
        ctx_eff=ctx_eff,
    )


def aggregate_results(results: list[PipelineInstanceResult]) -> dict[str, Any]:
    """Compute dataset-level averages across upstream and downstream PatchGate metrics."""
    if not results:
        return {"count": 0}
    n = len(results)
    mean = lambda vals: round(sum(vals) / n, 4)
    total_cands = sum(r.num_candidates for r in results)
    total_sandbox = sum(r.num_sandbox_runs for r in results)

    return {
        "count": n,
        "hit_file": mean([r.exploration.hit_file for r in results]),
        "hit_region": mean([r.exploration.hit_region for r in results]),
        "precision": mean([r.exploration.precision for r in results]),
        "recall_line": mean([r.exploration.recall_line for r in results]),
        "f1": mean([r.exploration.f1 for r in results]),
        "ndcg_at_b": mean([r.exploration.ndcg_at_b for r in results]),
        "first_useful_hit": mean([r.exploration.first_useful_hit for r in results]),
        "ctx_eff": mean([r.exploration.ctx_eff for r in results]),
        "resolve_rate": mean([1.0 if r.resolved else 0.0 for r in results]),
        "sandbox_exec_rate": round(total_sandbox / total_cands, 4) if total_cands else 0.0,
    }


def _budgeted_dcg(regions: list[CodeRegion], gt_lines: set[tuple[str, int]], budget_b: int) -> float:
    covered: set[tuple[str, int]] = set()
    used_lines = 0
    dcg = 0.0
    for idx, region in enumerate(regions):
        if used_lines + region.line_count > budget_b:
            break
        used_lines += region.line_count
        lines = _region_lines(region)
        gain = len((lines & gt_lines) - covered)
        covered |= lines
        dcg += gain / math.log2(idx + 2)
    return dcg


def _ideal_order_greedy(ground_truth: list[CodeRegion], budget_b: int) -> list[CodeRegion]:
    remaining = list(ground_truth)
    covered: set[tuple[str, int]] = set()
    ordered: list[CodeRegion] = []
    used = 0
    while remaining:
        fitting = [r for r in remaining if used + r.line_count <= budget_b]
        if not fitting:
            break
        best = max(
            fitting,
            key=lambda r: (len(_region_lines(r) - covered), -r.line_count, r.path),
        )
        ordered.append(best)
        covered |= _region_lines(best)
        used += best.line_count
        remaining.remove(best)
    return ordered


def _parse_regions(raw_items: list[dict[str, Any]]) -> list[CodeRegion]:
    return [
        CodeRegion(
            path=item["path"],
            start_line=int(item["start_line"]),
            end_line=int(item["end_line"]),
        )
        for item in raw_items
    ]


async def run_benchmark(
    dataset_path: Path,
    budget_b: int,
    mode: str,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Evaluate PatchGate across a JSONL benchmark file."""
    active_settings = (settings or get_settings()).model_copy(update={"line_budget": budget_b})
    explorer = Localizer(settings=active_settings)
    generator = PatchGenerator(settings=active_settings)
    verifier = RubricVerifier(settings=active_settings)
    sandbox = DockerSandbox(settings=active_settings)

    records = [
        json.loads(line)
        for line in dataset_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    instance_results: list[PipelineInstanceResult] = []

    for rec in records:
        req = SolveRequest(
            repo_path_or_url=rec["repo_path_or_url"],
            issue_title=rec["issue_title"],
            issue_description=rec["issue_description"],
            base_commit=rec.get("base_commit"),
            test_command=rec.get("test_command", "pytest"),
        )
        loc = await explorer.localize(req)
        gt = _parse_regions(rec.get("ground_truth_regions", []))
        gt_opt = _parse_regions(rec.get("ground_truth_optional_regions", []))
        exp_metrics = compute_exploration_metrics(
            loc.regions,
            gt,
            budget_b=budget_b,
            ground_truth_optional=gt_opt or None,
        )

        num_cands = 0
        num_sandbox = 0
        resolved = False
        if mode == "full":
            cands = await generator.generate_candidates(req, loc)
            num_cands = len(cands)
            scores = await verifier.score_and_gate(req, loc, cands)
            cand_by_id = {c.candidate_id: c for c in cands}
            gated = [
                cand_by_id[s.candidate_id]
                for s in scores
                if s.selected_for_sandbox and s.candidate_id in cand_by_id
            ]
            num_sandbox = len(gated)
            for cand in gated:
                res = sandbox.run_patch(
                    repo_root=loc.repo_root,
                    diff=cand.diff,
                    candidate_id=cand.candidate_id,
                    test_command=req.test_command,
                )
                if res.applied_cleanly and res.tests_passed:
                    resolved = True
                    break

        instance_results.append(
            PipelineInstanceResult(
                instance_id=str(rec.get("instance_id", "unknown")),
                exploration=exp_metrics,
                num_candidates=num_cands,
                num_sandbox_runs=num_sandbox,
                resolved=resolved,
            )
        )

    return {
        "summary": aggregate_results(instance_results),
        "instances": [
            {
                "instance_id": r.instance_id,
                "exploration": asdict(r.exploration),
                "num_candidates": r.num_candidates,
                "num_sandbox_runs": r.num_sandbox_runs,
                "resolved": r.resolved,
            }
            for r in instance_results
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run PatchGate benchmark evaluation.")
    parser.add_argument("--dataset", type=str, default="", help="Path to evaluation JSONL dataset.")
    parser.add_argument("--budget", type=int, default=500, help="SWE-Explore line budget B.")
    parser.add_argument(
        "--mode",
        choices=["exploration", "full"],
        default="exploration",
        help="Evaluate Stage 1 localization only ('exploration') or full Stages 1-3 ('full').",
    )
    parser.add_argument("--output", type=str, default="", help="Optional path to write JSON report.")
    args = parser.parse_args()

    if not args.dataset:
        print(f"PatchGate eval harness ready (dataset=none, budget={args.budget}, mode={args.mode}).")
        return

    report = asyncio.run(run_benchmark(Path(args.dataset), budget_b=args.budget, mode=args.mode))
    print(json.dumps(report["summary"], indent=2))
    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
