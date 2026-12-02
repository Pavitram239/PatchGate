# PatchGate — Project Guide & Architecture (`GEMINI.md`)

> **Core Constraint:** **100% GPU-free.** PatchGate runs entirely on CPU hardware using hosted LLM APIs (OpenAI / Anthropic / Gemini / OpenAI-compatible endpoints) and isolated CPU-only Docker containers. Never introduce local PyTorch/CUDA weights, vLLM, or GPU dependencies.

---

## 1. Overview
**PatchGate** is an end-to-end developer tool that takes a GitHub repository (local path or remote URL) and a natural-language issue description, and resolves the issue via a **3-stage research-grounded pipeline**:

1. **Stage 1 — Coarse-to-Fine Localization** (`backend/app/pipeline/explorer.py`, inspired by *SWE-Explore*):
   - Builds a repository directory map, extracts Python symbols and exact line spans via `ast`, and runs `ripgrep` (`rg` with `git grep` / Python `re` fallback).
   - Emits a ranked list of up to `K=5` `(file_path, start_line, end_line)` regions within a strict line budget (`B=500`), prioritizing both implementation spans and relevant test files.
2. **Stage 2 — Multi-Patch Generation** (`backend/app/pipeline/generator.py`):
   - Targets only the localized line regions (no whole-repo prompt stuffing) via hosted LLM APIs.
   - Generates `3–4` candidate `git diff` patches and deduplicates near-identical candidates using token-level Jaccard similarity (`J(a, b) >= 0.8`).
3. **Stage 3 — Rubric Gating & Selective Sandbox Execution** (`backend/app/pipeline/verifier.py` + `sandbox.py`, inspired by *SWE-VERIFIER*):
   - Evaluates all unique candidate patches using a **Joint-Rubric LLM judge** (checklist criteria weighted `must|should|nice`, root-cause alignment, edge-case preservation, regression risk, and `0.00–1.00` calibrated scoring).
   - Gates expensive test execution: runs `pytest` inside an isolated, network-disabled **CPU Docker** container **only on the top 1–2 ranked patches**.

---

## 2. Tech Stack
- **Backend API:** Python 3.12+, `FastAPI`, `Pydantic v2`, `pydantic-settings`, `httpx`
- **Hosted LLM Clients:** `openai`, `anthropic` (configurable via `.env`)
- **Repository & AST Analysis:** `ast` (stdlib), `ripgrep` (`rg`, with `git grep` / `re` fallback), `git`
- **Sandbox Execution:** `docker` Python SDK + CPU-only Docker containers (`--network=none`, memory/CPU capped) + `pytest`
- **Frontend (Planned Phase 5):** `React` (Vite + TypeScript)

---

## 3. Repository Structure
```text
PatchGate/
├── GEMINI.md                        # Architecture, constraints, and milestone plan
├── docs/
│   ├── 2606.07297v1.pdf             # SWE-Explore paper
│   ├── 2610.30284v1.pdf             # SWE-VERIFIER paper
│   └── paper_notes.md               # Extracted exploration heuristics & rubric criteria
└── backend/
    ├── requirements.txt
    ├── .env.example
    ├── app/
    │   ├── main.py                  # FastAPI entrypoint (/health, /api/v1/solve)
    │   ├── config.py                # Typed Settings via pydantic-settings
    │   ├── schemas.py               # Pydantic models for Stages 1-3
    │   ├── tools/
    │   │   └── repo_tools.py        # Directory tree, AST symbol map, rg search, line reader
    │   └── pipeline/
    │       ├── explorer.py          # Stage 1: Coarse-to-fine localization
    │       ├── generator.py         # Stage 2: Multi-patch diff generation + Jaccard dedup
    │       ├── verifier.py          # Stage 3a: Joint-Rubric LLM judge & gating
    │       └── sandbox.py           # Stage 3b: CPU Docker isolated pytest runner
    └── benchmarks/
        └── run_eval.py              # Upstream exploration & downstream resolve eval harness
```

---

## 4. Milestone Plan
- **Phase 1 — Foundation & Scaffold (Current):**
  - Organize papers in `docs/`, extract heuristics & rubrics into `docs/paper_notes.md`, create `GEMINI.md`, scaffold `backend/` modules and schemas, verify Python & Docker environment.
- **Phase 2 — Stage 1 Localization (`explorer.py` + `repo_tools.py`):**
  - Implement repo cloning/checkout management, AST symbol indexing, ripgrep/fallback search, and LLM-guided coarse-to-fine region ranking (`K=5`, `B=500`).
  - Unit test localization metrics (`HitFile`, `HitRegion`, `nDCG@500`, `CtxEff`, `FUH`).
- **Phase 3 — Stage 2 Generation & Stage 3 Rubric Gating (`generator.py` + `verifier.py`):**
  - Implement targeted unified-diff generation (`3–4` candidates), Jaccard deduplication (`0.8`), and Joint-Rubric LLM verification with `0.00–1.00` score calibration.
- **Phase 4 — CPU Docker Sandbox & Benchmark Harness (`sandbox.py` + `run_eval.py`):**
  - Implement ephemeral CPU Docker container lifecycle (`git apply --check`, `git apply`, `pytest`), selective top-`N` execution (`N <= 2`), and end-to-end benchmark evaluation.
- **Phase 5 — React Developer UI:**
  - Build a React dashboard displaying localized code spans, candidate diffs, rubric checklist scores, and live sandbox `pytest` output.

---

## 5. Engineering Conventions
- Keep all paths repo-relative and line intervals **1-indexed and closed** `[start_line, end_line]`.
- Never execute untrusted repository code or candidate patches on the host OS — all `pytest` runs must happen inside isolated CPU Docker containers.
- Preserve strict `Pydantic` typing across pipeline stage boundaries so every intermediate artifact (localized regions, candidate diffs, rubric checklists, sandbox logs) is inspectable in the API and UI.
