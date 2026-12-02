"""FastAPI entrypoint for PatchGate."""

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.pipeline.explorer import Localizer
from app.pipeline.generator import PatchGenerator
from app.pipeline.sandbox import DockerSandbox
from app.pipeline.verifier import RubricVerifier
from app.schemas import HealthResponse, SolveRequest, SolveResponse

settings = get_settings()

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="100% GPU-free automated issue localization, multi-patch generation, rubric gating, and CPU Docker verification.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health", response_model=HealthResponse)
def health_check() -> HealthResponse:
    """Return service health and CPU Docker daemon availability."""
    sandbox = DockerSandbox(settings=settings)
    docker_ok, docker_detail = sandbox.check_daemon()
    return HealthResponse(
        status="ok" if docker_ok else "degraded",
        app_name=settings.app_name,
        version=settings.app_version,
        gpu_free=True,
        docker_available=docker_ok,
        docker_detail=docker_detail,
        llm_provider=settings.llm_provider,
    )


@app.post("/api/v1/solve", response_model=SolveResponse)
async def solve_issue(request: SolveRequest) -> SolveResponse:
    """Run PatchGate's 3-stage pipeline: Localize -> Generate -> Rubric Gate -> Selective CPU Sandbox."""
    explorer = Localizer(settings=settings)
    generator = PatchGenerator(settings=settings)
    verifier = RubricVerifier(settings=settings)
    sandbox = DockerSandbox(settings=settings)

    try:
        localization = await explorer.localize(request)
        candidates = await generator.generate_candidates(request, localization)
        scores = await verifier.score_and_gate(request, localization, candidates)
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc

    cand_by_id = {c.candidate_id: c for c in candidates}
    gated_candidates = [
        cand_by_id[s.candidate_id]
        for s in scores
        if s.selected_for_sandbox and s.candidate_id in cand_by_id
    ]
    sandbox_results = [
        sandbox.run_patch(
            repo_root=localization.repo_root,
            diff=cand.diff,
            candidate_id=cand.candidate_id,
            test_command=request.test_command,
        )
        for cand in gated_candidates
    ]

    passing = {r.candidate_id for r in sandbox_results if r.applied_cleanly and r.tests_passed}
    selected_patch = next((c for c in gated_candidates if c.candidate_id in passing), None)

    return SolveResponse(
        status="solved" if selected_patch else "unsolved",
        localization=localization,
        candidates=candidates,
        verification_scores=scores,
        sandbox_results=sandbox_results,
        selected_patch=selected_patch,
    )
