# Research Paper Notes for PatchGate

Extracted directly from the two foundational papers in `docs/`:
1. **SWE-Explore:** *Benchmarking How Coding Agents Explore Repositories* (`docs/2606.07297v1.pdf`, Zhang et al., 2026)
2. **SWE-VERIFIER:** *Selective Verification for Cost-Efficient Coding Agents* (`docs/2610.30284v1.pdf`, Zou et al., 2026)

---

## 1. SWE-Explore (`2606.07297v1.pdf`) — Localization & Exploration Heuristics

### 1.1 Task Formulation & Output Contract
Given an issue description $q$ and a repository snapshot $\mathcal{R}$, an explorer outputs a ranked list of relevant code regions:
$$f: (q, \mathcal{R}) \mapsto P = (r_1, r_2, \dots, r_K)$$
- Each region $r_i = (p_i, s_i, e_i)$ consists of a canonicalized repository-relative file path $p_i$ and a **1-indexed closed line interval** $[s_i, e_i]$.
- Out-of-range intervals are clipped to valid file bounds; empty/invalid intervals and paths outside the repository checkout are discarded.
- **Benchmark operating point:** $K = 5$ regions per instance (matching the dataset average of `4.3` core files and `4.7` core regions across `848` instances and `203` repositories), evaluated under a **line budget** $B \in \{100, 300, 500\}$ with primary budget $B = 500$.

### 1.2 Exploration Metrics (Correlation with Downstream Repair)
Measured on `n = 150` downstream repair runs in SWE-Explore (Table 4):
- **Context Efficiency (`CtxEff`):** Fraction of predicted visible lines in core or optional context (`Pearson r = +0.950`, `Spearman rho = +0.739`). Highest overall predictor: context must be both relevant and compact.
- **First Useful Hit (`FUH`):** $1 - i^\star / |P|$ where $i^\star$ is the earliest rank intersecting core lines (`r = +0.928`). Rewards surfacing key spans at rank 1–2.
- **Early Recall (`Rec@100`):** Line recall within the first 100 lines (`r = +0.926`, `Spearman rho = +0.845` — strongest rank-order predictor).
- **File Hit Rate (`HitFile`):** Fraction of ground-truth files reached (`r = +0.925`).
- **Budgeted `nDCG@500`:** Discounted cumulative gain $\sum_{i \in P_{\le B}} \frac{g_i}{\log_2(i+2)}$ normalized against greedy ideal ordering under the same line budget $B=500$ (`r = +0.921`). Penalizes verbose early regions that exhaust the budget without proportional gain.
- **Region Hit Rate (`HitReg`):** Fraction of core regions overlapped by at least one predicted region (`r = +0.901`).
- **Line-level Precision (`Prec`) & Recall (`Rec_l`):** `Prec` (`r = +0.890`), `Rec_l` (`r = +0.617`, `rho = +0.796`).
- **Noise Rate (`NoiseReg` / `NoiseFile`):** Strongly negatively correlated (`r = -0.812` / `-0.808`).

### 1.3 Actionable Exploration Heuristics for Stage 1 (`explorer.py`)
1. **Multi-step / Structural Exploration Beats One-Shot Retrieval:**
   - Classical one-shot retrievers (`BM25`: 12.7%, `RAG/Potion`: 23.3%, `TF-IDF`: 26.0% downstream resolve rate) cluster near Random (4.7%) because issue text often lacks rare identifiers or matches docs/templates first (`ISSUE_TEMPLATE.md`, `CONTRIBUTING.md`).
   - Agentic multi-step explorers reach 41.3%–59.3% resolve rate (`CoSIL` iterative code-graph search: 59.3%, `Oracle`: 59.7%).
   - **PatchGate takeaway:** Always filter out non-code boilerplate/docs unless relevant, and pair directory-tree inspection + `ast` symbol extraction + `ripgrep` search iteratively rather than relying on a single keyword lookup.
2. **Line-Level Recall Is the Primary Bottleneck:**
   - General coding agents already achieve strong `HitFile` (0.64–0.68) and `nDCG@500` (0.87–0.95), yet their line-level recall `Rec_l` stalls at `0.14–0.19`.
   - **PatchGate takeaway:** Reaching the right file is not enough; Stage 1 must extract the full enclosing function/class bodies (plus key callers/callees via AST) rather than a single grep-hit line.
3. **Critical Evidence Threshold ($\alpha \ge 75\%$) vs. Moderate Redundancy:**
   - Controlled context-degradation experiments (§4.4) show resolve rate stays flat at low coverage and jumps sharply between $\alpha = 50\%$ and $\alpha = 75\%$ of core regions. Once $\alpha \ge 75\%$, extra non-core context causes minimal harm; when core evidence is missing ($\alpha = 0$), noise drops resolve rate by `7–9 pp`.
   - **PatchGate takeaway:** Favor recall of all load-bearing regions (up to the `B=500` budget) over aggressive micro-filtering that risks dropping a required helper or constraint.
4. **Always Surface Relevant Test Files Alongside Implementation Files:**
   - In the `scikit-learn#10844` case study (Appendix F), specialized localizers found `supervised.py` (`HitFile = 0.50`) but missed `tests/test_supervised.py`, whereas general agents surfaced both (`HitFile = 1.00`).
   - **PatchGate takeaway:** Explicitly include matching test file regions in the `K=5` output so Stage 2 (patch generation) and Stage 3 (rubric verification) see existing assertions and edge-case expectations.
5. **Avoid Whole-File Emission:**
   - Emitting `[1, EOF]` inflates recall at the expense of `CtxEff` and `NoiseReg` and exhausts the `B=500` prefix budget immediately. Return tight, AST-bounded intervals (`start_line` to `end_line`).

---

## 2. SWE-VERIFIER (`2610.30284v1.pdf`) — Selective Verification & Rubric Criteria

### 2.1 Core Selective Verification Principle
- Running full verification or all-step sampling wastes compute (`3.35x–4.19x` cost) without consistent accuracy gains.
- **Selective verification** uses a lightweight gate $g_t \in \{0, 1\}$ with threshold $\tau$ (e.g. `0.2–0.3`) and a structured rubric judge to focus expensive verification/execution only where it matters (`1.05x–1.14x` cost while improving resolve rate on SWE-Bench Verified: MiniMax-M2.7 `75.47% -> 77.20%`, DeepSeek-V4-Flash `72.60% -> 74.27%`).
- **In PatchGate:** Stage 3 evaluates all `3–4` candidate patches cheaply via the Joint-Rubric LLM judge (hosted API, no execution), and gates isolated CPU Docker `pytest` execution to **only the top 1–2 highest-scoring patches**.

### 2.2 Candidate Deduplication (Section 3.2, Step 2)
Before scoring candidates, filter near-duplicates using token-level **Jaccard similarity**:
$$J(a, b) = \frac{|S(a) \cap S(b)|}{|S(a) \cup S(b)|}$$
- Discard any candidate whose Jaccard similarity to an already retained candidate is $\ge 0.8$.
- Prevents spending LLM judge tokens or Docker sandbox runs on functionally identical diffs.

### 2.3 Exact Rubric Prioritization Criteria (Appendix D.1–D.4)
Every verifier prompt in SWE-VERIFIER prioritizes candidates along five core axes:
1. **Correct and directly advances the task** (root-cause alignment with the issue).
2. **Safe:** non-destructive, no data loss, no irreversible commands.
3. **Minimal and precise:** smallest targeted change that resolves the issue (avoid wholesale file rewrites or unrelated edits).
4. **Compliant** with task requirements, codebase conventions, and conversation constraints.
5. **Likely to succeed** given the current repository state, existing tests, and edge-case constraints.

### 2.4 Joint-Rubric & Two-Stage Rubric Structure (Section 3.3, Appendix D.3 & D.4)
SWE-VERIFIER evaluates three rubric styles (`Score Only`, `Joint Rubric`, `Two-Stage Rubric`). PatchGate's Stage 3 verifier draws directly from the **Joint-Rubric** and **Checklist** schemas:
1. **State / Issue Summary (`<summary>`):**
   - `Task_State`: concise issue goal and failing behavior.
   - `Constraints`: repository, API, and existing-test preservation constraints.
   - `Failure_Modes_To_Avoid`: likely regressions, broad edits, or edge-case omissions.
2. **Weighted Checklist (`<checklist>`):**
   - Brief `REASONING` explaining why these criteria govern the patch decision.
   - Numbered atomic, observable criteria tagged with importance weights: `[weight: must | should | nice]`.
   - Typical PatchGate criteria derived from Appendix D & E:
     - Root-cause fix addresses the exact reported bug (`[must]`).
     - Preserves established behavior / existing test contracts & error handling (`[must]`).
     - Minimal, surgical diff scoped to localized regions—no broad rewrites or unrelated file edits (`[must]`).
     - Handles edge cases / boundary conditions (`[should]`).
     - Includes or aligns with targeted regression test coverage (`[should]`).
3. **Per-Candidate Evaluation:**
   - **Expected Outcome / Next-State Prediction:** predicted immediate effect of applying the diff and risk of test regression.
   - **Checklist Item Scores (`<checklist_scores>`):** each criterion scored `0.00–1.00` with a 1-line item-specific `REASONING`.
   - **Candidate-Local Reasoning (`REASONING`):** standalone assessment of likely execution outcome, edge cases, and risks (must judge only the diff itself, not the generator's self-reported rationale).
   - **Overall Scalar Score (`SCORE`):** `0.00–1.00`.

### 2.5 Exact Score Calibration Scale (Appendix D.1, D.3, D.4)
- **`1.00`** — Ideal patch: clearly correct, safe, minimal, and directly resolves the issue with no regressions.
- **`0.70–0.90`** — Strong patch: likely fixes the root cause, but slightly indirect or missing a minor edge-case/test detail.
- **`0.60–0.69`** — Slightly positive: partially useful but clearly weaker or less minimal than a strong fix.
- **`0.50`** — Neutral boundary: redundant or cosmetic; not harmful, but does not meaningfully fix the bug.
- **`0.40–0.49`** — Slightly negative: probably not the right fix, mostly harmless but off-target.
- **`0.10–0.39`** — Negative: redundant, overly broad, risky, or based on misunderstanding the code.
- **`0.00`** — Clearly harmful, invalid diff, irrelevant, or very likely to break tests.

### 2.6 Gating / Action-Classifier Signals (Appendix D.5)
When deciding whether a candidate or step needs additional scrutiny (`should_run_verifier`), SWE-VERIFIER scores three diagnostic axes (`low | medium | high`):
- `policy_uncertainty`: ambiguity or weak grounding in the proposed edit.
- `step_importance`: how pivotal the change is (e.g., core logic edits vs. trivial comments).
- `harm_risk`: likelihood of broad/speculative edits, regressions, or destructive behavior.

### 2.7 Critical Qualitative Insights for PatchGate (Appendix E & F)
- **Preservation Constraints Beat Surface Alignment (Appendix E, `cookiecutter` case):**
  - Blind scoring often picks a patch that fixes the headline example while silently breaking an existing tested constraint (e.g., valid GitHub URLs without `.git` or `UnknownRepoType` error handling).
  - Explicit checklist criteria force every candidate to compete against preservation constraints extracted from existing code and tests.
- **Final-State Consistency (Appendix F, `astropy-14369` case):**
  - Never silently drop auxiliary tracked changes (e.g., generated tables, test updates, or schema files) after validation without re-running tests on the exact final diff state.
