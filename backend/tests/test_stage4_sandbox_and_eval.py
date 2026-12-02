"""Phase 4 tests: CPU Docker sandbox isolation, FastAPI end-to-end gating, and benchmark harness."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import app
from app.pipeline.sandbox import _APPLY_FAIL_MARKER, _APPLY_MARKER, DockerSandbox, build_repo_tar_bytes
from app.schemas import (
    CodeRegion,
    LocalizationResult,
    PatchCandidate,
    PatchVerificationScore,
    SandboxResult,
)
from benchmarks.run_eval import (
    ExplorationMetrics,
    PipelineInstanceResult,
    aggregate_results,
    compute_exploration_metrics,
    run_benchmark,
)


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "mod.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    return repo


def test_build_repo_tar_bytes_excludes_git_and_includes_diff(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    diff = "--- a/src/mod.py\n+++ b/src/mod.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
    raw = build_repo_tar_bytes(repo, diff)

    with tarfile.open(fileobj=io.BytesIO(raw), mode="r") as tar:
        names = set(tar.getnames())
        assert "src/mod.py" in names
        assert ".patchgate_candidate.diff" in names
        assert not any(n.startswith(".git") for n in names)
        extracted = tar.extractfile(".patchgate_candidate.diff")
        assert extracted is not None
        assert extracted.read().decode("utf-8") == diff


class _FakeContainer:
    def __init__(self, status_code: int, stdout: str, stderr: str = "", raise_on_wait: Exception | None = None) -> None:
        self.status_code = status_code
        self._stdout = stdout.encode("utf-8")
        self._stderr = stderr.encode("utf-8")
        self._raise_on_wait = raise_on_wait
        self.archived: tuple[str, bytes] | None = None
        self.started = False
        self.killed = False
        self.removed = False

    def put_archive(self, path: str, data: bytes) -> bool:
        self.archived = (path, data)
        return True

    def start(self) -> None:
        self.started = True

    def wait(self, timeout: int) -> dict[str, int]:
        if self._raise_on_wait is not None:
            raise self._raise_on_wait
        return {"StatusCode": self.status_code}

    def logs(self, stdout: bool = True, stderr: bool = False) -> bytes:
        return self._stdout if stdout else self._stderr

    def kill(self) -> None:
        self.killed = True

    def remove(self, force: bool = False) -> None:
        self.removed = force


class _FakeContainersManager:
    def __init__(self, container: _FakeContainer) -> None:
        self.container = container
        self.create_kwargs: dict[str, Any] = {}

    def create(self, **kwargs: Any) -> _FakeContainer:
        self.create_kwargs = kwargs
        return self.container


class _FakeDockerClient:
    def __init__(self, container: _FakeContainer) -> None:
        self.containers = _FakeContainersManager(container)

    def ping(self) -> bool:
        return True

    def version(self) -> dict[str, str]:
        return {"Version": "29.4.2-cpu-mock"}


def test_docker_sandbox_isolation_and_outcomes(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    settings = Settings(sandbox_image="patchgate-sandbox:latest", sandbox_mem_limit="512m", sandbox_cpu_quota=50000)

    # 1. Passing execution
    pass_container = _FakeContainer(status_code=0, stdout=f"{_APPLY_MARKER}\n1 passed in 0.05s\n")
    client = _FakeDockerClient(pass_container)
    sandbox = DockerSandbox(settings=settings, client=client)

    ok, detail = sandbox.check_daemon()
    assert ok is True and "29.4.2-cpu-mock" in detail

    res = sandbox.run_patch(str(repo), "diff-text", "cand-1", test_command="pytest -q")
    assert res.applied_cleanly is True
    assert res.tests_passed is True
    assert res.exit_code == 0
    assert "1 passed" in res.stdout
    assert pass_container.started is True
    assert pass_container.removed is True
    assert client.containers.create_kwargs["network_disabled"] is True
    assert client.containers.create_kwargs["mem_limit"] == "512m"
    assert client.containers.create_kwargs["cap_drop"] == ["ALL"]

    # 2. Failed git apply
    apply_fail = _FakeContainer(status_code=10, stdout=f"error: patch failed\n{_APPLY_FAIL_MARKER}\n")
    res_fail_apply = DockerSandbox(settings, _FakeDockerClient(apply_fail)).run_patch(str(repo), "bad-diff", "cand-2")
    assert res_fail_apply.applied_cleanly is False
    assert res_fail_apply.tests_passed is False
    assert apply_fail.removed is True

    # 3. Applied cleanly but tests failed
    test_fail = _FakeContainer(status_code=1, stdout=f"{_APPLY_MARKER}\n1 failed\n")
    res_fail_test = DockerSandbox(settings, _FakeDockerClient(test_fail)).run_patch(str(repo), "diff", "cand-3")
    assert res_fail_test.applied_cleanly is True
    assert res_fail_test.tests_passed is False
    assert res_fail_test.exit_code == 1

    # 4. Timeout cleanup
    timeout_container = _FakeContainer(status_code=0, stdout="", raise_on_wait=TimeoutError("Read timeout"))
    res_timeout = DockerSandbox(settings, _FakeDockerClient(timeout_container)).run_patch(str(repo), "diff", "cand-4")
    assert res_timeout.tests_passed is False
    assert res_timeout.exit_code == 124
    assert timeout_container.killed is True
    assert timeout_container.removed is True


def test_solve_endpoint_selective_sandbox_gating(monkeypatch: Any, tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    sandbox_calls: list[str] = []

    async def fake_localize(self, req):
        return LocalizationResult(
            regions=[CodeRegion(path="src/mod.py", start_line=1, end_line=2, rank=1)],
            total_lines=2,
            line_budget=500,
            repo_root=str(repo),
        )

    async def fake_generate(self, req, loc):
        return [
            PatchCandidate(candidate_id="cand-1", diff="diff-1", target_files=["src/mod.py"]),
            PatchCandidate(candidate_id="cand-2", diff="diff-2", target_files=["src/mod.py"]),
            PatchCandidate(candidate_id="cand-3", diff="diff-3", target_files=["src/mod.py"]),
        ]

    async def fake_score_and_gate(self, req, loc, cands):
        return [
            PatchVerificationScore(
                candidate_id="cand-2",
                root_cause_alignment=0.9,
                edge_case_coverage=0.9,
                regression_risk=0.1,
                overall_score=0.91,
                selected_for_sandbox=True,
            ),
            PatchVerificationScore(
                candidate_id="cand-1",
                root_cause_alignment=0.8,
                edge_case_coverage=0.7,
                regression_risk=0.2,
                overall_score=0.78,
                selected_for_sandbox=True,
            ),
            PatchVerificationScore(
                candidate_id="cand-3",
                root_cause_alignment=0.3,
                edge_case_coverage=0.3,
                regression_risk=0.7,
                overall_score=0.30,
                selected_for_sandbox=False,
            ),
        ]

    def fake_run_patch(self, repo_root: str, diff: str, candidate_id: str, test_command: str = "pytest") -> SandboxResult:
        sandbox_calls.append(candidate_id)
        return SandboxResult(
            candidate_id=candidate_id,
            applied_cleanly=True,
            tests_passed=(candidate_id == "cand-2"),
            exit_code=0 if candidate_id == "cand-2" else 1,
        )

    monkeypatch.setattr("app.main.Localizer.localize", fake_localize)
    monkeypatch.setattr("app.main.PatchGenerator.generate_candidates", fake_generate)
    monkeypatch.setattr("app.main.RubricVerifier.score_and_gate", fake_score_and_gate)
    monkeypatch.setattr("app.main.DockerSandbox.run_patch", fake_run_patch)

    client = TestClient(app)
    resp = client.post(
        "/api/v1/solve",
        json={
            "repo_path_or_url": str(repo),
            "issue_title": "add subtracts instead of adding",
            "issue_description": "add(1, 2) returns -1.",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "solved"
    assert data["selected_patch"]["candidate_id"] == "cand-2"
    # Only the top 2 gated candidates ran in Docker (cand-3 skipped).
    assert sandbox_calls == ["cand-2", "cand-1"]


def test_benchmark_ctx_eff_and_aggregation(tmp_path: Path) -> None:
    gt = [CodeRegion(path="a.py", start_line=1, end_line=5)]
    opt = [CodeRegion(path="b.py", start_line=1, end_line=5)]
    pred = [
        CodeRegion(path="a.py", start_line=1, end_line=5),
        CodeRegion(path="b.py", start_line=1, end_line=5),
    ]
    m = compute_exploration_metrics(pred, gt, budget_b=500, ground_truth_optional=opt)
    assert m.precision == 0.5
    assert m.ctx_eff == 1.0

    summary = aggregate_results(
        [
            PipelineInstanceResult(
                instance_id="inst-1",
                exploration=ExplorationMetrics(1.0, 1.0, 0.5, 1.0, 0.67, 1.0, 1.0, 1.0),
                num_candidates=4,
                num_sandbox_runs=2,
                resolved=True,
            ),
            PipelineInstanceResult(
                instance_id="inst-2",
                exploration=ExplorationMetrics(0.5, 0.5, 0.5, 0.5, 0.50, 0.5, 0.5, 0.5),
                num_candidates=4,
                num_sandbox_runs=1,
                resolved=False,
            ),
        ]
    )
    assert summary["count"] == 2
    assert summary["resolve_rate"] == 0.5
    assert summary["sandbox_exec_rate"] == 0.375

    # Also verify JSONL dataset loading in exploration mode.
    repo = _make_repo(tmp_path)
    ds = tmp_path / "eval.jsonl"
    ds.write_text(
        json.dumps(
            {
                "instance_id": "sample-1",
                "repo_path_or_url": str(repo),
                "issue_title": "add subtracts",
                "issue_description": "Fix add in src/mod.py",
                "ground_truth_regions": [{"path": "src/mod.py", "start_line": 1, "end_line": 2}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    import asyncio

    report = asyncio.run(run_benchmark(ds, budget_b=500, mode="exploration", settings=Settings(llm_api_key="")))
    assert report["summary"]["count"] == 1
    assert report["summary"]["hit_file"] == 1.0
