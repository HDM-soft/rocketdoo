"""
GUI API — Workspace management.
Discover Rocketdoo projects on the host, navigate between them, and create new ones.
"""

import os
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.requests import HTTPConnection

from rocketdoo.core.project_info import project_exists
from rocketdoo.core.status import project_summary

router = APIRouter()

_DISCOVER_WORKERS = 8
_DISCOVER_DEADLINE = 15


# ── helpers ───────────────────────────────────────────────────────────────────


def _default_scan_dir() -> Path:
    home = Path.home()
    for candidate in ("workspace", "projects", "dev", "code", "work"):
        d = home / candidate
        if d.exists():
            return d
    return home


def _is_rkd_project(p: Path) -> bool:
    return (p / "docker-compose.yaml").exists() and (p / "Dockerfile").exists()


def register(state, path: Path) -> None:
    state.projects.add(str(path.resolve()))


def resolve_project(state, raw: str, *, require_project: bool = True) -> Path | None:
    """The project directory a request names, or None when it must be refused.

    Membership in the registry is the barrier: the path is resolved first
    (symlinks followed, `..` gone) and only a path the server itself has seen
    is accepted. An empty value is the transitional fallback to the process
    cwd, which Stage 2 removes together with `navigate`.
    """
    if not raw:
        return Path.cwd()
    if not Path(raw).is_absolute():
        return None
    try:
        resolved = Path(raw).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if str(resolved) not in state.projects:
        return None
    if require_project and not project_exists(resolved):
        return None
    return resolved


def _resolved(conn: HTTPConnection, project: str, require_project: bool) -> Path:
    root = resolve_project(conn.app.state, project, require_project=require_project)
    if root is None:
        raise HTTPException(status_code=404, detail="unknown project")
    return root


def project_root(conn: HTTPConnection, project: str = "") -> Path:
    return _resolved(conn, project, True)


def project_dir(conn: HTTPConnection, project: str = "") -> Path:
    return _resolved(conn, project, False)


# ── endpoints ─────────────────────────────────────────────────────────────────


@router.get("")
def get_workspace(request: Request):
    cwd = Path.cwd()
    return {
        "initial_project": request.app.state.initial_project,
        "path": str(cwd),
        "name": cwd.name,
        "home": str(Path.home()),
        "default_scan": str(_default_scan_dir()),
        "is_rkd_project": _is_rkd_project(cwd),
    }


class NavigateRequest(BaseModel):
    path: str


@router.post("/navigate")
def navigate(body: NavigateRequest, request: Request):
    try:
        path = Path(body.path).expanduser().resolve()
        if not path.exists():
            return {"ok": False, "error": f"Path does not exist: {body.path}"}
        if not path.is_dir():
            return {"ok": False, "error": f"Not a directory: {body.path}"}
        os.chdir(path)
        register(request.app.state, path)
        return {"ok": True, "path": str(path), "name": path.name}
    except Exception as e:
        return {"ok": False, "error": str(e)}


class MkdirRequest(BaseModel):
    name: str
    base_dir: str = ""


@router.post("/mkdir")
def mkdir_project(body: MkdirRequest, request: Request):
    try:
        base = Path(body.base_dir).expanduser().resolve() if body.base_dir else Path.cwd()
        name = body.name.strip().replace(" ", "-")
        if not name:
            return {"ok": False, "error": "Name cannot be empty"}
        new_path = base / name
        if new_path.exists():
            return {"ok": False, "error": f"'{name}' already exists in {base}"}
        new_path.mkdir(parents=True)
        register(request.app.state, new_path)
        return {"ok": True, "path": str(new_path), "name": name}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _card(path: Path, future, current: str) -> dict:
    summary: dict = {"containers": 0, "running": 0}
    error = ""
    if not future.done() or future.cancelled():
        error = "timed out"
    elif future.exception() is not None:
        error = str(future.exception()) or type(future.exception()).__name__
    else:
        summary = future.result()
    return {
        **summary,
        "path": str(path),
        "name": path.name,
        "is_current": str(path.resolve()) == current,
        "summary_error": error,
    }


class DiscoverRequest(BaseModel):
    base_dir: str = ""
    max_depth: int = Field(3, ge=0, le=6)


@router.post("/discover")
def discover_projects(body: DiscoverRequest, request: Request):
    base_str = body.base_dir.strip()
    base = Path(base_str).expanduser().resolve() if base_str else _default_scan_dir()

    if not base.exists() or not base.is_dir():
        return {"projects": [], "base_dir": str(base), "total": 0, "error": "Directory not found"}

    found: list[Path] = []
    visited: set[str] = set()

    _SKIP = {
        ".git",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        ".env",
        "dist",
        "build",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
    }

    def _scan(path: Path, depth: int) -> None:
        real = str(path.resolve())
        if real in visited or depth < 0:
            return
        visited.add(real)
        try:
            for child in sorted(path.iterdir()):
                if not child.is_dir() or child.name.startswith(".") or child.name in _SKIP:
                    continue
                if _is_rkd_project(child):
                    found.append(child)
                    register(request.app.state, child)
                else:
                    _scan(child, depth - 1)
        except PermissionError:
            pass

    _scan(base, body.max_depth)

    executor = ThreadPoolExecutor(max_workers=_DISCOVER_WORKERS)
    futures = {path: executor.submit(project_summary, path) for path in found}
    wait(futures.values(), timeout=_DISCOVER_DEADLINE)
    executor.shutdown(wait=False, cancel_futures=True)

    current = str(Path.cwd().resolve())
    projects = [_card(path, future, current) for path, future in futures.items()]
    projects.sort(key=lambda p: p["name"].lower())
    return {"projects": projects, "base_dir": str(base), "total": len(projects)}


class BrowseRequest(BaseModel):
    path: str = ""


@router.post("/browse")
def browse_dirs(body: BrowseRequest):
    """List immediate subdirectories of a given path (for a directory picker)."""
    try:
        base = Path(body.path).expanduser().resolve() if body.path else Path.home()
        if not base.exists() or not base.is_dir():
            return {"dirs": [], "path": str(base), "error": "Not found"}
        dirs = sorted(
            [str(d) for d in base.iterdir() if d.is_dir() and not d.name.startswith(".")],
        )
        return {"dirs": dirs, "path": str(base), "parent": str(base.parent)}
    except Exception as e:
        return {"dirs": [], "path": "", "error": str(e)}
