"""Stage 2: Targeted multi-patch unified diff generation via hosted LLM APIs."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Iterable

from app.config import Settings
from app.llm_client import HostedLLMClient, LLMConfigurationError
from app.schemas import LocalizationResult, PatchCandidate, SolveRequest
from app.tools.repo_tools import normalize_repo_path, read_line_range

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\S")
_DIFF_BLOCK_RE = re.compile(r"```(?:diff|patch)?\s*([\s\S]*?)```", re.IGNORECASE)
_DIFF_FILE_RE = re.compile(r"^\+\+\+\s+(?:b/)?(.+)$", re.MULTILINE)
_HUNK_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@", re.MULTILINE)

_STRATEGY_HINTS = (
    "Minimal surgical fix: change as few lines as possible at the exact root cause.",
    "Defensive fix: address the root cause while preserving edge cases and error handling.",
    "Root-cause + regression-test fix: patch the buggy logic and add/update a targeted test if localized.",
    "Alternative clean fix: solve the issue cleanly using existing helpers or patterns in the localized code.",
)

_GENERATOR_SYSTEM_PROMPT = """You are an expert software engineer fixing a bug using ONLY the localized code regions provided.

Rules:
1. Output a valid unified git diff (`--- a/...`, `+++ b/...`, `@@ -start,count +start,count @@`).
2. Modify ONLY files present in the localized regions unless an obvious sibling test file was shown.
3. Keep the diff minimal, clean, and syntactically valid. Do not emit full-file rewrites.
4. Preserve all existing public APIs, error handling, and unrelated code.

Return ONLY a JSON object with this exact schema:
{
  "rationale": "1-2 sentence summary of the fix",
  "diff": "--- a/path/to/file.py\\n+++ b/path/to/file.py\\n@@ -10,4 +10,5 @@\\n..."
}"""


def jaccard_similarity(text_a: str, text_b: str) -> float:
    """Compute token-level Jaccard similarity J(a, b) per SWE-VERIFIER Section 3.2."""
    tokens_a = set(_TOKEN_RE.findall(text_a))
    tokens_b = set(_TOKEN_RE.findall(text_b))
    if not tokens_a and not tokens_b:
        return 1.0
    union = tokens_a | tokens_b
    return len(tokens_a & tokens_b) / len(union) if union else 0.0


def normalize_unified_diff(raw_diff: str) -> str:
    """Strip markdown fences and normalize line endings for a unified git diff."""
    cleaned = raw_diff.strip().replace("\r\n", "\n")
    match = _DIFF_BLOCK_RE.search(cleaned)
    if match:
        cleaned = match.group(1).strip()
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    return cleaned


def extract_diff_target_files(diff_text: str) -> list[str]:
    """Extract unique repository-relative modified file paths from unified diff headers."""
    files: list[str] = []
    for raw_path in _DIFF_FILE_RE.findall(diff_text):
        path = raw_path.strip()
        if path == "/dev/null":
            continue
        if path.startswith("b/"):
            path = path[2:]
        if path not in files:
            files.append(path)
    return files


def is_valid_unified_diff(diff_text: str, repo_root: str | None = None) -> bool:
    """Verify the diff has valid unified-diff headers, hunks, and in-repo target paths."""
    if not diff_text or "--- " not in diff_text or "+++ " not in diff_text:
        return False
    if not _HUNK_RE.search(diff_text):
        return False
    targets = extract_diff_target_files(diff_text)
    if not targets:
        return False
    if repo_root:
        for path in targets:
            # Allow existing repo files (or paths inside repo_root for new files).
            if normalize_repo_path(repo_root, path) is None:
                # Permit new file only if parent directory is inside repo_root.
                if ".." in path.split("/"):
                    return False
    return True


def _format_localized_context(localization: LocalizationResult) -> str:
    """Render ONLY Stage 1 localized line spans (no whole-repo stuffing)."""
    sections: list[str] = []
    for region in localization.regions:
        snippet = read_line_range(
            localization.repo_root,
            region.path,
            region.start_line,
            region.end_line,
        )
        header = (
            f"### [{region.rank}] {region.path}:{region.start_line}-{region.end_line} "
            f"(test={region.is_test_file}, symbols={region.symbols})"
        )
        sections.append(f"{header}\n{snippet}")
    return "\n\n".join(sections)


def _diff_edit_signature(diff_text: str) -> str:
    """Extract target file headers and changed (+/-) hunk lines for patch deduplication."""
    sig_lines: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith(("+++ ", "--- ")):
            sig_lines.append(line)
        elif line.startswith(("+", "-")):
            sig_lines.append(line)
    return "\n".join(sig_lines) if sig_lines else diff_text


class PatchGenerator:
    """Generates 3-4 candidate git diff patches scoped strictly to Stage 1 localized regions."""

    def __init__(self, settings: Settings, llm_client: HostedLLMClient | None = None) -> None:
        self.settings = settings
        self.llm_client = llm_client or HostedLLMClient(settings)

    def deduplicate_candidates(self, candidates: list[PatchCandidate]) -> list[PatchCandidate]:
        """Drop near-duplicate diffs with Jaccard similarity >= threshold before judging."""
        retained: list[tuple[PatchCandidate, str]] = []
        threshold = self.settings.jaccard_dedup_threshold
        for cand in candidates:
            sig = _diff_edit_signature(cand.diff)
            duplicate_of = next(
                (kept.candidate_id for kept, kept_sig in retained if jaccard_similarity(sig, kept_sig) >= threshold),
                None,
            )
            if duplicate_of is None:
                retained.append((cand, sig))
        return [cand for cand, _ in retained]

    async def generate_candidates(
        self,
        request: SolveRequest,
        localization: LocalizationResult,
    ) -> list[PatchCandidate]:
        """Generate up to N unique candidate unified diffs targeting localized line ranges."""
        if not localization.regions:
            return []

        context_text = _format_localized_context(localization)
        n = self.settings.num_candidates
        semaphore = asyncio.Semaphore(2)  # Gentle concurrency for free-tier RPM limits.

        async def _generate_one(idx: int) -> PatchCandidate | None:
            hint = _STRATEGY_HINTS[idx % len(_STRATEGY_HINTS)]
            temperature = min(0.8, 0.15 + idx * 0.18)
            user_prompt = (
                f"Issue Title: {request.issue_title}\n"
                f"Issue Description:\n{request.issue_description[:3000]}\n\n"
                f"Generation Strategy #{idx + 1}: {hint}\n\n"
                f"Localized Code Regions (1-indexed line numbers):\n{context_text}"
            )
            async with semaphore:
                try:
                    payload = await self.llm_client.complete_json(
                        system_prompt=_GENERATOR_SYSTEM_PROMPT,
                        user_prompt=user_prompt,
                        model=self.settings.generator_model,
                        temperature=temperature,
                        max_tokens=2048,
                    )
                except (LLMConfigurationError, ValueError, Exception) as exc:
                    logger.warning("Candidate %d generation failed: %s", idx + 1, exc)
                    return None

            diff_text = normalize_unified_diff(str(payload.get("diff", "")))
            if not is_valid_unified_diff(diff_text, localization.repo_root):
                logger.warning("Candidate %d produced invalid unified diff, skipping.", idx + 1)
                return None

            return PatchCandidate(
                candidate_id=f"cand-{idx + 1}",
                diff=diff_text,
                target_files=extract_diff_target_files(diff_text),
                rationale=str(payload.get("rationale", "")).strip(),
            )

        raw_results: Iterable[PatchCandidate | None] = await asyncio.gather(
            *(_generate_one(i) for i in range(n))
        )
        valid_candidates = [c for c in raw_results if c is not None]
        return self.deduplicate_candidates(valid_candidates)
