# PatchGate

**100% GPU-free, end-to-end automated issue resolution** built with **FastAPI**, **Pydantic v2**, **CPU-only Docker**, and **React (Vite + TypeScript)**.

PatchGate takes a repository (local path or GitHub URL) and a natural-language issue description, and resolves the bug through a **3-stage research-grounded pipeline** inspired by **SWE-Explore** (`docs/2606.07297v1.pdf`) and **SWE-VERIFIER** (`docs/2610.30284v1.pdf`).

---

## Architecture & Pipeline

1. **Stage 1 — Coarse-to-Fine Localization (`backend/app/pipeline/explorer.py` + `backend/app/tools/repo_tools.py`)**
   - Builds a repository directory map, searches code with `ripgrep` (falling back to Python `re` when `rg` is absent), and extracts exact enclosing functions/classes via Python `ast`.
   - Surfaces matching test files alongside implementation files and returns up to `K=5` `(path, start_line, end_line)` regions within a strict `B=500` line budget.

2. **Stage 2 — Multi-Patch Generation (`backend/app/pipeline/generator.py`)**
   - Sends **only** the localized line regions (no whole-repo prompt stuffing) to a hosted LLM API.
   - Generates `3–4` strategy-diversified unified `git diff` candidates, validates diff headers/hunks, and drops near-duplicates using token-level Jaccard similarity (`J >= 0.80`).

3. **Stage 3a — Joint-Rubric Judge & Gating (`backend/app/pipeline/verifier.py`)**
   - Generates an issue-specific weighted checklist (`must | should | nice`), evaluates each unique diff independently (`0.00–1.00` calibrated scoring), and enforces preservation constraints (`must` failures cap score at `0.45`).
   - Gates expensive test execution to **only the top 1–2 ranked candidates** clearing `RUBRIC_GATE_THRESHOLD`.

4. **Stage 3b — Isolated CPU Docker Sandbox (`backend/app/pipeline/sandbox.py`)**
   - Packages the repository and candidate diff into an ephemeral, offline (`--network=none`), memory- and CPU-capped container (`patchgate-sandbox:latest`).
   - Runs `git apply --check`, `git apply`, and `pytest` without touching or executing untrusted code on the host OS.

---

## Project Structure

```text
PatchGate/
├── GEMINI.md                        # Architecture guide & milestone plan
├── README.md
├── docs/
│   ├── 2606.07297v1.pdf             # SWE-Explore paper
│   ├── 2610.30284v1.pdf             # SWE-VERIFIER paper
│   └── paper_notes.md               # Extracted exploration heuristics & rubric criteria
├── backend/
│   ├── Dockerfile.sandbox           # CPU-only sandbox image (python:3.12-slim + git + pytest)
│   ├── requirements.txt
│   ├── .env.example
│   ├── app/
│   │   ├── main.py                  # FastAPI API (/health, /api/v1/solve)
│   │   ├── config.py                # Typed pydantic-settings config
│   │   ├── llm_client.py            # Async client for OpenAI, OpenRouter/Groq/Gemini, Anthropic
│   │   ├── schemas.py               # Pydantic v2 models across Stages 1-3
│   │   ├── tools/repo_tools.py      # Workspace manager, dir map, AST symbols, search
│   │   └── pipeline/
│   │       ├── explorer.py          # Stage 1 localizer
│   │       ├── generator.py         # Stage 2 diff generator + Jaccard dedup
│   │       ├── verifier.py          # Stage 3a Joint-Rubric judge & gating
│   │       └── sandbox.py           # Stage 3b isolated CPU Docker runner
│   ├── benchmarks/run_eval.py       # SWE-Explore & downstream resolve evaluation harness
│   └── tests/                       # Pytest unit & API integration tests
└── frontend/                        # React + Vite + TypeScript dashboard
```

---

## Quickstart

### 1. Backend Setup
```powershell
cd backend
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

Edit `backend/.env` and set your hosted LLM API key (`OpenRouter`, `Groq`, `Google AI Studio / Gemini`, `OpenAI`, or `Anthropic`). For OpenRouter free-tier models:
```env
LLM_PROVIDER=openai_compatible
LLM_API_KEY=your-openrouter-key
LLM_BASE_URL=https://openrouter.ai/api/v1
GENERATOR_MODEL=nvidia/nemotron-3.5-lightning:free
VERIFIER_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free
SANDBOX_IMAGE=patchgate-sandbox:latest
```

### 2. Build the CPU Docker Sandbox Image
Make sure **Docker Desktop** is running, then build the sandbox image from the workspace root:
```powershell
docker build -t patchgate-sandbox:latest -f backend/Dockerfile.sandbox backend
```

### 3. Run the Backend & Frontend
Terminal 1 (FastAPI):
```powershell
cd backend
.\venv\Scripts\Activate.ps1
uvicorn app.main:app --reload --port 8000
```

Terminal 2 (React UI):
```powershell
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173`. You can click **Load Demo Trace** to inspect a sample 3-stage run immediately, or submit a repository path / GitHub URL and issue to run the live pipeline.

---

## API Endpoints

- `GET /health` — Reports API status, `gpu_free: true`, configured LLM provider, and CPU Docker daemon availability.
- `POST /api/v1/solve` — Runs Stages 1 → 2 → 3a → 3b and returns localized regions, candidate diffs, weighted rubric scores, sandbox test logs, and the winning patch.

---

## Running Tests & Benchmarks

Run the backend test suite from the workspace root:
```powershell
$env:PYTHONPATH="backend"
pytest -v backend/tests/
```

Run the benchmark harness on a JSONL dataset:
```powershell
$env:PYTHONPATH="backend"
python backend/benchmarks/run_eval.py --dataset path/to/eval.jsonl --budget 500 --mode exploration
```
