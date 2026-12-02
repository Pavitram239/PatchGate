"""Pure-CPU repository exploration tools: workspace setup, directory maps, Python AST symbols, and search."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    ".patchgate_workspaces",
}


@dataclass(slots=True)
class SymbolSpan:
    """1-indexed closed span of a Python class, function, or method."""

    name: str
    kind: str  # "class" | "function" | "async_function" | "method"
    start_line: int
    end_line: int


@dataclass(slots=True)
class SearchHit:
    """A single line match returned by ripgrep or fallback regex search."""

    path: str
    line_number: int
    line_text: str


def is_test_path(rel_path: str) -> bool:
    """Return True when a repo-relative POSIX path points to a test file."""
    norm = rel_path.replace("\\", "/").lstrip("./")
    parts = norm.split("/")
    filename = parts[-1]
    return (
        "tests" in parts
        or "test" in parts
        or filename.startswith("test_")
        or filename.endswith("_test.py")
    )


def normalize_repo_path(repo_root: str | Path, raw_path: str) -> str | None:
    """Canonicalize a repo-relative path and ensure it stays inside repo_root."""
    root = Path(repo_root).resolve()
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        return None
    candidate = Path(cleaned)
    resolved = candidate.resolve() if candidate.is_absolute() else (root / cleaned).resolve()
    try:
        rel = resolved.relative_to(root)
    except ValueError:
        return None
    if not resolved.is_file():
        return None
    return rel.as_posix()


def count_file_lines(repo_root: str | Path, rel_path: str) -> int:
    """Return total line count of a repository file, or 0 if unreadable."""
    norm = normalize_repo_path(repo_root, rel_path)
    if norm is None:
        return 0
    target = Path(repo_root).resolve() / norm
    try:
        return len(target.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return 0


def clip_interval(
    repo_root: str | Path,
    rel_path: str,
    start_line: int,
    end_line: int,
) -> tuple[str, int, int] | None:
    """Clip a 1-indexed closed [start_line, end_line] interval to valid file boundaries."""
    norm = normalize_repo_path(repo_root, rel_path)
    if norm is None:
        return None
    total_lines = count_file_lines(repo_root, norm)
    if total_lines <= 0:
        return None
    clipped_start = max(1, min(start_line, total_lines))
    clipped_end = max(1, min(end_line, total_lines))
    if clipped_end < clipped_start:
        return None
    return norm, clipped_start, clipped_end


def prepare_repo_workspace(
    repo_path_or_url: str,
    workspaces_dir: str | Path,
    base_commit: str | None = None,
) -> Path:
    """Resolve a local repository checkout or clone a remote GitHub URL into workspaces_dir."""
    raw = repo_path_or_url.strip()
    local_candidate = Path(raw)
    if local_candidate.exists() and local_candidate.is_dir():
        return local_candidate.resolve()

    if not (raw.startswith(("https://", "http://", "git@"))):
        raise FileNotFoundError(f"Repository path does not exist: {repo_path_or_url}")

    ws_root = Path(workspaces_dir).resolve()
    ws_root.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw.rstrip("/").split("/")[-1].removesuffix(".git"))
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    dest = ws_root / f"{slug}_{digest}"

    if not dest.exists():
        clone_cmd = ["git", "clone", "--depth", "1", raw, str(dest)]
        if base_commit:
            clone_cmd = ["git", "clone", raw, str(dest)]
        proc = subprocess.run(clone_cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"git clone failed for {raw}: {proc.stderr.strip()}")
    else:
        subprocess.run(["git", "-C", str(dest), "fetch", "--all"], capture_output=True, text=True, check=False)

    if base_commit:
        co = subprocess.run(
            ["git", "-C", str(dest), "checkout", base_commit],
            capture_output=True,
            text=True,
            check=False,
        )
        if co.returncode != 0:
            raise RuntimeError(f"git checkout {base_commit} failed: {co.stderr.strip()}")

    return dest


def build_directory_map(repo_root: str | Path, max_depth: int = 4, max_entries: int = 300) -> list[str]:
    """Return sorted repository-relative paths (directories suffixed with '/') up to max_depth."""
    root = Path(repo_root).resolve()
    entries: list[str] = []

    for current_root, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        rel_dir = Path(current_root).relative_to(root)
        depth = 0 if rel_dir == Path(".") else len(rel_dir.parts)

        if depth > 0:
            entries.append(f"{rel_dir.as_posix()}/")
        if depth >= max_depth:
            dirs[:] = []
            continue

        for fname in sorted(files):
            if fname.startswith("."):
                continue
            rel_file = (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname
            entries.append(rel_file)
            if len(entries) >= max_entries:
                return entries
    return entries


def list_repo_files(repo_root: str | Path, extensions: tuple[str, ...] = (".py",)) -> list[str]:
    """Return sorted repository-relative file paths matching extensions."""
    root = Path(repo_root).resolve()
    results: list[str] = []
    for current_root, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        rel_dir = Path(current_root).relative_to(root)
        for fname in sorted(files):
            if extensions and not fname.endswith(extensions):
                continue
            rel_file = (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname
            results.append(rel_file)
    return results


def extract_python_symbols(file_path: str | Path) -> list[SymbolSpan]:
    """Parse a Python file with stdlib ast and return 1-indexed symbol spans."""
    path = Path(file_path)
    source = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return []
    spans: list[SymbolSpan] = []

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            end_line = getattr(node, "end_lineno", node.lineno) or node.lineno
            spans.append(SymbolSpan(name=node.name, kind="class", start_line=node.lineno, end_line=end_line))
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    c_end = getattr(child, "end_lineno", child.lineno) or child.lineno
                    spans.append(
                        SymbolSpan(
                            name=f"{node.name}.{child.name}",
                            kind="method",
                            start_line=child.lineno,
                            end_line=c_end,
                        )
                    )
        elif isinstance(node, ast.FunctionDef):
            end_line = getattr(node, "end_lineno", node.lineno) or node.lineno
            spans.append(SymbolSpan(name=node.name, kind="function", start_line=node.lineno, end_line=end_line))
        elif isinstance(node, ast.AsyncFunctionDef):
            end_line = getattr(node, "end_lineno", node.lineno) or node.lineno
            spans.append(SymbolSpan(name=node.name, kind="async_function", start_line=node.lineno, end_line=end_line))

    return spans


def find_enclosing_symbol(
    repo_root: str | Path,
    rel_path: str,
    line_number: int,
) -> SymbolSpan | None:
    """Return the narrowest Python AST symbol covering line_number, if any."""
    norm = normalize_repo_path(repo_root, rel_path)
    if norm is None or not norm.endswith(".py"):
        return None
    spans = extract_python_symbols(Path(repo_root).resolve() / norm)
    matching = [s for s in spans if s.start_line <= line_number <= s.end_line]
    if not matching:
        return None
    return min(matching, key=lambda s: s.end_line - s.start_line)


def find_related_test_files(
    repo_root: str | Path,
    candidate_files: list[str],
    max_results: int = 5,
) -> list[str]:
    """Find test files in the repo likely covering candidate_files (SWE-Explore heuristic)."""
    all_py = list_repo_files(repo_root, extensions=(".py",))
    test_files = [p for p in all_py if is_test_path(p)]
    if not test_files or not candidate_files:
        return test_files[:max_results]

    stems = {Path(p).stem.lower() for p in candidate_files if not is_test_path(p)}
    scored: list[tuple[int, str]] = []
    for tf in test_files:
        tf_lower = tf.lower()
        score = sum(1 for stem in stems if stem and stem in tf_lower)
        if score > 0:
            scored.append((score, tf))

    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [tf for _, tf in scored[:max_results]]


def search_code(
    repo_root: str | Path,
    pattern: str,
    glob_filter: str | None = None,
    max_hits: int = 50,
    ignore_case: bool = True,
    literal: bool = False,
) -> list[SearchHit]:
    """Search repository files using ripgrep (`rg`), falling back to Python regex if `rg` is unavailable."""
    root = Path(repo_root).resolve()
    rg_bin = shutil.which("rg")
    if rg_bin:
        return _search_with_ripgrep(rg_bin, root, pattern, glob_filter, max_hits, ignore_case, literal)
    return _search_with_python(root, pattern, glob_filter, max_hits, ignore_case, literal)


def _search_with_ripgrep(
    rg_bin: str,
    root: Path,
    pattern: str,
    glob_filter: str | None,
    max_hits: int,
    ignore_case: bool,
    literal: bool,
) -> list[SearchHit]:
    cmd = [rg_bin, "--json", "--line-number", "--max-count", str(max_hits)]
    if ignore_case:
        cmd.append("--ignore-case")
    if literal:
        cmd.append("--fixed-strings")
    if glob_filter:
        cmd.extend(["--glob", glob_filter])
    cmd.extend([pattern, str(root)])

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    hits: list[SearchHit] = []
    for line in proc.stdout.splitlines():
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if payload.get("type") != "match":
            continue
        data = payload["data"]
        rel_path = Path(data["path"]["text"]).resolve().relative_to(root).as_posix()
        hits.append(
            SearchHit(
                path=rel_path,
                line_number=int(data["line_number"]),
                line_text=data["lines"]["text"].rstrip("\r\n"),
            )
        )
        if len(hits) >= max_hits:
            break
    return hits


def _search_with_python(
    root: Path,
    pattern: str,
    glob_filter: str | None,
    max_hits: int,
    ignore_case: bool,
    literal: bool,
) -> list[SearchHit]:
    flags = re.IGNORECASE if ignore_case else 0
    compiled_pattern = re.escape(pattern) if literal else pattern
    try:
        regex = re.compile(compiled_pattern, flags)
    except re.error:
        regex = re.compile(re.escape(pattern), flags)
    hits: list[SearchHit] = []

    for current_root, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for fname in sorted(files):
            file_path = Path(current_root) / fname
            rel_path = file_path.relative_to(root).as_posix()
            if glob_filter and not file_path.match(glob_filter):
                continue
            try:
                text = file_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for idx, line_text in enumerate(text.splitlines(), start=1):
                if regex.search(line_text):
                    hits.append(SearchHit(path=rel_path, line_number=idx, line_text=line_text))
                    if len(hits) >= max_hits:
                        return hits
    return hits


def read_line_range(repo_root: str | Path, rel_path: str, start_line: int, end_line: int) -> str:
    """Read a clipped 1-indexed closed [start_line, end_line] interval with line numbers."""
    clipped = clip_interval(repo_root, rel_path, start_line, end_line)
    if clipped is None:
        return ""
    norm, c_start, c_end = clipped
    target = Path(repo_root).resolve() / norm
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(f"{ln}: {lines[ln - 1]}" for ln in range(c_start, c_end + 1))
