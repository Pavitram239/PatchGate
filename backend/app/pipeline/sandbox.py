"""Stage 3b: Isolated CPU-only Docker sandbox for selective pytest execution."""

from __future__ import annotations

import io
import os
import shlex
import tarfile
import time
from pathlib import Path

from app.config import Settings
from app.schemas import SandboxResult
from app.tools.repo_tools import SKIP_DIRS

try:
    import docker
    from docker.errors import DockerException
except ImportError:  # pragma: no cover - surfaced via check_daemon
    docker = None  # type: ignore[assignment]
    DockerException = Exception  # type: ignore[misc,assignment]

_APPLY_MARKER = "__PATCHGATE_APPLIED__"
_APPLY_FAIL_MARKER = "__PATCHGATE_APPLY_FAILED__"


def build_repo_tar_bytes(repo_root: str | Path, diff: str) -> bytes:
    """Create an in-memory tar archive of the repository plus candidate.diff (excluding .git/venvs)."""
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Repository root does not exist: {repo_root}")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for current_root, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            rel_dir = Path(current_root).relative_to(root)
            for fname in sorted(files):
                file_path = Path(current_root) / fname
                arcname = (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname
                tar.add(file_path, arcname=arcname, recursive=False)

        diff_bytes = diff.encode("utf-8")
        info = tarfile.TarInfo(name=".patchgate_candidate.diff")
        info.size = len(diff_bytes)
        info.mode = 0o644
        tar.addfile(info, io.BytesIO(diff_bytes))

    buf.seek(0)
    return buf.read()


def _sanitize_test_command(test_command: str) -> str:
    """Split and re-quote a test command safely for POSIX shell execution inside the container."""
    tokens = shlex.split(test_command.strip() or "pytest")
    return " ".join(shlex.quote(tok) for tok in tokens)


class DockerSandbox:
    """Runs git apply + pytest inside an ephemeral, network-disabled CPU Docker container."""

    def __init__(self, settings: Settings, client: object | None = None) -> None:
        self.settings = settings
        self._client = client

    def _get_client(self):
        if self._client is not None:
            return self._client
        if docker is None:
            raise RuntimeError("Python 'docker' package is not installed.")
        return docker.from_env()

    def check_daemon(self) -> tuple[bool, str]:
        """Verify whether the local Docker daemon is reachable without requiring a GPU."""
        if docker is None and self._client is None:
            return False, "Python 'docker' package not installed (run pip install -r backend/requirements.txt)"
        try:
            client = self._get_client()
            client.ping()
            version = client.version().get("Version", "unknown")
            return True, f"Docker daemon reachable (engine {version})"
        except DockerException as exc:
            return False, f"Docker daemon unreachable: {exc}"

    def run_patch(
        self,
        repo_root: str,
        diff: str,
        candidate_id: str,
        test_command: str = "pytest",
    ) -> SandboxResult:
        """Apply candidate diff in an isolated CPU container and execute pytest."""
        start_time = time.monotonic()
        if not diff.strip():
            return SandboxResult(
                candidate_id=candidate_id,
                applied_cleanly=False,
                tests_passed=False,
                exit_code=1,
                stderr="Empty diff cannot be applied.",
                duration_sec=0.0,
            )

        try:
            tar_bytes = build_repo_tar_bytes(repo_root, diff)
        except OSError as exc:
            return SandboxResult(
                candidate_id=candidate_id,
                applied_cleanly=False,
                tests_passed=False,
                exit_code=1,
                stderr=f"Failed to package repository for sandbox: {exc}",
                duration_sec=round(time.monotonic() - start_time, 3),
            )

        safe_test_cmd = _sanitize_test_command(test_command)
        shell_script = (
            "if ! git apply --check .patchgate_candidate.diff 2>&1; then "
            f"echo '{_APPLY_FAIL_MARKER}'; exit 10; fi; "
            "git apply .patchgate_candidate.diff && rm -f .patchgate_candidate.diff && "
            f"echo '{_APPLY_MARKER}' && {safe_test_cmd}"
        )

        container = None
        try:
            client = self._get_client()
            container = client.containers.create(
                image=self.settings.sandbox_image,
                command=["sh", "-c", shell_script],
                working_dir="/work",
                network_disabled=True,
                mem_limit=self.settings.sandbox_mem_limit,
                cpu_quota=self.settings.sandbox_cpu_quota,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges"],
                environment={"PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "/work"},
            )
            container.put_archive("/work", tar_bytes)
            container.start()
            wait_res = container.wait(timeout=self.settings.sandbox_timeout_sec)
            exit_code = int(wait_res.get("StatusCode", 1))
            raw_stdout = container.logs(stdout=True, stderr=False)
            raw_stderr = container.logs(stdout=False, stderr=True)
            stdout = raw_stdout.decode("utf-8", errors="replace") if isinstance(raw_stdout, bytes) else str(raw_stdout)
            stderr = raw_stderr.decode("utf-8", errors="replace") if isinstance(raw_stderr, bytes) else str(raw_stderr)

            applied_cleanly = _APPLY_MARKER in stdout and _APPLY_FAIL_MARKER not in stdout
            cleaned_stdout = "\n".join(
                ln for ln in stdout.splitlines() if ln not in {_APPLY_MARKER, _APPLY_FAIL_MARKER}
            )
            return SandboxResult(
                candidate_id=candidate_id,
                applied_cleanly=applied_cleanly,
                tests_passed=applied_cleanly and exit_code == 0,
                exit_code=exit_code,
                stdout=cleaned_stdout,
                stderr=stderr,
                duration_sec=round(time.monotonic() - start_time, 3),
            )
        except Exception as exc:
            if container is not None:
                try:
                    container.kill()
                except Exception:
                    pass
            return SandboxResult(
                candidate_id=candidate_id,
                applied_cleanly=False,
                tests_passed=False,
                exit_code=124 if "timeout" in str(exc).lower() else 1,
                stderr=f"Sandbox execution error: {exc}",
                duration_sec=round(time.monotonic() - start_time, 3),
            )
        finally:
            if container is not None:
                try:
                    container.remove(force=True)
                except Exception:
                    pass
