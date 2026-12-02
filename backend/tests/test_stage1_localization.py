"""Phase 2 tests: repository tools, Stage 1 coarse-to-fine localization, and SWE-Explore metrics."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from app.config import Settings
from app.pipeline.explorer import Localizer, _merge_overlapping_regions
from app.schemas import CodeRegion, SolveRequest
from app.tools.repo_tools import (
    build_directory_map,
    clip_interval,
    extract_python_symbols,
    find_enclosing_symbol,
    find_related_test_files,
    normalize_repo_path,
    read_line_range,
    search_code,
)
from benchmarks.run_eval import compute_exploration_metrics


def _make_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "ISSUE_TEMPLATE.md").write_text(
        "Please report overflow bugs in compute_ratio here.\n",
        encoding="utf-8",
    )
    (repo / "src" / "math_ops.py").write_text(
        "\n".join(
            [
                "def helper_add(a: int, b: int) -> int:",
                "    return a + b",
                "",
                "",
                "class RatioCalculator:",
                "    def compute_ratio(self, num: int, den: int) -> float:",
                "        if den == 0:",
                "            return 0.0",
                "        return num / den",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_math_ops.py").write_text(
        "\n".join(
            [
                "from src.math_ops import RatioCalculator",
                "",
                "",
                "def test_compute_ratio_basic():",
                "    calc = RatioCalculator()",
                "    assert calc.compute_ratio(4, 2) == 2.0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return repo


def test_repo_tools_ast_and_search(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)

    dir_map = build_directory_map(repo)
    assert "src/" in dir_map
    assert "src/math_ops.py" in dir_map
    assert "tests/test_math_ops.py" in dir_map

    spans = extract_python_symbols(repo / "src" / "math_ops.py")
    names = {s.name: (s.kind, s.start_line, s.end_line) for s in spans}
    assert names["helper_add"] == ("function", 1, 2)
    assert names["RatioCalculator"] == ("class", 5, 9)
    assert names["RatioCalculator.compute_ratio"] == ("method", 6, 9)

    enclosing = find_enclosing_symbol(repo, "src/math_ops.py", 8)
    assert enclosing is not None
    assert enclosing.name == "RatioCalculator.compute_ratio"

    hits = search_code(repo, "compute_ratio", literal=True)
    assert any(h.path == "src/math_ops.py" and h.line_number == 6 for h in hits)

    clipped = clip_interval(repo, "./src/math_ops.py", 6, 999)
    assert clipped == ("src/math_ops.py", 6, 9)

    assert normalize_repo_path(repo, "../outside.py") is None

    snippet = read_line_range(repo, "src/math_ops.py", 6, 7)
    assert "6:     def compute_ratio" in snippet

    related_tests = find_related_test_files(repo, ["src/math_ops.py"])
    assert related_tests == ["tests/test_math_ops.py"]


def test_pack_within_budget_and_merge() -> None:
    regions = [
        CodeRegion(path="a.py", start_line=1, end_line=10, score=3.0, reason="first"),
        CodeRegion(path="a.py", start_line=8, end_line=15, score=2.0, reason="overlap"),
        CodeRegion(path="b.py", start_line=1, end_line=40, score=2.5, reason="large"),
        CodeRegion(path="c.py", start_line=1, end_line=5, score=1.5, reason="small"),
    ]
    merged = _merge_overlapping_regions(regions)
    assert len(merged) == 3
    a_region = next(r for r in merged if r.path == "a.py")
    assert (a_region.start_line, a_region.end_line) == (1, 15)

    merged.sort(key=lambda r: -r.score)
    packed = Localizer.pack_within_budget(merged, max_regions=5, line_budget=25)
    assert sum(r.line_count for r in packed) <= 25
    assert [r.path for r in packed] == ["a.py", "c.py"]
    assert [r.rank for r in packed] == [1, 2]

    # First region larger than total budget gets clamped so budget is never exceeded.
    oversized = [CodeRegion(path="big.py", start_line=10, end_line=100, score=5.0)]
    clamped = Localizer.pack_within_budget(oversized, max_regions=5, line_budget=20)
    assert len(clamped) == 1
    assert clamped[0].line_count == 20


def test_localizer_offline_heuristic_mode(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    settings = Settings(llm_api_key="", top_k_regions=5, line_budget=500)
    localizer = Localizer(settings=settings)

    request = SolveRequest(
        repo_path_or_url=str(repo),
        issue_title="`compute_ratio` fails on zero denominator",
        issue_description="Calling `RatioCalculator.compute_ratio` returns 0.0 instead of raising ZeroDivisionError.",
    )
    result = asyncio.run(localizer.localize(request))

    assert result.total_lines <= 500
    assert len(result.regions) >= 2
    paths = [r.path for r in result.regions]
    assert "src/math_ops.py" in paths
    assert "tests/test_math_ops.py" in paths
    assert "ISSUE_TEMPLATE.md" not in paths


class _StubLLMClient:
    is_configured = True

    async def complete_json(self, *, system_prompt: str, user_prompt: str, **kwargs: Any) -> dict[str, Any]:
        if "search_terms" in system_prompt:
            return {
                "search_terms": ["compute_ratio"],
                "candidate_files": ["src/math_ops.py", "tests/test_math_ops.py"],
            }
        return {
            "ranked": [
                {"path": "src/math_ops.py", "start_line": 6, "end_line": 9, "reason": "buggy method"},
                {"path": "tests/test_math_ops.py", "start_line": 4, "end_line": 6, "reason": "test case"},
            ]
        }


def test_localizer_with_mocked_llm(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    settings = Settings(llm_api_key="test-key", top_k_regions=5, line_budget=500)
    localizer = Localizer(settings=settings, llm_client=_StubLLMClient())  # type: ignore[arg-type]

    request = SolveRequest(
        repo_path_or_url=str(repo),
        issue_title="compute_ratio issue",
        issue_description="Fix RatioCalculator.compute_ratio behavior.",
    )
    result = asyncio.run(localizer.localize(request))
    assert [(r.path, r.start_line, r.end_line) for r in result.regions] == [
        ("src/math_ops.py", 6, 9),
        ("tests/test_math_ops.py", 4, 6),
    ]
    assert result.regions[0].symbols == ["RatioCalculator.compute_ratio"]
    assert result.regions[1].is_test_file is True


def test_swe_explore_metrics() -> None:
    gt = [
        CodeRegion(path="src/math_ops.py", start_line=6, end_line=9),
        CodeRegion(path="tests/test_math_ops.py", start_line=4, end_line=6),
    ]
    oracle_metrics = compute_exploration_metrics(gt, gt, budget_b=500)
    assert oracle_metrics.hit_file == 1.0
    assert oracle_metrics.hit_region == 1.0
    assert oracle_metrics.precision == 1.0
    assert oracle_metrics.recall_line == 1.0
    assert oracle_metrics.first_useful_hit == 1.0
    assert oracle_metrics.ndcg_at_b == 1.0

    partial = [CodeRegion(path="src/math_ops.py", start_line=1, end_line=7)]
    partial_metrics = compute_exploration_metrics(partial, gt, budget_b=500)
    assert partial_metrics.hit_file == 0.5
    assert partial_metrics.hit_region == 0.5
    assert 0.0 < partial_metrics.ndcg_at_b < 1.0
