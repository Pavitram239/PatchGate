import type { SolveRequest, SolveResponse } from "./types";

export const DEMO_REQUEST: SolveRequest = {
  repo_path_or_url: "https://github.com/example/pricing-lib",
  issue_title: "apply_discount subtracts pct instead of percentage",
  issue_description:
    "Calling apply_discount(200.0, 10.0) returns 190.0 instead of 180.0. Existing validation for pct < 0 or pct > 100 must continue raising ValueError.",
  base_commit: "",
  test_command: "pytest -q",
};

export const DEMO_RESPONSE: SolveResponse = {
  status: "solved",
  localization: {
    repo_root: "/workspace/pricing-lib",
    total_lines: 12,
    line_budget: 500,
    search_queries_used: ["apply_discount", "ValueError", "test_apply_discount"],
    regions: [
      {
        path: "src/pricing.py",
        start_line: 1,
        end_line: 7,
        rank: 1,
        score: 2.2,
        symbols: ["apply_discount"],
        is_test_file: false,
        reason: "Matched 'apply_discount' inside function apply_discount",
      },
      {
        path: "tests/test_pricing.py",
        start_line: 1,
        end_line: 5,
        rank: 2,
        score: 1.45,
        symbols: ["test_apply_discount"],
        is_test_file: true,
        reason: "Related test file covering localized implementation",
      },
    ],
  },
  candidates: [
    {
      candidate_id: "cand-1",
      target_files: ["src/pricing.py"],
      rationale: "Compute percentage discount as price * (1 - pct / 100) while preserving bounds check.",
      diff: `--- a/src/pricing.py
+++ b/src/pricing.py
@@ -1,7 +1,7 @@
 def apply_discount(price: float, pct: float) -> float:
     if pct < 0 or pct > 100:
         raise ValueError("invalid pct")
-    return price - pct
+    return price * (1 - pct / 100)
`,
    },
    {
      candidate_id: "cand-2",
      target_files: ["src/pricing.py", "tests/test_pricing.py"],
      rationale: "Fix percentage formula and add boundary assertion for 0% and 100%.",
      diff: `--- a/src/pricing.py
+++ b/src/pricing.py
@@ -1,7 +1,7 @@
 def apply_discount(price: float, pct: float) -> float:
     if pct < 0 or pct > 100:
         raise ValueError("invalid pct")
-    return price - pct
+    return price - (price * pct / 100.0)
--- a/tests/test_pricing.py
+++ b/tests/test_pricing.py
@@ -3,3 +3,5 @@
 def test_apply_discount():
     assert apply_discount(200.0, 10.0) == 180.0
+    assert apply_discount(200.0, 0.0) == 200.0
+    assert apply_discount(200.0, 100.0) == 0.0
`,
    },
    {
      candidate_id: "cand-3",
      target_files: ["src/pricing.py"],
      rationale: "Drop ValueError check and clamp pct silently.",
      diff: `--- a/src/pricing.py
+++ b/src/pricing.py
@@ -1,7 +1,6 @@
 def apply_discount(price: float, pct: float) -> float:
-    if pct < 0 or pct > 100:
-        raise ValueError("invalid pct")
-    return price - pct
+    clamped = max(0.0, min(100.0, pct))
+    return price * (1 - clamped / 100)
`,
    },
  ],
  verification_scores: [
    {
      candidate_id: "cand-1",
      root_cause_alignment: 0.98,
      edge_case_coverage: 0.92,
      regression_risk: 0.05,
      overall_score: 0.97,
      selected_for_sandbox: true,
      reasoning:
        "Minimal single-line fix addressing the percentage formula directly while preserving ValueError validation.",
      checklist_scores: [
        {
          item_id: 1,
          criterion: "Fixes percentage calculation in apply_discount",
          weight: "must",
          score: 1.0,
          reasoning: "Correctly computes price * (1 - pct / 100).",
        },
        {
          item_id: 2,
          criterion: "Preserves ValueError for out-of-range pct",
          weight: "must",
          score: 1.0,
          reasoning: "Bounds check remains intact.",
        },
        {
          item_id: 3,
          criterion: "Minimal diff scoped to localized spans",
          weight: "should",
          score: 0.95,
          reasoning: "One-line surgical modification.",
        },
      ],
    },
    {
      candidate_id: "cand-2",
      root_cause_alignment: 0.95,
      edge_case_coverage: 0.96,
      regression_risk: 0.08,
      overall_score: 0.93,
      selected_for_sandbox: true,
      reasoning:
        "Fixes the discount calculation and expands boundary test coverage cleanly without regressions.",
      checklist_scores: [
        {
          item_id: 1,
          criterion: "Fixes percentage calculation in apply_discount",
          weight: "must",
          score: 1.0,
          reasoning: "Subtracts (price * pct / 100.0).",
        },
        {
          item_id: 2,
          criterion: "Preserves ValueError for out-of-range pct",
          weight: "must",
          score: 1.0,
          reasoning: "Validation logic preserved.",
        },
        {
          item_id: 3,
          criterion: "Minimal diff scoped to localized spans",
          weight: "should",
          score: 0.85,
          reasoning: "Includes helpful 0%/100% test assertions.",
        },
      ],
    },
    {
      candidate_id: "cand-3",
      root_cause_alignment: 0.70,
      edge_case_coverage: 0.40,
      regression_risk: 0.85,
      overall_score: 0.35,
      selected_for_sandbox: false,
      reasoning:
        "Removes the required ValueError check and silently clamps invalid pct values, violating preservation constraints.",
      checklist_scores: [
        {
          item_id: 1,
          criterion: "Fixes percentage calculation in apply_discount",
          weight: "must",
          score: 0.9,
          reasoning: "Formula is fixed.",
        },
        {
          item_id: 2,
          criterion: "Preserves ValueError for out-of-range pct",
          weight: "must",
          score: 0.0,
          reasoning: "Deletes ValueError check; gated out.",
        },
        {
          item_id: 3,
          criterion: "Minimal diff scoped to localized spans",
          weight: "should",
          score: 0.6,
          reasoning: "Modifies unrelated error semantics.",
        },
      ],
    },
  ],
  sandbox_results: [
    {
      candidate_id: "cand-1",
      applied_cleanly: true,
      tests_passed: true,
      exit_code: 0,
      duration_sec: 1.42,
      stdout: "2 passed in 0.04s",
      stderr: "",
    },
    {
      candidate_id: "cand-2",
      applied_cleanly: true,
      tests_passed: true,
      exit_code: 0,
      duration_sec: 1.51,
      stdout: "4 passed in 0.05s",
      stderr: "",
    },
  ],
  selected_patch: {
    candidate_id: "cand-1",
    target_files: ["src/pricing.py"],
    rationale: "Compute percentage discount as price * (1 - pct / 100) while preserving bounds check.",
    diff: `--- a/src/pricing.py
+++ b/src/pricing.py
@@ -1,7 +1,7 @@
 def apply_discount(price: float, pct: float) -> float:
     if pct < 0 or pct > 100:
         raise ValueError("invalid pct")
-    return price - pct
+    return price * (1 - pct / 100)
`,
  },
  notes: "Demo trace loaded locally.",
};
