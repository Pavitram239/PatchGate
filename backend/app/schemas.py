"""Pydantic schemas shared across PatchGate's 3-stage pipeline and API."""

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class SolveRequest(BaseModel):
    """Input payload describing a repository and target GitHub issue."""

    repo_path_or_url: str = Field(
        ...,
        description="Local path to a git repository checkout or a GitHub HTTPS URL.",
    )
    issue_title: str = Field(..., min_length=1, description="Short issue title.")
    issue_description: str = Field(..., min_length=1, description="Full issue body / reproduction details.")
    base_commit: str | None = Field(
        default=None,
        description="Optional git commit/branch/tag to inspect and patch against.",
    )
    test_command: str = Field(
        default="pytest",
        description="Test command executed inside the isolated CPU Docker sandbox.",
    )


class CodeRegion(BaseModel):
    """A 1-indexed closed line interval within a repository-relative file (SWE-Explore contract)."""

    path: str = Field(..., description="Normalized repository-relative POSIX path.")
    start_line: int = Field(..., ge=1, description="1-indexed inclusive start line.")
    end_line: int = Field(..., ge=1, description="1-indexed inclusive end line.")
    rank: int = Field(default=1, ge=1, description="1-indexed relevance rank.")
    score: float = Field(default=0.0, ge=0.0, description="Explorer relevance score.")
    symbols: list[str] = Field(default_factory=list, description="AST symbols overlapping this region.")
    is_test_file: bool = Field(default=False, description="Whether this region belongs to a test file.")
    reason: str = Field(default="", description="Brief rationale for why this region was selected.")

    @model_validator(mode="after")
    def _validate_interval(self) -> "CodeRegion":
        if self.end_line < self.start_line:
            raise ValueError(f"end_line ({self.end_line}) must be >= start_line ({self.start_line})")
        return self

    @property
    def line_count(self) -> int:
        """Number of lines covered by this closed interval."""
        return self.end_line - self.start_line + 1


class LocalizationResult(BaseModel):
    """Stage 1 output: ranked line regions under a fixed line budget."""

    regions: list[CodeRegion] = Field(default_factory=list)
    total_lines: int = Field(default=0, ge=0)
    line_budget: int = Field(default=500, ge=1)
    search_queries_used: list[str] = Field(default_factory=list)
    repo_root: str = ""


class PatchCandidate(BaseModel):
    """Stage 2 output: a single candidate unified git diff targeting localized regions."""

    candidate_id: str = Field(..., description="Unique identifier, e.g. 'cand-1'.")
    diff: str = Field(..., description="Unified git diff patch text.")
    target_files: list[str] = Field(default_factory=list)
    rationale: str = Field(default="", description="Generator's brief explanation of the fix.")
    deduped_against: str | None = Field(
        default=None,
        description="If dropped as a near-duplicate (Jaccard >= threshold), the retained candidate_id.",
    )


class ChecklistItemScore(BaseModel):
    """Individual weighted rubric criterion and score from SWE-VERIFIER Joint-Rubric prompt."""

    item_id: int = Field(..., ge=1)
    criterion: str
    weight: Literal["must", "should", "nice"]
    score: float = Field(..., ge=0.0, le=1.0)
    reasoning: str


class PatchVerificationScore(BaseModel):
    """Stage 3a output: Joint-Rubric evaluation and sandbox gating decision for one candidate."""

    candidate_id: str
    root_cause_alignment: float = Field(..., ge=0.0, le=1.0)
    edge_case_coverage: float = Field(..., ge=0.0, le=1.0)
    regression_risk: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Estimated regression risk (0.0 = minimal risk, 1.0 = high risk).",
    )
    checklist_scores: list[ChecklistItemScore] = Field(default_factory=list)
    overall_score: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Calibrated 0.00-1.00 SWE-VERIFIER score.",
    )
    reasoning: str = Field(default="", description="Standalone candidate-local rubric justification.")
    selected_for_sandbox: bool = Field(
        default=False,
        description="True only for top-ranked patches that pass gating for Docker execution.",
    )


class SandboxResult(BaseModel):
    """Stage 3b output: isolated CPU Docker pytest execution result."""

    candidate_id: str
    applied_cleanly: bool
    tests_passed: bool
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_sec: float = Field(default=0.0, ge=0.0)


class SolveResponse(BaseModel):
    """Full end-to-end PatchGate trace across Localization, Generation, Gating, and Sandbox."""

    status: Literal["solved", "unsolved", "scaffold_only"]
    localization: LocalizationResult
    candidates: list[PatchCandidate] = Field(default_factory=list)
    verification_scores: list[PatchVerificationScore] = Field(default_factory=list)
    sandbox_results: list[SandboxResult] = Field(default_factory=list)
    selected_patch: PatchCandidate | None = None
    notes: str = ""


class HealthResponse(BaseModel):
    """Health check response reporting Python, Docker daemon, and GPU-free status."""

    status: Literal["ok", "degraded"]
    app_name: str
    version: str
    gpu_free: bool = True
    docker_available: bool
    docker_detail: str
    llm_provider: str
