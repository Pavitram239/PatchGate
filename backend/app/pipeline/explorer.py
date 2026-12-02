"""Stage 1: SWE-Explore-inspired coarse-to-fine repository localization."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from pathlib import Path

from app.config import Settings
from app.llm_client import HostedLLMClient, LLMConfigurationError
from app.schemas import CodeRegion, LocalizationResult, SolveRequest
from app.tools.repo_tools import (
    build_directory_map,
    clip_interval,
    extract_python_symbols,
    find_enclosing_symbol,
    find_related_test_files,
    is_test_path,
    normalize_repo_path,
    prepare_repo_workspace,
    read_line_range,
    search_code,
)

logger = logging.getLogger(__name__)

_BACKTICK_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_./:-]{2,})`")
_FILE_PATH_RE = re.compile(r"\b([A-Za-z0-9_./-]+\.py)\b")
_IDENT_RE = re.compile(r"\b([a-z]+_[a-z0-9_]+|[A-Z][a-zA-Z0-9]{2,})\b")
_DOC_EXTENSIONS = (".md", ".rst", ".txt", ".adoc")

_COARSE_SYSTEM_PROMPT = """You are a senior software engineer performing repository bug localization.
Given an issue description and the repository directory map, identify the best search terms and
candidate files (including relevant test files) to inspect next.

Return ONLY a JSON object with this exact schema:
{
  "search_terms": ["exact_symbol_or_error_string", ...],
  "candidate_files": ["repo/relative/path.py", ...]
}
Keep search_terms (max 6) specific to symbols, error messages, or identifiers—avoid generic words.
Include both implementation files and likely test files in candidate_files (max 6)."""

_RERANK_SYSTEM_PROMPT = """You are a repository exploration ranker inspired by SWE-Explore.
Given an issue and candidate code regions, select and order the top regions (up to K) that contain
the root cause, key callers/definitions, and relevant tests, keeping line spans tight and accurate.

Return ONLY a JSON object with this exact schema:
{
  "ranked": [
    {
      "path": "repo/relative/path.py",
      "start_line": 1,
      "end_line": 40,
      "reason": "brief reason why this span is load-bearing"
    }
  ]
}"""


def _extract_issue_identifiers(issue_title: str, issue_description: str, max_terms: int = 8) -> list[str]:
    """Extract high-signal identifiers (backticked names, snake_case, CamelCase) from issue text."""
    text = f"{issue_title}\n{issue_description}"
    seen: set[str] = set()
    ordered: list[str] = []

    for pattern in (_BACKTICK_RE, _FILE_PATH_RE, _IDENT_RE):
        for match in pattern.findall(text):
            token = match.strip("`'\"()[]{}:.,")
            if len(token) < 3 or token.lower() in {"true", "false", "none", "self"}:
                continue
            if token not in seen:
                seen.add(token)
                ordered.append(token)
                if len(ordered) >= max_terms:
                    return ordered
    return ordered


def _merge_overlapping_regions(regions: list[CodeRegion]) -> list[CodeRegion]:
    """Merge overlapping or adjacent regions within the same file (SWE-Explore Appendix B)."""
    by_file: dict[str, list[CodeRegion]] = defaultdict(list)
    for region in regions:
        by_file[region.path].append(region)

    merged: list[CodeRegion] = []
    for path, items in by_file.items():
        items.sort(key=lambda r: (r.start_line, r.end_line))
        current = items[0]
        for nxt in items[1:]:
            if nxt.start_line <= current.end_line + 3:
                combined_symbols = list(dict.fromkeys([*current.symbols, *nxt.symbols]))
                reasons = [r for r in (current.reason, nxt.reason) if r]
                current = CodeRegion(
                    path=path,
                    start_line=current.start_line,
                    end_line=max(current.end_line, nxt.end_line),
                    score=max(current.score, nxt.score),
                    symbols=combined_symbols,
                    is_test_file=current.is_test_file or nxt.is_test_file,
                    reason="; ".join(dict.fromkeys(reasons)),
                )
            else:
                merged.append(current)
                current = nxt
        merged.append(current)
    return merged


class Localizer:
    """Coarse-to-fine repository localizer returning up to K ranked line regions within budget B."""

    def __init__(self, settings: Settings, llm_client: HostedLLMClient | None = None) -> None:
        self.settings = settings
        self.llm_client = llm_client or HostedLLMClient(settings)

    @staticmethod
    def pack_within_budget(regions: list[CodeRegion], max_regions: int, line_budget: int) -> list[CodeRegion]:
        """Keep the highest-ranked regions whose cumulative lines stay within line_budget."""
        selected: list[CodeRegion] = []
        used_lines = 0
        for region in regions:
            if len(selected) >= max_regions or used_lines >= line_budget:
                break
            remaining = line_budget - used_lines
            if region.line_count > remaining:
                if not selected:
                    clipped_end = region.start_line + remaining - 1
                    region = region.model_copy(update={"end_line": clipped_end})
                else:
                    continue
            selected.append(region.model_copy(update={"rank": len(selected) + 1}))
            used_lines += region.line_count
        return selected

    async def localize(self, request: SolveRequest) -> LocalizationResult:
        """Locate top-K buggy implementation and test regions within the configured line budget."""
        repo_root = prepare_repo_workspace(
            request.repo_path_or_url,
            self.settings.workspaces_dir,
            base_commit=request.base_commit,
        )
        dir_map = build_directory_map(repo_root, max_depth=4, max_entries=250)
        heuristic_terms = _extract_issue_identifiers(request.issue_title, request.issue_description)

        llm_terms, llm_files = await self._propose_coarse_targets(request, dir_map)
        file_mentions = _FILE_PATH_RE.findall(f"{request.issue_title}\n{request.issue_description}")
        search_terms = list(dict.fromkeys([*llm_terms, *heuristic_terms]))[:8]
        suggested_files = list(dict.fromkeys([*llm_files, *file_mentions]))

        candidates = self._gather_candidate_regions(
            repo_root=repo_root,
            search_terms=search_terms,
            suggested_files=suggested_files,
        )
        candidates = _merge_overlapping_regions(candidates)
        candidates.sort(key=lambda r: (-r.score, r.line_count, r.path, r.start_line))

        ranked = await self._rerank_with_llm(request, repo_root, candidates[:12])
        packed = self.pack_within_budget(
            ranked,
            max_regions=self.settings.top_k_regions,
            line_budget=self.settings.line_budget,
        )
        total_lines = sum(r.line_count for r in packed)

        return LocalizationResult(
            regions=packed,
            total_lines=total_lines,
            line_budget=self.settings.line_budget,
            search_queries_used=search_terms,
            repo_root=str(repo_root),
        )

    async def _propose_coarse_targets(
        self,
        request: SolveRequest,
        dir_map: list[str],
    ) -> tuple[list[str], list[str]]:
        if not self.llm_client.is_configured:
            return [], []

        user_prompt = (
            f"Issue Title: {request.issue_title}\n\n"
            f"Issue Description:\n{request.issue_description[:3000]}\n\n"
            f"Repository Directory Map ({len(dir_map)} entries):\n"
            + "\n".join(dir_map)
        )
        try:
            payload = await self.llm_client.complete_json(
                system_prompt=_COARSE_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                model=self.settings.generator_model,
                temperature=0.0,
                max_tokens=2048,
            )
            terms = [str(t).strip() for t in payload.get("search_terms", []) if str(t).strip()]
            files = [str(f).strip() for f in payload.get("candidate_files", []) if str(f).strip()]
            return terms[:6], files[:6]
        except (LLMConfigurationError, ValueError, Exception) as exc:
            logger.warning("Coarse LLM query proposal failed, using heuristic search: %s", exc)
            return [], []

    def _gather_candidate_regions(
        self,
        repo_root: Path,
        search_terms: list[str],
        suggested_files: list[str],
    ) -> list[CodeRegion]:
        candidates: list[CodeRegion] = []
        hit_files: list[str] = []

        # 1. Expand ripgrep/regex hits into enclosing Python AST symbols.
        for term in search_terms:
            hits = search_code(repo_root, term, max_hits=15, ignore_case=True, literal=True)
            for hit in hits:
                if hit.path.lower().endswith(_DOC_EXTENSIONS):
                    continue
                hit_files.append(hit.path)
                symbol = find_enclosing_symbol(repo_root, hit.path, hit.line_number)
                if symbol is not None:
                    start, end = symbol.start_line, symbol.end_line
                    symbols = [symbol.name]
                    reason = f"Matched '{term}' inside {symbol.kind} {symbol.name}"
                    score = 2.0
                else:
                    start, end = hit.line_number - 15, hit.line_number + 15
                    symbols = []
                    reason = f"Matched '{term}' at line {hit.line_number}"
                    score = 1.2

                clipped = clip_interval(repo_root, hit.path, start, end)
                if clipped is None:
                    continue
                norm_path, c_start, c_end = clipped
                candidates.append(
                    CodeRegion(
                        path=norm_path,
                        start_line=c_start,
                        end_line=c_end,
                        score=score + (0.2 if not is_test_path(norm_path) else 0.1),
                        symbols=symbols,
                        is_test_file=is_test_path(norm_path),
                        reason=reason,
                    )
                )

        # 2. Inspect LLM-suggested files via AST symbol matching.
        for raw_file in suggested_files:
            norm_path = normalize_repo_path(repo_root, raw_file)
            if norm_path is None or norm_path.lower().endswith(_DOC_EXTENSIONS):
                continue
            hit_files.append(norm_path)
            if norm_path.endswith(".py"):
                for sym in extract_python_symbols(repo_root / norm_path)[:5]:
                    clipped = clip_interval(repo_root, norm_path, sym.start_line, sym.end_line)
                    if clipped is None:
                        continue
                    candidates.append(
                        CodeRegion(
                            path=clipped[0],
                            start_line=clipped[1],
                            end_line=clipped[2],
                            score=1.4,
                            symbols=[sym.name],
                            is_test_file=is_test_path(clipped[0]),
                            reason=f"AST symbol {sym.name} in suggested file",
                        )
                    )

        # 3. Surface related test files (SWE-Explore Appendix F heuristic).
        related_tests = find_related_test_files(repo_root, list(dict.fromkeys(hit_files)), max_results=3)
        for test_file in related_tests:
            already_present = any(c.path == test_file for c in candidates)
            if already_present:
                continue
            syms = extract_python_symbols(repo_root / test_file)
            if syms:
                target_sym = syms[0]
                clipped = clip_interval(repo_root, test_file, target_sym.start_line, target_sym.end_line)
                sym_names = [target_sym.name]
            else:
                clipped = clip_interval(repo_root, test_file, 1, 60)
                sym_names = []
            if clipped is not None:
                candidates.append(
                    CodeRegion(
                        path=clipped[0],
                        start_line=clipped[1],
                        end_line=clipped[2],
                        score=1.35,
                        symbols=sym_names,
                        is_test_file=True,
                        reason="Related test file covering localized implementation",
                    )
                )

        return candidates

    async def _rerank_with_llm(
        self,
        request: SolveRequest,
        repo_root: Path,
        candidates: list[CodeRegion],
    ) -> list[CodeRegion]:
        if not candidates or not self.llm_client.is_configured:
            return candidates

        previews: list[str] = []
        for idx, region in enumerate(candidates, start=1):
            snippet = read_line_range(repo_root, region.path, region.start_line, min(region.end_line, region.start_line + 45))
            previews.append(
                f"[{idx}] {region.path}:{region.start_line}-{region.end_line} "
                f"(test={region.is_test_file}, symbols={region.symbols})\n{snippet}"
            )

        user_prompt = (
            f"Issue Title: {request.issue_title}\n"
            f"Issue Description:\n{request.issue_description[:2500]}\n\n"
            f"Select and order up to {self.settings.top_k_regions} regions within "
            f"{self.settings.line_budget} total lines. Include at least one relevant test region if present.\n\n"
            "Candidate Regions:\n" + "\n\n".join(previews)
        )
        try:
            payload = await self.llm_client.complete_json(
                system_prompt=_RERANK_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                model=self.settings.generator_model,
                temperature=0.0,
                max_tokens=2048,
            )
            reranked: list[CodeRegion] = []
            seen_keys: set[tuple[str, int, int]] = set()
            for idx, item in enumerate(payload.get("ranked", [])):
                raw_path = str(item.get("path", ""))
                s_line = int(item.get("start_line", 1))
                e_line = int(item.get("end_line", s_line))
                clipped = clip_interval(repo_root, raw_path, s_line, e_line)
                if clipped is None:
                    continue
                if clipped in seen_keys:
                    continue
                seen_keys.add(clipped)
                matching_sym = find_enclosing_symbol(repo_root, clipped[0], clipped[1])
                reranked.append(
                    CodeRegion(
                        path=clipped[0],
                        start_line=clipped[1],
                        end_line=clipped[2],
                        score=max(0.1, 10.0 - idx),
                        symbols=[matching_sym.name] if matching_sym else [],
                        is_test_file=is_test_path(clipped[0]),
                        reason=str(item.get("reason", "LLM-ranked relevant span")),
                    )
                )
            if reranked:
                return reranked
        except (LLMConfigurationError, ValueError, TypeError, KeyError) as exc:
            logger.warning("LLM rerank failed, falling back to heuristic ranking: %s", exc)
        return candidates
