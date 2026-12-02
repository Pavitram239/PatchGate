export interface SolveRequest {
  repo_path_or_url: string;
  issue_title: string;
  issue_description: string;
  base_commit?: string | null;
  test_command: string;
}

export interface CodeRegion {
  path: string;
  start_line: number;
  end_line: number;
  rank: number;
  score: number;
  symbols: string[];
  is_test_file: boolean;
  reason: string;
}

export interface LocalizationResult {
  regions: CodeRegion[];
  total_lines: number;
  line_budget: number;
  search_queries_used: string[];
  repo_root: string;
}

export interface PatchCandidate {
  candidate_id: string;
  diff: string;
  target_files: string[];
  rationale: string;
  deduped_against?: string | null;
}

export interface ChecklistItemScore {
  item_id: number;
  criterion: string;
  weight: "must" | "should" | "nice";
  score: number;
  reasoning: string;
}

export interface PatchVerificationScore {
  candidate_id: string;
  root_cause_alignment: number;
  edge_case_coverage: number;
  regression_risk: number;
  checklist_scores: ChecklistItemScore[];
  overall_score: number;
  reasoning: string;
  selected_for_sandbox: boolean;
}

export interface SandboxResult {
  candidate_id: string;
  applied_cleanly: boolean;
  tests_passed: boolean;
  exit_code: number;
  stdout: string;
  stderr: string;
  duration_sec: number;
}

export interface SolveResponse {
  status: "solved" | "unsolved" | "scaffold_only";
  localization: LocalizationResult;
  candidates: PatchCandidate[];
  verification_scores: PatchVerificationScore[];
  sandbox_results: SandboxResult[];
  selected_patch: PatchCandidate | null;
  notes: string;
}

export interface HealthResponse {
  status: "ok" | "degraded";
  app_name: string;
  version: string;
  gpu_free: boolean;
  docker_available: boolean;
  docker_detail: string;
  llm_provider: string;
}
